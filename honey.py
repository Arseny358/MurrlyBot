import asyncio
import math
import random
import sqlite3
from datetime import datetime, timedelta

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import bot_now, get_bool, get_int, get_setting
from database import connect
from vip import vip_giveaway_multiplier

BOT_TIME_OFFSET_HOURS = 3


def init_honey_db():
    with connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS chats (
            chat_id INTEGER PRIMARY KEY,
            chat_type TEXT NOT NULL DEFAULT 'group',
            title TEXT NOT NULL DEFAULT '',
            last_seen TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS honey_wallets (
            user_id INTEGER PRIMARY KEY,
            balance INTEGER NOT NULL DEFAULT 0,
            total_earned INTEGER NOT NULL DEFAULT 0,
            giveaways_claimed INTEGER NOT NULL DEFAULT 0,
            biggest_claim INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS honey_schedule (
            day TEXT PRIMARY KEY,
            morning_time TEXT NOT NULL,
            evening_time TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS honey_giveaways (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            total_amount INTEGER NOT NULL DEFAULT 300,
            remaining INTEGER NOT NULL DEFAULT 300,
            active INTEGER NOT NULL DEFAULT 1,
            kind TEXT NOT NULL DEFAULT 'scheduled',
            schedule_day TEXT NOT NULL,
            schedule_slot TEXT NOT NULL,
            message_id INTEGER,
            participants INTEGER NOT NULL DEFAULT 0,
            UNIQUE(chat_id, schedule_day, schedule_slot)
        );

        CREATE TABLE IF NOT EXISTS honey_claims (
            giveaway_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            claimed_at TEXT NOT NULL,
            PRIMARY KEY (giveaway_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)

        # Безопасная миграция: старые группы остаются в БД, но могут быть
        # выключены из рассылки после удаления бота.
        chat_columns = {
            row["name"]
            for row in con.execute("PRAGMA table_info(chats)").fetchall()
        }
        if "is_active" not in chat_columns:
            con.execute(
                "ALTER TABLE chats ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"
            )

        columns = {
            row["name"]
            for row in con.execute("PRAGMA table_info(honey_giveaways)").fetchall()
        }
        if "expires_at" not in columns:
            con.execute("ALTER TABLE honey_giveaways ADD COLUMN expires_at TEXT")

        # Одноразовая миграция старых UTC-времён из ранней версии.
        clock_migration = con.execute(
            "SELECT value FROM bot_settings WHERE key='honey_clock_utc3_migrated'"
        ).fetchone()
        if not clock_migration:
            active_rows = con.execute(
                "SELECT id, created_at, expires_at FROM honey_giveaways WHERE active=1"
            ).fetchall()
            for row in active_rows:
                try:
                    created = datetime.fromisoformat(row["created_at"]) + timedelta(hours=3)
                    if row["expires_at"]:
                        expires = datetime.fromisoformat(row["expires_at"]) + timedelta(hours=3)
                    else:
                        expires = created + timedelta(minutes=get_int("honey.duration_minutes", 60))
                    con.execute(
                        "UPDATE honey_giveaways SET created_at=?, expires_at=? WHERE id=?",
                        (
                            created.isoformat(timespec="seconds"),
                            expires.isoformat(timespec="seconds"),
                            row["id"],
                        ),
                    )
                except Exception as exc:
                    print(f"Honey clock migration failed for giveaway {row['id']}: {exc}")
            con.execute(
                "INSERT INTO bot_settings(key, value) VALUES ('honey_clock_utc3_migrated', '1')"
            )

        old_rows = con.execute(
            "SELECT id, created_at FROM honey_giveaways WHERE expires_at IS NULL OR expires_at=''"
        ).fetchall()
        for row in old_rows:
            try:
                created = datetime.fromisoformat(row["created_at"])
            except Exception:
                created = bot_now()
            expires = created + timedelta(minutes=get_int("honey.duration_minutes", 60))
            con.execute(
                "UPDATE honey_giveaways SET expires_at=? WHERE id=?",
                (expires.isoformat(timespec="seconds"), row["id"]),
            )

        # Регистрируем уже известные групповые чаты. Никаких демо-раздач это не запускает.
        now = bot_now().isoformat(timespec="seconds")
        con.execute(
            "INSERT OR IGNORE INTO chats(chat_id, chat_type, title, last_seen) "
            "SELECT DISTINCT chat_id, 'group', '', ? FROM pair_stats",
            (now,),
        )
        con.execute(
            "INSERT OR IGNORE INTO chats(chat_id, chat_type, title, last_seen) "
            "SELECT DISTINCT chat_id, 'group', '', ? FROM action_stats",
            (now,),
        )


def register_chat(chat_id: int, chat_type: str, title: str | None = None):
    if chat_type not in {"group", "supergroup"}:
        return
    with connect() as con:
        con.execute("""
            INSERT INTO chats(chat_id, chat_type, title, last_seen, is_active)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(chat_id) DO UPDATE SET
                chat_type=excluded.chat_type,
                title=excluded.title,
                last_seen=excluded.last_seen,
                is_active=1
        """, (chat_id, chat_type, title or "", bot_now().isoformat(timespec="seconds")))


def get_registered_chats():
    with connect() as con:
        rows = con.execute(
            "SELECT chat_id FROM chats "
            "WHERE chat_type IN ('group', 'supergroup') AND is_active=1 "
            "ORDER BY chat_id"
        ).fetchall()
    return [int(row["chat_id"]) for row in rows]


def deactivate_chat(chat_id: int):
    """Исключает недоступную группу из раздач, не удаляя историю и статистику."""
    with connect() as con:
        con.execute("UPDATE chats SET is_active=0 WHERE chat_id=?", (int(chat_id),))
        con.execute(
            "UPDATE honey_giveaways SET active=0 "
            "WHERE chat_id=? AND active=1",
            (int(chat_id),),
        )


def handle_unavailable_chat(chat_id: int, exc: Exception) -> bool:
    """Отключает чат только по постоянной ошибке Telegram о его недоступности."""
    if not isinstance(exc, (TelegramBadRequest, TelegramForbiddenError)):
        return False

    error_text = str(exc).lower()
    permanent = (
        "bot was kicked" in error_text
        or "bot is not a member" in error_text
        or "chat not found" in error_text
    )
    if not permanent:
        return False

    deactivate_chat(chat_id)
    print(f"Honey: chat {chat_id} deactivated after Telegram error: {exc}")
    return True


def is_message_not_modified(exc: Exception) -> bool:
    return (
        isinstance(exc, TelegramBadRequest)
        and "message is not modified" in str(exc).lower()
    )


def get_wallet(user_id: int):
    with connect() as con:
        row = con.execute(
            "SELECT balance, total_earned, giveaways_claimed, biggest_claim FROM honey_wallets WHERE user_id=?",
            (user_id,),
        ).fetchone()
    if not row:
        return {"balance": 0, "total_earned": 0, "giveaways_claimed": 0, "biggest_claim": 0}
    return dict(row)


def _minutes(value: str) -> int:
    h, m = str(value).split(":", 1)
    return int(h) * 60 + int(m)


def _random_time_between(start_text: str, end_text: str) -> str:
    start = _minutes(start_text)
    end = _minutes(end_text)
    if end < start:
        start, end = end, start
    minute = random.randint(start, end)
    h, m = divmod(minute, 60)
    return f"{h:02d}:{m:02d}"


def ensure_today_schedule(day: str | None = None):
    if day is None:
        day = bot_now().date().isoformat()
    with connect() as con:
        row = con.execute(
            "SELECT morning_time, evening_time FROM honey_schedule WHERE day=?", (day,)
        ).fetchone()
        if row:
            return dict(row)

        morning = _random_time_between(
            get_setting("honey.morning_start", "09:00"),
            get_setting("honey.morning_end", "15:00"),
        )
        evening = _random_time_between(
            get_setting("honey.evening_start", "16:00"),
            get_setting("honey.evening_end", "23:00"),
        )
        con.execute(
            "INSERT INTO honey_schedule(day, morning_time, evening_time) VALUES (?, ?, ?)",
            (day, morning, evening),
        )
    return {"morning_time": morning, "evening_time": evening}


def reset_today_schedule():
    with connect() as con:
        con.execute("DELETE FROM honey_schedule WHERE day=?", (bot_now().date().isoformat(),))


def honey_keyboard(giveaway_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="🍯 Забрать мёдик", callback_data=f"honey:{giveaway_id}")
        ]]
    )


def giveaway_text(remaining: int, closes_at: str | None = None, total_amount: int | None = None):
    total = int(total_amount if total_amount is not None else get_int("honey.total", 300))
    minimum = get_int("honey.min", 30)
    maximum = get_int("honey.max", 40)
    close_line = f"\n⏰ Раздача закроется в <b>{closes_at}</b>.\n" if closes_at else ""
    return (
        "🍯 <b>ВНЕЗАПНАЯ РАЗДАЧА МЁДИКА!</b>\n\n"
        "🐝 В улье появилась свежая партия мёдика!\n\n"
        f"Всего в улье: <b>{total} 🍯</b>\n"
        f"Осталось: <b>{remaining} 🍯</b>\n"
        f"{close_line}\n"
        f"Каждый может забрать один раз от <b>{minimum} до {maximum} 🍯</b>.\n"
        "👑 Активный VIP получает бонус к своей порции.\n"
        "Успей забрать свою долю!"
    )


def finished_text(participants: int, total_amount: int | None = None):
    total = int(total_amount if total_amount is not None else get_int("honey.total", 300))
    return (
        "🍯 <b>РАЗДАЧА ЗАВЕРШЕНА!</b>\n\n"
        "🐝 Весь мёдик разобрали.\n\n"
        f"Разобрано: <b>{total} 🍯</b>\n"
        f"Получили мёдик: <b>{participants}</b>"
    )


def expired_text(remaining: int, participants: int, total_amount: int | None = None):
    total = int(total_amount if total_amount is not None else get_int("honey.total", 300))
    collected = max(0, total - int(remaining))
    return (
        "🍯 <b>РАЗДАЧА ЗАВЕРШЕНА!</b>\n\n"
        "⏰ Время раздачи истекло.\n\n"
        f"Собрано: <b>{collected} 🍯</b>\n"
        f"Осталось в улье: <b>{remaining} 🍯</b>\n"
        f"Получили мёдик: <b>{participants}</b>"
    )


def create_giveaway(chat_id: int, kind: str, schedule_day: str, schedule_slot: str):
    total = max(1, get_int("honey.total", 300))
    duration = max(1, get_int("honey.duration_minutes", 60))
    try:
        with connect() as con:
            created_at = bot_now()
            expires_at = created_at + timedelta(minutes=duration)
            cur = con.execute("""
                INSERT INTO honey_giveaways(
                    chat_id, created_at, expires_at, total_amount, remaining, active,
                    kind, schedule_day, schedule_slot, participants
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, 0)
            """, (
                chat_id,
                created_at.isoformat(timespec="seconds"),
                expires_at.isoformat(timespec="seconds"),
                total,
                total,
                kind,
                schedule_day,
                schedule_slot,
            ))
            return {
                "id": int(cur.lastrowid),
                "expires_at": expires_at.isoformat(timespec="seconds"),
                "total_amount": total,
            }
    except sqlite3.IntegrityError:
        return None


def delete_giveaway(giveaway_id: int):
    with connect() as con:
        con.execute("DELETE FROM honey_claims WHERE giveaway_id=?", (giveaway_id,))
        con.execute("DELETE FROM honey_giveaways WHERE id=?", (giveaway_id,))


def set_giveaway_message(giveaway_id: int, message_id: int):
    with connect() as con:
        con.execute("UPDATE honey_giveaways SET message_id=? WHERE id=?", (message_id, giveaway_id))


def get_giveaway(giveaway_id: int):
    with connect() as con:
        row = con.execute("""
            SELECT id, chat_id, total_amount, remaining, active, kind,
                   participants, message_id, created_at, expires_at
            FROM honey_giveaways WHERE id=?
        """, (giveaway_id,)).fetchone()
    return dict(row) if row else None


def claim_honey(giveaway_id: int, user_id: int):
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        giveaway = con.execute("""
            SELECT remaining, active, participants, expires_at, total_amount
            FROM honey_giveaways WHERE id=?
        """, (giveaway_id,)).fetchone()
        if not giveaway or not giveaway["active"] or giveaway["remaining"] <= 0:
            con.rollback()
            return {"status": "ended"}

        if giveaway["expires_at"]:
            try:
                expires_at = datetime.fromisoformat(giveaway["expires_at"])
            except Exception:
                expires_at = None
            if expires_at is not None and bot_now() >= expires_at:
                con.execute("UPDATE honey_giveaways SET active=0 WHERE id=?", (giveaway_id,))
                con.commit()
                return {"status": "expired"}

        already = con.execute(
            "SELECT 1 FROM honey_claims WHERE giveaway_id=? AND user_id=?",
            (giveaway_id, user_id),
        ).fetchone()
        if already:
            con.rollback()
            return {"status": "already"}

        minimum = max(1, get_int("honey.min", 30))
        maximum = max(minimum, get_int("honey.max", 40))
        remaining = int(giveaway["remaining"])
        base_amount = remaining if remaining < minimum else min(random.randint(minimum, maximum), remaining)
        multiplier = vip_giveaway_multiplier(user_id)
        amount = min(remaining, max(1, int(math.ceil(base_amount * multiplier))))

        new_remaining = remaining - amount
        new_active = 1 if new_remaining > 0 else 0
        new_participants = int(giveaway["participants"]) + 1
        now = bot_now().isoformat(timespec="seconds")

        con.execute(
            "INSERT INTO honey_claims(giveaway_id, user_id, amount, claimed_at) VALUES (?, ?, ?, ?)",
            (giveaway_id, user_id, amount, now),
        )
        con.execute("""
            INSERT INTO honey_wallets(user_id, balance, total_earned, giveaways_claimed, biggest_claim)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                balance = balance + excluded.balance,
                total_earned = total_earned + excluded.total_earned,
                giveaways_claimed = giveaways_claimed + 1,
                biggest_claim = MAX(biggest_claim, excluded.biggest_claim)
        """, (user_id, amount, amount, amount))
        con.execute(
            "UPDATE honey_giveaways SET remaining=?, active=?, participants=? WHERE id=?",
            (new_remaining, new_active, new_participants, giveaway_id),
        )
        wallet = con.execute("SELECT balance FROM honey_wallets WHERE user_id=?", (user_id,)).fetchone()
        con.commit()
        return {
            "status": "ok",
            "amount": amount,
            "base_amount": base_amount,
            "vip_bonus": amount > base_amount,
            "remaining": new_remaining,
            "active": bool(new_active),
            "participants": new_participants,
            "balance": int(wallet["balance"]),
            "total_amount": int(giveaway["total_amount"]),
        }
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


async def launch_giveaway(bot, chat_id: int, kind: str, schedule_day: str, schedule_slot: str):
    created = create_giveaway(chat_id, kind, schedule_day, schedule_slot)
    if created is None:
        return False
    giveaway_id = created["id"]
    closes_at = datetime.fromisoformat(created["expires_at"]).strftime("%H:%M")
    try:
        message = await bot.send_message(
            chat_id,
            giveaway_text(created["total_amount"], closes_at=closes_at, total_amount=created["total_amount"]),
            reply_markup=honey_keyboard(giveaway_id),
        )
        set_giveaway_message(giveaway_id, message.message_id)
        return True
    except Exception as exc:
        if not handle_unavailable_chat(chat_id, exc):
            print(f"Honey giveaway send failed for chat {chat_id}: {exc}")
        delete_giveaway(giveaway_id)
        return False


async def launch_manual_giveaways(bot):
    stamp = bot_now().strftime("manual_%Y%m%d_%H%M%S")
    sent = 0
    for chat_id in get_registered_chats():
        if await launch_giveaway(bot, chat_id, "manual", bot_now().date().isoformat(), stamp):
            sent += 1
    return sent


async def refresh_active_giveaway_messages(bot):
    now = bot_now()
    with connect() as con:
        rows = con.execute("""
            SELECT id, chat_id, total_amount, remaining, message_id, expires_at
            FROM honey_giveaways
            WHERE active=1 AND message_id IS NOT NULL AND expires_at IS NOT NULL
        """).fetchall()
    for row in rows:
        try:
            expires_at = datetime.fromisoformat(row["expires_at"])
        except Exception:
            continue
        if now >= expires_at:
            continue
        try:
            await bot.edit_message_text(
                chat_id=row["chat_id"],
                message_id=row["message_id"],
                text=giveaway_text(
                    int(row["remaining"]),
                    closes_at=expires_at.strftime("%H:%M"),
                    total_amount=int(row["total_amount"]),
                ),
                reply_markup=honey_keyboard(int(row["id"])),
            )
        except Exception as exc:
            if is_message_not_modified(exc):
                continue
            if not handle_unavailable_chat(row["chat_id"], exc):
                print(f"Honey active message refresh failed: {exc}")


def get_expired_active_giveaways():
    now = bot_now()
    with connect() as con:
        rows = con.execute("""
            SELECT id, chat_id, total_amount, remaining, participants, message_id, expires_at
            FROM honey_giveaways WHERE active=1 AND expires_at IS NOT NULL
        """).fetchall()
    result = []
    for row in rows:
        try:
            expires_at = datetime.fromisoformat(row["expires_at"])
        except Exception:
            continue
        if now >= expires_at:
            result.append(dict(row))
    return result


def close_giveaway_by_time(giveaway_id: int):
    with connect() as con:
        row = con.execute(
            "SELECT total_amount, remaining, participants, active FROM honey_giveaways WHERE id=?",
            (giveaway_id,),
        ).fetchone()
        if not row:
            return None
        con.execute("UPDATE honey_giveaways SET active=0 WHERE id=?", (giveaway_id,))
        return {
            "total_amount": int(row["total_amount"]),
            "remaining": int(row["remaining"]),
            "participants": int(row["participants"]),
            "was_active": bool(row["active"]),
        }


async def honey_expiration_scheduler(bot):
    while True:
        try:
            for giveaway in get_expired_active_giveaways():
                closed = close_giveaway_by_time(giveaway["id"])
                if not closed or not closed["was_active"]:
                    continue
                if giveaway["message_id"]:
                    try:
                        await bot.edit_message_text(
                            chat_id=giveaway["chat_id"],
                            message_id=giveaway["message_id"],
                            text=expired_text(
                                closed["remaining"],
                                closed["participants"],
                                closed["total_amount"],
                            ),
                            reply_markup=None,
                        )
                    except Exception as exc:
                        if is_message_not_modified(exc):
                            continue
                        if not handle_unavailable_chat(giveaway["chat_id"], exc):
                            print(f"Honey expiration message edit failed: {exc}")
        except Exception as exc:
            print(f"Honey expiration scheduler error: {exc}")
        await asyncio.sleep(10)


async def honey_scheduler(bot):
    last_minute = None
    while True:
        try:
            if not get_bool("honey.enabled", True):
                await asyncio.sleep(10)
                continue

            now = bot_now()
            current_day = now.date().isoformat()
            current_minute = now.strftime("%H:%M")
            minute_key = f"{current_day} {current_minute}"
            if minute_key != last_minute:
                last_minute = minute_key
                schedule = ensure_today_schedule(current_day)
                slot = None
                if current_minute == schedule["morning_time"]:
                    slot = "morning"
                elif current_minute == schedule["evening_time"]:
                    slot = "evening"
                if slot:
                    for chat_id in get_registered_chats():
                        await launch_giveaway(
                            bot,
                            chat_id,
                            kind="scheduled",
                            schedule_day=current_day,
                            schedule_slot=slot,
                        )
        except Exception as exc:
            print(f"Honey scheduler error: {exc}")
        await asyncio.sleep(10)
