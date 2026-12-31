"""January 2027, in the same UTC+3 clock as the honey scheduler."""
import asyncio
from datetime import datetime, timedelta

from pathlib import Path

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from config import bot_now
from database import connect
from honey import get_registered_chats, handle_unavailable_chat

START = datetime(2027, 1, 1)
END = datetime(2027, 2, 1)
ANNOUNCE_UNTIL = START + timedelta(days=1)
PERFECT_TITLE = "🌟 Хранитель всех огней"
BADGES = {1: "❄️ Первая снежинка", 7: "🐝 Снежная пчёлка", 15: "👑 Хранитель улья",
          31: f"Титул «{PERFECT_TITLE}»"}
DAILY = 3

GREETING = (
    "🎆 <b>С Новым 2027 годом!</b>\n\n"
    "Пусть в новом году будет побольше вечеров, когда заходишь в чат на минутку, "
    "а остаёшься до трёх ночи, потому что все свои в сборе. "
    "Спасибо, что согреваете наш улей даже зимой! 🐝\n\n"
    "🎄 <b>Зимний улей · 1–31 января</b>\n"
    "Зажигаем огоньки на ёлке! Нажми /winter или напиши «Ёлка». "
    "Каждый день тебя ждут один огонёк и 3 🍯.\n\n"
    "За 1, 7 и 15 огоньков получишь значки в анкету навсегда. "
    f"Собери все 31 огонёк без пропусков — и получишь вечный титул <b>«{PERFECT_TITLE}»</b>!\n"
    "Пропуски не сбрасывают прогресс. Новый подарок открывается в 00:00 МСК."
)


def active():
    return START <= bot_now() < END


def init_winter_db():
    with connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS winter27_lights (
                user_id INTEGER NOT NULL, day TEXT NOT NULL,
                PRIMARY KEY(user_id, day)
            );
            CREATE TABLE IF NOT EXISTS winter27_greetings (
                chat_id INTEGER PRIMARY KEY, status TEXT NOT NULL,
                attempts INTEGER NOT NULL, retry_at TEXT NOT NULL
            );
        """)


def _count(db, user_id):
    return db.execute("SELECT COUNT(*) FROM winter27_lights WHERE user_id=?",
                      (user_id,)).fetchone()[0]


def badges(user_id):
    with connect() as db:
        count = _count(db, user_id)
    return [name for goal, name in BADGES.items() if count >= goal]


def status(user_id):
    now = bot_now()
    with connect() as db:
        row = db.execute("""
            SELECT COUNT(*) AS lights, MAX(day) AS last_day
            FROM winter27_lights WHERE user_id=?
        """, (user_id,)).fetchone()
    count = row["lights"]
    return {
        "active": START <= now < END,
        "upcoming": now < START,
        "lights": count,
        "claimed": row["last_day"] == now.date().isoformat(),
        "reward": DAILY,
        "last_day": now.date() == (END - timedelta(days=1)).date(),
        "badges": [{"goal": n, "name": name} for n, name in BADGES.items() if count >= n],
        "next": next(({"goal": n, "name": name} for n, name in BADGES.items() if count < n), None),
    }


def claim(user_id):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        now = bot_now()
        if not START <= now < END:
            return None
        added = db.execute(
            "INSERT OR IGNORE INTO winter27_lights(user_id, day) VALUES (?, ?)",
            (user_id, now.date().isoformat()),
        ).rowcount
        if added:
            db.execute("""
                INSERT INTO honey_wallets(user_id, balance, total_earned)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    balance=balance+excluded.balance,
                    total_earned=total_earned+excluded.total_earned
            """, (user_id, DAILY, DAILY))
        count = _count(db, user_id)

    return {"added": bool(added), "lights": count, "day": now.day}


def open_present(user_id):
    result = claim(user_id)
    if result is None:
        return None
    added, count = result["added"], result["lights"]
    lines = ["🎄 <b>Зимний улей · 2027</b>",
             f"Зажжено огоньков — <b>{count}</b>", ""]
    lines.append(f"✨ Новый огонёк и +{DAILY} 🍯!" if added else "Сегодня подарок уже открыт.")
    if added and count == 31:
        lines.append(f"🏆 Все 31 огонёк зажжены! Ни дня без подарка.\n"
                     f"Твой титул навсегда — <b>«{PERFECT_TITLE}»</b>!")
    elif added and count in BADGES:
        lines.append(f"В анкете новый значок — <b>{BADGES[count]}</b>!")
    lines.append("")
    for goal, title in BADGES.items():
        lines.append(f"{'✅' if count >= goal else '🔒'} {goal} · {title}")
    lines.append("\n" + ("До завтра! Новый подарок в 00:00 МСК · /winter"
                          if result["day"] < 31 else "Январь заканчивается, а награды остаются с тобой!"))
    return "\n".join(lines)


def _reserve(chat_id):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        now = bot_now()
        if not START <= now < ANNOUNCE_UNTIL:
            return False
        return db.execute("""
            INSERT INTO winter27_greetings VALUES (?, 'pending', 1, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                attempts=attempts+1, retry_at=excluded.retry_at
            WHERE status='pending' AND attempts<4 AND retry_at<=?
        """, (chat_id, (now + timedelta(minutes=2)).isoformat(), now.isoformat())).rowcount == 1


CARD = Path(__file__).with_name("winter27.mp4")


async def _event_keyboard(bot):
    try:
        username = (await asyncio.wait_for(bot.me(), timeout=6)).username
    except Exception as exc:
        print(f"Winter27: button unavailable {type(exc).__name__}", flush=True)
        return None
    if username:
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="🎄 Открыть Зимний улей", url=f"https://t.me/{username}?startapp=winter27",
        )]])


async def _greet(bot, chat_id, keyboard):
    if CARD.is_file():
        try:
            return await bot.send_animation(
                chat_id, animation=FSInputFile(CARD), caption=GREETING, reply_markup=keyboard,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            # Retry text only on a definite rejection, never after an ambiguous timeout.
            if not any(reason in str(exc).lower() for reason in (
                "send_gifs_forbidden", "send_media_forbidden", "send_videos_forbidden",
                "not enough rights to send", "can't send animations", "can't send gifs",
                "not allowed to send", "animation_invalid", "video_content_type_invalid",
            )):
                raise
            print("Winter27: animation rejected, using text", flush=True)
    return await bot.send_message(chat_id, GREETING, reply_markup=keyboard)


async def announce(bot):
    chats = get_registered_chats()
    keyboard = await _event_keyboard(bot) if chats else None

    async def deliver(chat_id):
        if not _reserve(chat_id):
            return
        try:
            await asyncio.wait_for(_greet(bot, chat_id, keyboard), timeout=30)
        except Exception as exc:
            print(f"Winter27: send failed {type(exc).__name__}", flush=True)
            if not handle_unavailable_chat(chat_id, exc):
                return
            status = "unavailable"
        else:
            status = "sent"
        with connect() as db:
            db.execute("UPDATE winter27_greetings SET status=? WHERE chat_id=?", (status, chat_id))

    for offset in range(0, len(chats), 5):
        await asyncio.gather(*(deliver(cid) for cid in chats[offset:offset + 5]))
        if offset + 5 < len(chats):
            await asyncio.sleep(0.3)
    with connect() as db:
        sent = db.execute("SELECT COUNT(*) FROM winter27_greetings WHERE status='sent'").fetchone()[0]
        pending = db.execute("SELECT COUNT(*) FROM winter27_greetings WHERE status='pending' AND attempts<4").fetchone()[0]
    print(f"Winter27: sent={sent}, groups={len(chats)}, retryable={pending}", flush=True)
    return pending


async def scheduler(bot):
    while bot_now() < ANNOUNCE_UNTIL:
        delay = (START - bot_now()).total_seconds()
        if delay > 0:
            await asyncio.sleep(min(delay, 60))
            continue
        try:
            if not await announce(bot):
                return
        except Exception as exc:
            print(f"Winter27: scheduler error {type(exc).__name__}", flush=True)
        await asyncio.sleep(30)
