import os
import random
import asyncio
import html
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.enums import ParseMode, ChatType, ChatMemberStatus
from aiogram.client.default import DefaultBotProperties
from aiogram.types import Message, CallbackQuery, ChatMemberUpdated
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

import winter
from rp_actions import ACTIONS, ALIASES
from database import (
    init_db,
    upsert_user,
    record_action,
    get_pair,
    get_user,
    get_user_action_count,
    top_pairs,
    top_actions_between,
)
from honey import (
    init_honey_db,
    register_chat,
    deactivate_chat,
    get_wallet,
    get_giveaway,
    claim_honey,
    honey_keyboard,
    giveaway_text,
    finished_text,
    expired_text,
    honey_scheduler,
    honey_expiration_scheduler,
    refresh_active_giveaway_messages,
)
from farm import (
    init_farm_db,
    get_farm,
    collect_farm,
    upgrade_farm,
    farm_keyboard,
)
from gifts import (
    init_gifts_db,
    shop_keyboard,
    gift_inventory_keyboard,
    purchase_gift,
    transfer_gift,
    get_gift_collection,
)
from profiles import (
    PROFILE_FIELDS,
    init_profiles_db,
    get_profile,
    profile_is_empty,
    set_profile_field,
    touch_chat_member,
    record_member_join,
    record_chat_message,
    get_chat_activity,
    get_extended_profile_stats,
    profile_view_keyboard,
    profile_stats_keyboard,
    profile_edit_keyboard,
    gender_keyboard,
    profile_cancel_keyboard,
)

from marriage import (
    init_marriage_db,
    proposal_keyboard,
    divorce_keyboard,
    create_proposal,
    get_proposal,
    accept_proposal,
    reject_proposal,
    get_active_marriage,
    get_marriage_by_id,
    marriage_state,
    format_marriage_age,
    apply_rp_health,
    apply_bonus_health,
    divorce_marriage,
    marriage_decay_scheduler,
)

from config import init_config_db, get_int, get_setting
from greetings import (
    init_greetings_db,
    get_greeting_settings,
    set_greeting_enabled,
    format_welcome,
    format_farewell,
)
from vip import init_vip_db, get_vip_status, purchase_vip, vip_keyboard
from backup import backup_scheduler
from admin_panel import register_admin_handlers

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Переменная окружения BOT_TOKEN не найдена.")

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()
register_admin_handlers(dp)

# Ограничитель исходящих сообщений Telegram.
# В группе бот не должен отправлять слишком много сообщений за короткий промежуток:
# Telegram рекомендует не превышать ~1 сообщение/сек. в один чат
# и не более 20 сообщений/мин. в группе.
_group_send_locks = defaultdict(asyncio.Lock)
_group_send_times = defaultdict(deque)


async def _wait_for_group_send_slot(chat_id: int):
    times = _group_send_times[chat_id]

    while True:
        now = time.monotonic()

        # Удаляем отправки старше минуты.
        while times and now - times[0] >= 60.0:
            times.popleft()

        delay = 0.0

        # Не чаще одного исходящего SendMessage примерно в секунду.
        if times:
            delay = max(delay, 1.05 - (now - times[-1]))

        # Не больше 20 сообщений за последние 60 секунд.
        if len(times) >= 20:
            delay = max(delay, 60.10 - (now - times[0]))

        if delay <= 0:
            return

        await asyncio.sleep(delay)


@bot.session.middleware()
async def telegram_rate_limit_middleware(make_request, current_bot, method):
    """
    Защищает весь бот от Telegram 429/Flood control.

    SendMessage в группах ставятся в общую очередь для конкретного чата.
    Если Telegram всё же вернул RetryAfter, ждём указанное им время
    и повторяем запрос вместо того, чтобы выбрасывать ошибку в handler.
    """
    chat_id = getattr(method, "chat_id", None)
    is_group_send = (
        isinstance(method, SendMessage)
        and isinstance(chat_id, int)
        and chat_id < 0
    )

    async def send_with_retry():
        while True:
            try:
                return await make_request(current_bot, method)
            except TelegramRetryAfter as exc:
                wait_seconds = max(1.0, float(exc.retry_after)) + 0.5
                print(
                    f"Telegram flood control: chat={chat_id}, "
                    f"retry_after={exc.retry_after}s"
                )
                await asyncio.sleep(wait_seconds)

    if not is_group_send:
        return await send_with_retry()

    # Все SendMessage одного группового чата проходят последовательно.
    async with _group_send_locks[chat_id]:
        await _wait_for_group_send_slot(chat_id)
        result = await send_with_retry()
        _group_send_times[chat_id].append(time.monotonic())
        return result


# Короткий антиспам только для RP-действий.
COOLDOWN_SECONDS = 2.0
last_action_time = {}


class ProfileEdit(StatesGroup):
    waiting_value = State()


async def safe_edit_text(message, text: str, reply_markup=None):
    """Игнорирует безвредную ошибку Telegram, если сообщение уже имеет тот же текст/кнопки."""
    try:
        return await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return None
        raise


def normalize(text: str) -> str:
    return " ".join(
        (text or "")
        .strip()
        .lower()
        .replace("ё", "е")
        .split()
    )


# Дополнительно нормализуем алиасы с ё/е.
NORMALIZED_ALIASES = {normalize(alias): key for alias, key in ALIASES.items()}


def mention(user) -> str:
    name = html.escape(user.full_name or "Пользователь")
    return f'<a href="tg://user?id={user.id}">{name}</a>'


def mention_by_id(user_id: int, name: str | None) -> str:
    safe = html.escape(name or "Пользователь")
    return f'<a href="tg://user?id={user_id}">{safe}</a>'


def relationship_level(points: int) -> str:
    if points < 10:
        return "🌱 Незнакомцы"
    if points < 30:
        return "🙂 Знакомые"
    if points < 80:
        return "🤝 Друзья"
    if points < 150:
        return "💛 Близкие"
    if points < 300:
        return "💞 Очень близкие"
    if points < 600:
        return "💖 Неразлучные"
    return "✨ Особая связь"


def action_list_text() -> str:
    rows = []
    for data in ACTIONS.values():
        rows.append(f"• <code>{html.escape(data['aliases'][0])}</code> — {data['title']}")
    return "\n".join(rows)


def farm_card_text(user_link: str, farm: dict) -> str:
    stored = int(float(farm["stored"]))
    level = int(farm["level"])

    lines = [
        f"🐝 <b>Медовая ферма {user_link}</b>",
        "",
        f"Уровень: <b>{level}</b>",
        f"🍯 Производство: <b>{farm['production']} мёдика в сутки</b>",
        f"📦 В сотах: <b>{stored} / {farm['capacity']} 🍯</b>",
    ]

    if farm.get("vip_active"):
        lines.append(
            f"👑 VIP-бонус: производство {farm['base_production']} → {farm['production']} · "
            f"вместимость {farm['base_capacity']} → {farm['capacity']}"
        )

    if stored >= int(farm["capacity"]):
        lines.append("⚠️ <b>Соты заполнены — производство остановлено.</b>")

    if farm["upgrade_cost"] is None:
        lines.extend(["", "👑 <b>Максимальный уровень фермы.</b>"])
    else:
        next_level = level + 1
        lines.extend([
            "",
            f"⬆️ Следующий уровень: <b>{next_level}</b>",
            f"💰 Улучшение: <b>{farm['upgrade_cost']} 🍯</b>",
        ])

    return "\n".join(lines)


def gift_shop_text(balance: int) -> str:
    return (
        "🎁 <b>Магазин подарков</b>\n\n"
        f"Твой баланс: <b>{balance} 🍯</b>\n\n"
        "Покупай подарки в свою коллекцию. "
        "Потом их можно подарить другому участнику командой "
        "<code>подарить</code> ответом на его сообщение.\n\n"
        "Выбери подарок:"
    )


def gift_send_text(recipient_link: str, collection: dict) -> str:
    if not collection["items"]:
        return (
            "🎁 <b>Подарить</b>\n\n"
            f"Получатель: {recipient_link}\n\n"
            "У тебя пока нет подарков. Купи их командой <code>магазин</code>."
        )

    return (
        "🎁 <b>Подарить</b>\n\n"
        f"Получатель: {recipient_link}\n"
        f"Подарков у тебя: <b>{collection['total']}</b>\n\n"
        "Выбери, что хочешь подарить:"
    )


def gift_collection_text(user_link: str, collection: dict) -> str:
    if not collection["items"]:
        return (
            f"🎁 <b>Подарки {user_link}</b>\n\n"
            "Пока подарков нет."
        )

    rows = [
        f"{item['emoji']} {item['name']} ×<b>{item['count']}</b>"
        for item in collection["items"]
    ]
    return (
        f"🎁 <b>Подарки {user_link}</b>\n\n"
        + "\n".join(rows)
        + f"\n\nВсего подарков: <b>{collection['total']}</b>"
    )


def vip_card_text(user_link: str, user_id: int) -> str:
    status = get_vip_status(user_id)
    d7 = get_int("vip.days.7", 7)
    d30 = get_int("vip.days.30", 30)
    p7 = get_int("vip.price.7", 250)
    p30 = get_int("vip.price.30", 750)
    prod = get_int("vip.farm_production_bonus_pct", 20)
    cap = get_int("vip.farm_capacity_bonus_pct", 25)
    giveaway = get_int("vip.giveaway_bonus_pct", 10)

    if status.get("active"):
        try:
            until = datetime.fromisoformat(status["expires_at"]).strftime("%d.%m.%Y %H:%M")
        except Exception:
            until = "неизвестно"
        state = (
            "Статус: <b>✅ активен</b>\n"
            f"Действует до: <b>{until}</b>\n"
            f"Осталось: <b>{status['remaining_days']} дн. {status['remaining_hours']} ч.</b>"
        )
    else:
        state = "Статус: <b>не активен</b>"

    return (
        f"👑 <b>VIP {user_link}</b>\n\n"
        f"{state}\n\n"
        "<b>Бонусы:</b>\n"
        f"🐝 Производство фермы: <b>+{prod}%</b>\n"
        f"📦 Вместимость фермы: <b>+{cap}%</b>\n"
        f"🍯 Порция в раздаче: <b>+{giveaway}%</b>\n\n"
        f"{d7} дней — <b>{p7} 🍯</b>\n"
        f"{d30} дней — <b>{p30} 🍯</b>"
    )



def _profile_duration_text(activity: dict) -> str:
    days = int(activity.get("membership_days") or 0)
    if activity.get("membership_exact"):
        if days == 0:
            return "сегодня"
        return f"{days} дн."

    if not activity.get("first_seen_at"):
        return "пока нет данных"

    if days == 0:
        return "сегодня"
    return f"{days} дн."


def _profile_last_seen_text(value: str | None) -> str:
    if not value:
        return "пока нет данных"
    try:
        dt = datetime.fromisoformat(value)
    except Exception:
        return "неизвестно"

    now = datetime.utcnow() + timedelta(hours=3)
    if dt.date() == now.date():
        return f"сегодня в {dt:%H:%M}"
    if dt.date() == (now - timedelta(days=1)).date():
        return f"вчера в {dt:%H:%M}"
    return dt.strftime("%d.%m.%Y в %H:%M")


def profile_card_text(
    user_link: str,
    profile: dict,
    activity: dict | None = None,
    user_id: int | None = None,
) -> str:
    def safe(value, empty="не указано"):
        if value is None or value == "":
            return f"<i>{empty}</i>"
        return html.escape(str(value))

    lines = [
        f"👤 <b>Анкета {user_link}</b>",
        "",
        f"🏷 Имя / ник: <b>{safe(profile.get('display_name'))}</b>",
        f"🎂 Возраст: <b>{safe(profile.get('age'))}</b>",
        f"🏙 Город: <b>{safe(profile.get('city'))}</b>",
        f"⚧ Пол: <b>{safe(profile.get('gender'))}</b>",
        "",
        f"📝 <b>О себе:</b>\n{safe(profile.get('bio'))}",
    ]

    if user_id is not None:
        earned = winter.badges(user_id)
        if earned:
            lines.extend(["", "🎄 <b>Зимний улей · 2027</b>", *earned])
        vip = get_vip_status(user_id)
        if vip.get("active"):
            try:
                vip_until = datetime.fromisoformat(vip["expires_at"]).strftime("%d.%m.%Y")
            except Exception:
                vip_until = "активен"
            lines.extend(["", f"👑 <b>VIP</b> · до <b>{vip_until}</b>"])

    if activity is not None:
        duration_label = (
            "📅 В группе"
            if activity.get("membership_exact")
            else "👀 Бот наблюдает"
        )
        rank = (
            f" · 🏆 #{activity['rank_30d']}"
            if activity.get("rank_30d")
            else ""
        )
        lines.extend([
            "",
            "──────────────",
            "📊 <b>Активность в этом чате</b>",
            f"{duration_label}: <b>{_profile_duration_text(activity)}</b>",
            f"💬 Сообщений: <b>{activity.get('message_count', 0)}</b>",
            f"🔥 За 7 дней: <b>{activity.get('messages_7d', 0)}</b>",
            f"⭐ {activity.get('activity_level', '🌙 Тихоня')}{rank}",
        ])

    if profile_is_empty(profile):
        lines.extend([
            "",
            "Анкета пока не заполнена.",
        ])

    return "\n".join(lines)


def profile_stats_text(user_link: str, stats: dict) -> str:
    activity = stats["activity"]
    rp = stats["rp"]
    honey = stats["honey"]
    gifts = stats["gifts"]
    marriage = stats.get("marriage")
    vip = stats.get("vip")

    duration_label = (
        "📅 В группе"
        if activity.get("membership_exact")
        else "👀 Бот наблюдает"
    )
    rank_text = (
        f"#{activity['rank_30d']} из активных участников"
        if activity.get("rank_30d")
        else "пока без места"
    )
    weekday = activity.get("busiest_weekday") or "пока нет данных"

    favorite_action = rp.get("favorite_action")
    favorite_action_text = (
        f"{favorite_action['title']} — {favorite_action['count']} раз"
        if favorite_action
        else "пока нет"
    )

    closest = rp.get("closest_partner")
    closest_text = (
        f"{mention_by_id(closest['user_id'], closest['name'])} "
        f"— {closest['closeness']} близости"
        if closest
        else "пока нет"
    )

    farm_text = (
        f"{stats['farm_level']} уровень"
        if stats.get("farm_level") is not None
        else "ещё не создана"
    )

    lines = [
        f"📊 <b>Расширенная анкета {user_link}</b>",
        "",
        "<b>Активность в чате</b>",
        f"{duration_label}: <b>{_profile_duration_text(activity)}</b>",
        f"💬 Всего сообщений: <b>{activity['message_count']}</b>",
        f"🔥 За 7 дней: <b>{activity['messages_7d']}</b>",
        f"📈 За 30 дней: <b>{activity['messages_30d']}</b>",
        f"⭐ Уровень: <b>{activity['activity_level']}</b>",
        f"🏆 Место за 30 дней: <b>{rank_text}</b>",
        f"🔥 Серия активности: <b>{activity['streak_days']} дн.</b>",
        f"📊 Среднее: <b>{activity['average_per_day']:.1f} сообщ./день</b>",
        f"📆 Самый активный день: <b>{html.escape(weekday)}</b>",
        f"🕒 Последняя активность: <b>{_profile_last_seen_text(activity.get('last_seen_at'))}</b>",
        "",
        "<b>💞 RP-статистика</b>",
        f"🎭 RP-действий: <b>{rp['total_actions']}</b>",
        f"❤️ Общая близость: <b>{rp['total_closeness']}</b>",
        f"👥 RP-партнёров: <b>{rp['partners']}</b>",
        f"🌹 Любимое действие: <b>{favorite_action_text}</b>",
        f"💗 Самая близкая связь: {closest_text}",
        "",
        "<b>🍯 Мёдик и подарки</b>",
        f"🍯 Баланс: <b>{honey['balance']} 🍯</b>",
        f"📦 Всего заработано: <b>{honey['total_earned']} 🍯</b>",
        f"🐝 Ферма: <b>{farm_text}</b>",
        f"🎁 Подарков отправлено: <b>{gifts['sent']}</b>",
        f"🎀 Подарков получено: <b>{gifts['received']}</b>",
    ]

    if marriage:
        lines.extend([
            "",
            "<b>💍 Отношения</b>",
            f"❤️ В браке с: {mention_by_id(marriage['partner_id'], marriage['partner_name'])}",
            f"📅 Вместе: <b>{stats.get('marriage_days', 0)} дн.</b>",
            f"💗 Здоровье брака: <b>{int(round(marriage['health']))}%</b>",
        ])

    if vip and vip.get("active"):
        try:
            vip_until = datetime.fromisoformat(vip["expires_at"]).strftime("%d.%m.%Y %H:%M")
        except Exception:
            vip_until = "неизвестно"
        lines.extend([
            "",
            "<b>👑 VIP</b>",
            f"Действует до: <b>{vip_until}</b>",
        ])

    lines.extend(["", "<b>🏅 Достижения</b>"])
    achievements = stats.get("achievements") or []
    if achievements:
        lines.extend(f"• {item}" for item in achievements)
    else:
        lines.append("<i>Пока нет открытых достижений.</i>")

    if not activity.get("membership_exact"):
        lines.extend([
            "",
            "<i>ℹ️ Для старых участников Telegram не отдаёт боту историческую дату вступления. "
            "Поэтому «Бот наблюдает» считается с момента, когда эта версия впервые увидела пользователя.</i>",
        ])

    return "\n".join(lines)


def profile_edit_menu_text(user_link: str, profile: dict) -> str:
    return (
        f"✏️ <b>Редактирование анкеты {user_link}</b>\n\n"
        "Выбери поле, которое хочешь изменить.\n"
        "Текущие данные сохраняются автоматически."
    )


def profile_field_prompt(field: str) -> str:
    prompts = {
        "display_name": (
            "🏷 <b>Имя / ник</b>\n\n"
            "Отправь имя или ник, который будет отображаться в анкете.\n"
            "Максимум 40 символов."
        ),
        "age": (
            "🎂 <b>Возраст</b>\n\n"
            "Отправь возраст числом от 1 до 120."
        ),
        "city": (
            "🏙 <b>Город</b>\n\n"
            "Отправь название города.\n"
            "Максимум 60 символов."
        ),
        "bio": (
            "📝 <b>О себе</b>\n\n"
            "Напиши несколько слов о себе.\n"
            "Максимум 400 символов."
        ),
    }

    base = prompts.get(field, "Отправь новое значение.")
    return base + "\n\nЧтобы очистить поле, отправь <code>-</code>."




async def remember_group_chat(message: Message):
    if message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
        chat_type = (
            message.chat.type.value
            if hasattr(message.chat.type, "value")
            else str(message.chat.type)
        )
        register_chat(
            message.chat.id,
            chat_type,
            message.chat.title or "",
        )


@dp.message(Command("winter"))
@dp.message(F.text.func(lambda value: bool(value) and normalize(value) in {"елка", "зимний улей"}))
async def winter_present(message: Message):
    user = message.from_user
    if not user or user.is_bot or message.sender_chat or not winter.active():
        return
    upsert_user(user.id, user.full_name)
    await remember_group_chat(message)
    result = winter.open_present(user.id)
    if result:
        await message.reply(f"{mention(user)}\n{result}", disable_notification=True)


@dp.message(Command("start"))
async def cmd_start(message: Message):
    upsert_user(message.from_user.id, message.from_user.full_name)
    await remember_group_chat(message)
    if message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
        record_chat_message(message.chat.id, message.from_user.id)
    await message.answer(
        "🐝 <b>MurrlyBot работает!</b>\n\n"
        "Это RP-бот для групповых чатов.\n"
        "Чтобы выполнить действие, <b>ответь на сообщение участника</b> "
        "и напиши действие обычным сообщением.\n\n"
        "Например: <code>обнять</code>, <code>поцеловать</code>, "
        "<code>погладить</code>.\n\n"
        "📖 <code>рп команды</code> — все действия\n"
        "💕 <code>отношения</code> — ответом на сообщение человека\n"
        "👤 <code>рп профиль</code> — твоя статистика\n"
        "🏆 <code>рп топ</code> — пары чата\n"
        "💍 <code>заключить брак</code> — ответом на сообщение\n"
        "❤️ <code>брак</code> — состояние твоего брака\n"
        "💔 <code>развестись</code> — расторгнуть брак\n"
        "🍯 <code>копилка</code> — твой запас мёдика\n"
        "🐝 <code>ферма</code> — медовая ферма\n"
        "🎁 <code>магазин</code> — купить подарки себе\n"
        "🎀 <code>подарки</code> — твоя коллекция подарков\n"
        "💝 <code>подарить</code> — ответом на сообщение получателя\n"
        "👤 <code>анкета</code> — твоя анкета или анкета пользователя через reply\n"
        "📜 <code>правила</code> — правила чата\n"
        "👋 <code>/greetings</code> — настройки приветствий в группе"
        + ("\n🎄 /winter — открыть подарок «Зимнего улья»" if winter.active() else "")
    )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await cmd_start(message)


@dp.message(Command("rules"))
async def cmd_rules(message: Message):
    rules = get_setting("rules.text", "Правила пока не опубликованы.") or "Правила пока не опубликованы."
    await message.answer(
        "📜 <b>ПРАВИЛА ЧАТА</b>\n\n" + html.escape(str(rules))
    )


@dp.message(Command("vip"))
async def cmd_vip(message: Message):
    if not message.from_user:
        return
    upsert_user(message.from_user.id, message.from_user.full_name)
    await message.answer(
        vip_card_text(mention(message.from_user), message.from_user.id),
        reply_markup=vip_keyboard(message.from_user.id),
    )


@dp.my_chat_member()
async def bot_membership_changed(event: ChatMemberUpdated):
    """Реагируем на удаление и повторное добавление бота в группу."""
    if event.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return

    status = event.new_chat_member.status
    if status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
        deactivate_chat(event.chat.id)
    elif status in {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
        ChatMemberStatus.RESTRICTED,
    }:
        # В aiogram/Telegram chat.type иногда уже обычная строка, а не Enum.
        # Поддерживаем оба варианта: "supergroup" и ChatType.SUPERGROUP.
        chat_type = getattr(event.chat.type, "value", event.chat.type)
        register_chat(event.chat.id, str(chat_type), event.chat.title or "")


async def _can_manage_group_greetings(message: Message) -> bool:
    """Only group administrators may change welcome/farewell settings."""
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat and sender_chat.id == message.chat.id:
        # Anonymous administrator messages are posted on behalf of the group.
        return True
    if not message.from_user:
        return False
    try:
        membership = await message.bot.get_chat_member(
            message.chat.id, message.from_user.id
        )
        return membership.status in {
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.CREATOR,
        }
    except Exception as exc:
        print(f"Greetings: could not check admin rights in {message.chat.id}: {exc}")
        return False


@dp.message(Command("greetings"))
async def cmd_greetings(message: Message):
    """Chat admin toggles: /greetings on|off|welcome on|goodbye off."""
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.answer("👋 Настройки приветствий доступны только в групповых чатах.")
        return

    await remember_group_chat(message)
    args = [part.lower() for part in (message.text or "").split()[1:]]
    kinds = []
    enabled = None
    if len(args) == 1 and args[0] in {"on", "off"}:
        kinds = ["welcome", "goodbye"]
        enabled = args[0] == "on"
    elif (
        len(args) == 2
        and args[0] in {"welcome", "goodbye"}
        and args[1] in {"on", "off"}
    ):
        kinds = [args[0]]
        enabled = args[1] == "on"

    if kinds:
        if not await _can_manage_group_greetings(message):
            await message.answer("🔒 Менять приветствия могут только администраторы группы.")
            return
        for kind in kinds:
            set_greeting_enabled(message.chat.id, kind, enabled)

    settings = get_greeting_settings(message.chat.id)
    welcome_label = "✅ включено" if settings["welcome"] else "❌ выключено"
    goodbye_label = "✅ включено" if settings["goodbye"] else "❌ выключено"
    await message.answer(
        "🐝 <b>Приветствия MurrlyBot</b>\n\n"
        f"👋 При входе: {welcome_label}\n"
        f"🍂 При выходе: {goodbye_label}\n\n"
        "Команды для администраторов:\n"
        "<code>/greetings on</code> — включить оба\n"
        "<code>/greetings off</code> — отключить оба\n"
        "<code>/greetings welcome on</code> — включить приветствия\n"
        "<code>/greetings welcome off</code> — отключить приветствия\n"
        "<code>/greetings goodbye on</code> — включить прощания\n"
        "<code>/greetings goodbye off</code> — отключить прощания"
    )


@dp.message(F.new_chat_members)
async def new_chat_members_handler(message: Message):
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return

    await remember_group_chat(message)

    people = []
    for member in message.new_chat_members or []:
        if member.is_bot:
            continue
        upsert_user(member.id, member.full_name)
        record_member_join(message.chat.id, member.id)
        people.append(mention(member))

    # One message per join event even if several people joined together.
    if people and get_greeting_settings(message.chat.id)["welcome"]:
        try:
            await message.answer(
                format_welcome(people),
                disable_notification=True,
            )
        except Exception as exc:
            # Missing chat send permission must not break membership statistics.
            print(f"Greetings: could not welcome members in {message.chat.id}: {exc}")


@dp.message(F.left_chat_member)
async def left_chat_member_handler(message: Message):
    """Farewell only for human members; never delete their saved statistics."""
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        return

    member = message.left_chat_member
    if not member or member.is_bot:
        return

    if get_greeting_settings(message.chat.id)["goodbye"]:
        try:
            await message.answer(
                format_farewell(mention(member)),
                disable_notification=True,
            )
        except Exception as exc:
            print(f"Greetings: could not send farewell in {message.chat.id}: {exc}")


@dp.message(
    F.photo
    | F.video
    | F.sticker
    | F.animation
    | F.document
    | F.voice
    | F.video_note
    | F.audio
)
async def activity_media_handler(message: Message):
    if (
        not message.from_user
        or message.from_user.is_bot
        or message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}
    ):
        return

    upsert_user(message.from_user.id, message.from_user.full_name)
    await remember_group_chat(message)
    record_chat_message(message.chat.id, message.from_user.id)


async def send_profile_card(message: Message):
    if not message.from_user:
        return

    upsert_user(message.from_user.id, message.from_user.full_name)
    await remember_group_chat(message)

    target = (
        message.reply_to_message.from_user
        if message.reply_to_message and message.reply_to_message.from_user
        else message.from_user
    )

    if target.is_bot:
        await message.reply("👤 У ботов анкеты нет.")
        return

    upsert_user(target.id, target.full_name)
    profile = get_profile(target.id)
    is_owner = target.id == message.from_user.id

    chat_id = None
    activity = None
    if message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
        chat_id = message.chat.id

        # Сама команда анкеты тоже является активностью пользователя.
        record_chat_message(chat_id, message.from_user.id)

        # Если смотрим чужую анкету, просто запоминаем человека,
        # но не прибавляем ему сообщение.
        if target.id != message.from_user.id:
            touch_chat_member(chat_id, target.id)

        activity = get_chat_activity(chat_id, target.id)

    await message.answer(
        profile_card_text(mention(target), profile, activity, target.id),
        reply_markup=profile_view_keyboard(
            target.id,
            filled=not profile_is_empty(profile),
            chat_id=chat_id,
            is_owner=is_owner,
        ),
    )


@dp.message(Command("profile"))
async def cmd_profile(message: Message):
    await send_profile_card(message)


@dp.message(Command("anketa"))
async def cmd_anketa(message: Message):
    await send_profile_card(message)


@dp.callback_query(F.data.startswith("profile:"))
async def profile_callback_handler(callback: CallbackQuery, state: FSMContext):
    if not callback.from_user or not callback.data:
        return

    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer("Некорректное действие.", show_alert=True)
        return

    action = parts[1]

    # profile:stats:<user_id>:<chat_id>
    # profile:back:<user_id>:<chat_id>
    if action in {"stats", "back"}:
        if len(parts) != 4:
            await callback.answer("Некорректная анкета.", show_alert=True)
            return

        try:
            target_id = int(parts[2])
            chat_id = int(parts[3])
        except ValueError:
            await callback.answer("Некорректная анкета.", show_alert=True)
            return

        if not callback.message or callback.message.chat.id != chat_id:
            await callback.answer(
                "Эта кнопка относится к другому чату.",
                show_alert=True,
            )
            return

        stored_user = get_user(target_id)
        user_link = mention_by_id(
            target_id,
            stored_user["name"] if stored_user else "Пользователь",
        )

        if action == "stats":
            stats = get_extended_profile_stats(chat_id, target_id)
            stats["vip"] = get_vip_status(target_id)
            await callback.answer()
            await safe_edit_text(
                callback.message,
                profile_stats_text(user_link, stats),
                reply_markup=profile_stats_keyboard(target_id, chat_id),
            )
            return

        profile = get_profile(target_id)
        activity = get_chat_activity(chat_id, target_id)
        is_owner = callback.from_user.id == target_id

        await callback.answer()
        await safe_edit_text(
            callback.message,
            profile_card_text(user_link, profile, activity, target_id),
            reply_markup=profile_view_keyboard(
                target_id,
                filled=not profile_is_empty(profile),
                chat_id=chat_id,
                is_owner=is_owner,
            ),
        )
        return

    # profile:edit:<user_id>
    if action in {"edit", "done", "cancel"}:
        if len(parts) != 3:
            await callback.answer("Некорректное действие.", show_alert=True)
            return

        try:
            owner_id = int(parts[2])
        except ValueError:
            await callback.answer("Некорректная анкета.", show_alert=True)
            return

        if callback.from_user.id != owner_id:
            await callback.answer(
                "🐝 Редактировать можно только свою анкету.",
                show_alert=True,
            )
            return

        profile = get_profile(owner_id)
        user_link = mention(callback.from_user)

        if action == "edit":
            await state.clear()
            await callback.answer()
            if callback.message:
                await callback.message.edit_text(
                    profile_edit_menu_text(user_link, profile),
                    reply_markup=profile_edit_keyboard(owner_id),
                )
            return

        if action == "done":
            await state.clear()
            await callback.answer("Анкета сохранена.")
            profile = get_profile(owner_id)
            if callback.message:
                chat_id = (
                    callback.message.chat.id
                    if callback.message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}
                    else None
                )
                activity = (
                    get_chat_activity(chat_id, owner_id)
                    if chat_id is not None
                    else None
                )
                await safe_edit_text(
                    callback.message,
                    profile_card_text(user_link, profile, activity, owner_id),
                    reply_markup=profile_view_keyboard(
                        owner_id,
                        filled=not profile_is_empty(profile),
                        chat_id=chat_id,
                        is_owner=True,
                    ),
                )
            return

        if action == "cancel":
            await state.clear()
            await callback.answer("Редактирование отменено.")
            profile = get_profile(owner_id)
            if callback.message:
                chat_id = (
                    callback.message.chat.id
                    if callback.message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}
                    else None
                )
                activity = (
                    get_chat_activity(chat_id, owner_id)
                    if chat_id is not None
                    else None
                )
                await safe_edit_text(
                    callback.message,
                    profile_card_text(user_link, profile, activity, owner_id),
                    reply_markup=profile_view_keyboard(
                        owner_id,
                        filled=not profile_is_empty(profile),
                        chat_id=chat_id,
                        is_owner=True,
                    ),
                )
            return

    # profile:field:<field>:<user_id>
    if action == "field":
        if len(parts) != 4:
            await callback.answer("Некорректное поле.", show_alert=True)
            return

        field = parts[2]
        try:
            owner_id = int(parts[3])
        except ValueError:
            await callback.answer("Некорректная анкета.", show_alert=True)
            return

        if callback.from_user.id != owner_id:
            await callback.answer(
                "🐝 Редактировать можно только свою анкету.",
                show_alert=True,
            )
            return

        if field not in PROFILE_FIELDS:
            await callback.answer("Неизвестное поле.", show_alert=True)
            return

        await state.clear()

        if field == "gender":
            await callback.answer()
            if callback.message:
                await callback.message.edit_text(
                    "⚧ <b>Пол</b>\n\nВыбери вариант:",
                    reply_markup=gender_keyboard(owner_id),
                )
            return

        await state.set_state(ProfileEdit.waiting_value)
        await state.update_data(field=field, owner_id=owner_id)
        await callback.answer()

        if callback.message:
            await callback.message.edit_text(
                profile_field_prompt(field),
                reply_markup=profile_cancel_keyboard(owner_id),
            )
        return

    # profile:gender:<value>:<user_id>
    if action == "gender":
        if len(parts) != 4:
            await callback.answer("Некорректный выбор.", show_alert=True)
            return

        raw_value = parts[2]
        try:
            owner_id = int(parts[3])
        except ValueError:
            await callback.answer("Некорректная анкета.", show_alert=True)
            return

        if callback.from_user.id != owner_id:
            await callback.answer(
                "🐝 Редактировать можно только свою анкету.",
                show_alert=True,
            )
            return

        value = None if raw_value == "clear" else raw_value
        set_profile_field(owner_id, "gender", value)
        await state.clear()

        profile = get_profile(owner_id)
        await callback.answer("Поле сохранено.")

        if callback.message:
            await callback.message.edit_text(
                profile_edit_menu_text(mention(callback.from_user), profile),
                reply_markup=profile_edit_keyboard(owner_id),
            )
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


@dp.callback_query(F.data.startswith("vip:"))
async def vip_callback_handler(callback: CallbackQuery):
    if not callback.from_user or not callback.data:
        return
    parts = callback.data.split(":")
    if len(parts) != 4 or parts[1] != "buy":
        await callback.answer("Некорректное действие VIP.", show_alert=True)
        return
    try:
        days = int(parts[2])
        owner_id = int(parts[3])
    except ValueError:
        await callback.answer("Некорректное действие VIP.", show_alert=True)
        return
    if callback.from_user.id != owner_id:
        await callback.answer("👑 Эта кнопка предназначена не тебе.", show_alert=True)
        return

    result = purchase_vip(owner_id, days)
    if result["status"] == "disabled":
        await callback.answer("VIP временно отключён администратором.", show_alert=True)
        return
    if result["status"] == "insufficient":
        await callback.answer(f"Не хватает {result['need']} 🍯.", show_alert=True)
        return
    if result["status"] != "ok":
        await callback.answer("Не удалось купить VIP.", show_alert=True)
        return

    await callback.answer(f"👑 VIP продлён на {result['days']} дней!")
    if callback.message:
        await callback.message.answer(
            f"👑 {mention(callback.from_user)} активировал VIP на <b>{result['days']} дней</b> за "
            f"<b>{result['price']} 🍯</b>.\nОсталось в копилке: <b>{result['balance']} 🍯</b>"
        )
        await safe_edit_text(
            callback.message,
            vip_card_text(mention(callback.from_user), owner_id),
            reply_markup=vip_keyboard(owner_id),
        )


@dp.callback_query(F.data.startswith("honey:"))
async def honey_claim_handler(callback: CallbackQuery):
    if not callback.from_user or not callback.data:
        return

    try:
        giveaway_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректная раздача.", show_alert=True)
        return

    upsert_user(callback.from_user.id, callback.from_user.full_name)
    result = claim_honey(giveaway_id, callback.from_user.id)

    if result["status"] == "already":
        await callback.answer(
            "Ты уже забрал мёдик из этой раздачи 🐝",
            show_alert=True,
        )
        return

    if result["status"] == "ended":
        await callback.answer("Мёдик уже разобрали 🍯", show_alert=True)
        return

    if result["status"] == "expired":
        await callback.answer("⏰ Раздача уже закончилась.", show_alert=True)
        giveaway = get_giveaway(giveaway_id)
        if callback.message and giveaway:
            try:
                await callback.message.edit_text(
                    expired_text(
                        giveaway["remaining"],
                        giveaway["participants"],
                        giveaway["total_amount"],
                    ),
                    reply_markup=None,
                )
            except Exception as exc:
                print(f"Honey expired message edit failed: {exc}")
        return

    await callback.answer(f"+{result['amount']} 🍯 в твою копилку!")

    if callback.message:
        user_link = mention(callback.from_user)
        bonus_line = " <b>👑 VIP-бонус!</b>" if result.get("vip_bonus") else ""
        await callback.message.answer(
            f"🍯 {user_link} забрал <b>{result['amount']} мёдика!</b>{bonus_line}\n\n"
            f"В копилке: <b>{result['balance']} 🍯</b>\n"
            f"В улье осталось: <b>{result['remaining']} 🍯</b>"
        )

        try:
            if result["active"]:
                giveaway = get_giveaway(giveaway_id)
                closes_at = None
                if giveaway and giveaway.get("expires_at"):
                    try:
                        closes_at = datetime.fromisoformat(
                            giveaway["expires_at"]
                        ).strftime("%H:%M")
                    except Exception:
                        closes_at = None

                await callback.message.edit_text(
                    giveaway_text(
                        result["remaining"],
                        closes_at=closes_at,
                        total_amount=(giveaway["total_amount"] if giveaway else result.get("total_amount")),
                    ),
                    reply_markup=honey_keyboard(giveaway_id),
                )
            else:
                await callback.message.edit_text(
                    finished_text(result["participants"], result.get("total_amount")),
                    reply_markup=None,
                )
        except Exception as exc:
            print(f"Honey message edit failed: {exc}")



@dp.callback_query(F.data.startswith("farm:"))
async def farm_callback_handler(callback: CallbackQuery):
    if not callback.from_user or not callback.data:
        return

    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer("Некорректное действие.", show_alert=True)
        return

    action = parts[1]
    try:
        owner_id = int(parts[2])
    except ValueError:
        await callback.answer("Некорректная ферма.", show_alert=True)
        return

    if callback.from_user.id != owner_id:
        await callback.answer("🐝 Это не твоя ферма.", show_alert=True)
        return

    if action == "collect":
        result = collect_farm(owner_id)

        if result["status"] == "empty":
            await callback.answer(
                "🍯 В сотах пока меньше 1 мёдика.",
                show_alert=True,
            )
        else:
            await callback.answer(f"+{result['amount']} 🍯 в копилку!")
            if callback.message:
                await callback.message.answer(
                    f"🍯 {mention(callback.from_user)} собрал "
                    f"<b>{result['amount']} мёдика</b> с фермы.\n"
                    f"В копилке: <b>{result['balance']} 🍯</b>"
                )

        farm = result["farm"]
        if callback.message:
            await safe_edit_text(
                callback.message,
                farm_card_text(mention(callback.from_user), farm),
                reply_markup=farm_keyboard(owner_id, farm),
            )
        return

    if action == "upgrade":
        result = upgrade_farm(owner_id)

        if result["status"] == "max":
            await callback.answer("👑 Ферма уже максимального уровня.", show_alert=True)
        elif result["status"] == "insufficient":
            await callback.answer(
                f"Не хватает {result['need']} 🍯.",
                show_alert=True,
            )
        else:
            await callback.answer(
                f"🐝 Ферма улучшена до {result['farm']['level']} уровня!"
            )
            if callback.message:
                await callback.message.answer(
                    f"⬆️ {mention(callback.from_user)} улучшил медовую ферму "
                    f"до <b>{result['farm']['level']} уровня</b> за "
                    f"<b>{result['cost']} 🍯</b>."
                )

        farm = result["farm"]
        if callback.message:
            await safe_edit_text(
                callback.message,
                farm_card_text(mention(callback.from_user), farm),
                reply_markup=farm_keyboard(owner_id, farm),
            )
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


@dp.callback_query(F.data.startswith("gift:"))
async def gift_callback_handler(callback: CallbackQuery):
    if not callback.from_user or not callback.data:
        return

    parts = callback.data.split(":")
    if len(parts) < 4:
        await callback.answer("Некорректный подарок.", show_alert=True)
        return

    action = parts[1]
    gift_key = parts[2]

    # Покупка подарка в собственную коллекцию.
    if action == "buy":
        if len(parts) != 4:
            # Старые кнопки магазина из предыдущей версии больше не используем.
            await callback.answer(
                "Этот магазин устарел. Напиши «магазин» ещё раз.",
                show_alert=True,
            )
            return

        try:
            buyer_id = int(parts[3])
        except ValueError:
            await callback.answer("Некорректный магазин.", show_alert=True)
            return

        if callback.from_user.id != buyer_id:
            await callback.answer("🐝 Этот магазин открыт не тобой.", show_alert=True)
            return

        result = purchase_gift(buyer_id, gift_key)

        if result["status"] == "insufficient":
            await callback.answer(
                f"Не хватает {result['need']} 🍯.",
                show_alert=True,
            )
            return
        if result["status"] != "ok":
            await callback.answer("Не удалось купить подарок.", show_alert=True)
            return

        gift = result["gift"]
        await callback.answer(
            f"{gift['emoji']} Куплено! Теперь у тебя {result['count']} шт."
        )

        if callback.message:
            await callback.message.answer(
                f"🛍 {mention(callback.from_user)} купил "
                f"<b>{gift['name']}</b> {gift['emoji']} за "
                f"<b>{gift['price']} 🍯</b>.\n\n"
                f"Теперь в коллекции: <b>{result['count']} шт.</b>\n"
                f"В копилке осталось: <b>{result['balance']} 🍯</b>"
            )

            # Магазин остаётся открыт для следующих покупок.
            await callback.message.edit_text(
                gift_shop_text(result["balance"]),
                reply_markup=shop_keyboard(buyer_id),
            )
        return

    # Передача уже купленного подарка другому участнику.
    if action == "send":
        if len(parts) != 5:
            await callback.answer("Некорректная передача.", show_alert=True)
            return

        try:
            recipient_id = int(parts[3])
            giver_id = int(parts[4])
        except ValueError:
            await callback.answer("Некорректная передача.", show_alert=True)
            return

        if callback.from_user.id != giver_id:
            await callback.answer(
                "🐝 Этот список подарков открыт не тобой.",
                show_alert=True,
            )
            return

        result = transfer_gift(giver_id, recipient_id, gift_key)

        if result["status"] == "not_owned":
            await callback.answer(
                "У тебя больше нет такого подарка.",
                show_alert=True,
            )
            return
        if result["status"] != "ok":
            await callback.answer("Не удалось подарить подарок.", show_alert=True)
            return

        gift = result["gift"]
        recipient = get_user(recipient_id)
        recipient_link = mention_by_id(
            recipient_id,
            recipient["name"] if recipient else None,
        )

        marriage_health = apply_bonus_health(
            giver_id,
            recipient_id,
            float(gift["health_bonus"]),
        )

        await callback.answer(f"{gift['emoji']} Подарок отправлен!")

        if callback.message:
            result_text = (
                f"🎁 {mention(callback.from_user)} подарил {recipient_link} "
                f"<b>{gift['name']}</b> {gift['emoji']}\n\n"
                f"У получателя теперь: <b>{result['recipient_count']} шт.</b>"
            )

            if marriage_health and marriage_health["gain"] > 0:
                gain = marriage_health["gain"]
                gain_text = f"{gain:.1f}".rstrip("0").rstrip(".")
                current = int(round(marriage_health["new_health"]))
                result_text += (
                    f"\n❤️ Здоровье брака: <b>+{gain_text}%</b> · "
                    f"Сейчас: <b>{current}%</b>"
                )

            await callback.message.answer(result_text)

            # Обновляем список оставшихся подарков дарителя.
            collection = get_gift_collection(giver_id)
            keyboard = gift_inventory_keyboard(giver_id, recipient_id)
            await callback.message.edit_text(
                gift_send_text(recipient_link, collection),
                reply_markup=keyboard,
            )
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


@dp.callback_query(F.data.startswith("marriage:"))
async def marriage_callback_handler(callback: CallbackQuery):
    if not callback.from_user or not callback.data:
        return

    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer("Некорректное действие.", show_alert=True)
        return

    action = parts[1]

    if action in {"accept", "reject"}:
        try:
            proposal_id = int(parts[2])
        except ValueError:
            await callback.answer("Некорректное предложение.", show_alert=True)
            return

        proposal = get_proposal(proposal_id)
        if not proposal:
            await callback.answer("Предложение не найдено.", show_alert=True)
            return

        if callback.from_user.id != proposal["target_id"]:
            await callback.answer(
                "🐝 Это предложение предназначено не тебе.",
                show_alert=True,
            )
            return

        proposer = get_user(proposal["proposer_id"])
        target = get_user(proposal["target_id"])
        proposer_link = mention_by_id(
            proposal["proposer_id"],
            proposer["name"] if proposer else None,
        )
        target_link = mention_by_id(
            proposal["target_id"],
            target["name"] if target else callback.from_user.full_name,
        )

        if action == "reject":
            result = reject_proposal(proposal_id, callback.from_user.id)
            if result["status"] == "closed":
                await callback.answer("Это предложение уже закрыто.", show_alert=True)
                return
            if result["status"] != "ok":
                await callback.answer("Не удалось обработать предложение.", show_alert=True)
                return

            await callback.answer("Предложение отклонено.")
            if callback.message:
                await callback.message.edit_text(
                    f"💔 {target_link} отказался от предложения {proposer_link}.",
                    reply_markup=None,
                )
            return

        result = accept_proposal(proposal_id, callback.from_user.id)
        if result["status"] == "closed":
            await callback.answer("Это предложение уже закрыто.", show_alert=True)
            return
        if result["status"] == "someone_married":
            await callback.answer(
                "Один из участников уже состоит в браке.",
                show_alert=True,
            )
            if callback.message:
                await callback.message.edit_text(
                    "💔 Предложение больше неактуально: один из участников уже состоит в браке.",
                    reply_markup=None,
                )
            return
        if result["status"] != "ok":
            await callback.answer("Не удалось заключить брак.", show_alert=True)
            return

        await callback.answer("💍 Брак заключён!")
        if callback.message:
            await callback.message.edit_text(
                "💖 <b>БРАК ЗАКЛЮЧЁН!</b>\n\n"
                f"{proposer_link} ❤️ {target_link}\n\n"
                "❤️ Здоровье брака: <b>100%</b>\n"
                "🕒 Вместе: <b>только что</b>",
                reply_markup=None,
            )
        return

    if action in {"divorce", "cancel_divorce"}:
        if len(parts) < 4:
            await callback.answer("Некорректное действие.", show_alert=True)
            return
        try:
            marriage_id = int(parts[2])
            requester_id = int(parts[3])
        except ValueError:
            await callback.answer("Некорректное действие.", show_alert=True)
            return

        if callback.from_user.id != requester_id:
            await callback.answer(
                "🐝 Это подтверждение предназначено не тебе.",
                show_alert=True,
            )
            return

        marriage = get_marriage_by_id(marriage_id)
        if not marriage or not marriage["active"]:
            await callback.answer("Этот брак уже завершён.", show_alert=True)
            if callback.message:
                await callback.message.edit_reply_markup(reply_markup=None)
            return

        if requester_id not in {marriage["user1_id"], marriage["user2_id"]}:
            await callback.answer("Ты не состоишь в этом браке.", show_alert=True)
            return

        user1 = mention_by_id(marriage["user1_id"], marriage["user1_name"])
        user2 = mention_by_id(marriage["user2_id"], marriage["user2_name"])

        if action == "cancel_divorce":
            await callback.answer("Развод отменён.")
            if callback.message:
                await callback.message.edit_text(
                    f"💍 Развод отменён.\n\n{user1} ❤️ {user2}",
                    reply_markup=None,
                )
            return

        result = divorce_marriage(marriage_id, requester_id)
        if result["status"] != "ok":
            await callback.answer("Не удалось расторгнуть брак.", show_alert=True)
            return

        await callback.answer("Брак расторгнут.")
        if callback.message:
            await callback.message.edit_text(
                "💔 <b>БРАК РАСТОРГНУТ</b>\n\n"
                f"{user1} и {user2} больше не состоят в браке.",
                reply_markup=None,
            )
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


@dp.message(ProfileEdit.waiting_value, F.text)
async def profile_value_handler(message: Message, state: FSMContext):
    if not message.from_user:
        return

    data = await state.get_data()
    field = data.get("field")
    owner_id = data.get("owner_id")

    if owner_id != message.from_user.id or field not in PROFILE_FIELDS:
        await state.clear()
        await message.answer("Анкета: редактирование сброшено.")
        return

    raw = (message.text or "").strip()
    normalized_raw = normalize(raw).split("@", 1)[0]

    # Команда анкеты должна работать даже если пользователь остался
    # внутри режима редактирования какого-либо поля.
    if normalized_raw in {
        "анкета",
        "моя анкета",
        "/анкета",
        "/profile",
        "/anketa",
    }:
        await state.clear()
        await send_profile_card(message)
        return

    if message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
        record_chat_message(message.chat.id, message.from_user.id)

    if raw == "-":
        value = None
    elif field == "age":
        try:
            value = int(raw)
        except ValueError:
            await message.answer(
                "🎂 Возраст нужно отправить числом от 1 до 120.\n"
                "Или отправь <code>-</code>, чтобы очистить поле."
            )
            return

        if not 1 <= value <= 120:
            await message.answer("🎂 Укажи возраст от 1 до 120.")
            return

    elif field == "display_name":
        if not raw:
            await message.answer("Имя / ник не может быть пустым.")
            return
        if len(raw) > 40:
            await message.answer("🏷 Максимальная длина имени / ника — 40 символов.")
            return
        value = raw

    elif field == "city":
        if not raw:
            await message.answer("Название города не может быть пустым.")
            return
        if len(raw) > 60:
            await message.answer("🏙 Максимальная длина города — 60 символов.")
            return
        value = raw

    elif field == "bio":
        if not raw:
            await message.answer("Текст «О себе» не может быть пустым.")
            return
        if len(raw) > 400:
            await message.answer("📝 Максимальная длина поля «О себе» — 400 символов.")
            return
        value = raw

    else:
        await state.clear()
        return

    set_profile_field(owner_id, field, value)
    await state.clear()

    profile = get_profile(owner_id)
    await message.answer(
        "✅ <b>Поле сохранено.</b>\n\n"
        + profile_card_text(mention(message.from_user), profile, user_id=owner_id),
        reply_markup=profile_edit_keyboard(owner_id),
    )


@dp.message(F.text)
async def text_handler(message: Message):
    if not message.from_user:
        return

    raw = message.text or ""
    text = normalize(raw)

    # Второй формат RP-команд:
    # 1-я строка — сама RP-команда.
    # 2-я и последующие строки — дополнительная реплика/описание.
    raw_lines = [line.strip() for line in raw.splitlines() if line.strip()]
    rp_command_text = normalize(raw_lines[0]) if raw_lines else ""
    rp_extra_text = "\n".join(raw_lines[1:]).strip() if len(raw_lines) > 1 else ""

    # Анкета обрабатывается ДО общего отсечения slash-команд.
    profile_alias = text.split("@", 1)[0]
    if profile_alias in {
        "анкета",
        "моя анкета",
        "/анкета",
        "/profile",
        "/anketa",
    }:
        await send_profile_card(message)
        return

    if text in {"правила", "rules", "/правила"}:
        rules = get_setting("rules.text", "Правила пока не опубликованы.") or "Правила пока не опубликованы."
        await message.answer(
            "📜 <b>ПРАВИЛА ЧАТА</b>\n\n" + html.escape(str(rules))
        )
        return

    if text.startswith("/"):
        return

    upsert_user(message.from_user.id, message.from_user.full_name)
    await remember_group_chat(message)

    if message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
        record_chat_message(message.chat.id, message.from_user.id)

    # Копилка мёдика
    if text in {"копилка", "мой медик", "мой мёдик", "медик", "мёдик"}:
        wallet = get_wallet(message.from_user.id)
        await message.answer(
            f"🍯 <b>Копилка {mention(message.from_user)}</b>\n\n"
            f"Баланс: <b>{wallet['balance']} 🍯</b>\n"
            f"Всего собрано: <b>{wallet['total_earned']} 🍯</b>\n"
            f"Раздач поймано: <b>{wallet['giveaways_claimed']}</b>\n"
            f"Самый большой улов: <b>{wallet['biggest_claim']} 🍯</b>"
        )
        return

    # VIP
    if text in {"vip", "вип", "мой vip", "мой вип"}:
        await message.answer(
            vip_card_text(mention(message.from_user), message.from_user.id),
            reply_markup=vip_keyboard(message.from_user.id),
        )
        return

    # Медовая ферма
    if text in {"ферма", "моя ферма", "медовая ферма"}:
        farm = get_farm(message.from_user.id)
        await message.answer(
            farm_card_text(mention(message.from_user), farm),
            reply_markup=farm_keyboard(message.from_user.id, farm),
        )
        return

    # Магазин подарков — открывается обычной командой без reply.
    if text in {"магазин", "магазин подарков"}:
        wallet = get_wallet(message.from_user.id)

        await message.answer(
            gift_shop_text(wallet["balance"]),
            reply_markup=shop_keyboard(message.from_user.id),
        )
        return

    # Передача подарка — ответом на сообщение получателя.
    if text in {"подарить", "подарить подарок"}:
        if not message.reply_to_message or not message.reply_to_message.from_user:
            await message.reply(
                "🎁 Отправь <code>подарить</code> ответом на сообщение человека, "
                "которому хочешь передать подарок."
            )
            return

        target = message.reply_to_message.from_user
        if target.id == message.from_user.id:
            await message.reply("🎁 Нельзя подарить подарок самому себе.")
            return
        if target.is_bot:
            await message.reply("🐝 Ботам подарки пока дарить нельзя.")
            return

        upsert_user(target.id, target.full_name)
        collection = get_gift_collection(message.from_user.id)

        await message.answer(
            gift_send_text(mention(target), collection),
            reply_markup=gift_inventory_keyboard(
                message.from_user.id,
                target.id,
            ),
        )
        return

    # Коллекция подарков. Ответом на сообщение можно посмотреть чужую.
    if text in {"подарки", "мои подарки", "коллекция подарков"}:
        target = (
            message.reply_to_message.from_user
            if message.reply_to_message and message.reply_to_message.from_user
            else message.from_user
        )

        collection = get_gift_collection(target.id)
        await message.answer(
            gift_collection_text(mention(target), collection)
        )
        return

    # Предложение вступить в брак — ответом на сообщение участника.
    if text in {"заключить брак", "предложить брак", "вступить в брак"}:
        if not message.reply_to_message or not message.reply_to_message.from_user:
            await message.reply(
                "💍 Отправь <code>заключить брак</code> ответом на сообщение нужного человека."
            )
            return

        actor = message.from_user
        target = message.reply_to_message.from_user

        if actor.id == target.id:
            await message.reply("🐝 Нельзя заключить брак с самим собой :3")
            return
        if target.is_bot:
            await message.reply("🐝 С ботами заключать брак нельзя.")
            return

        upsert_user(target.id, target.full_name)
        proposal = create_proposal(message.chat.id, actor.id, target.id)

        if proposal["status"] == "proposer_married":
            await message.reply("💍 Ты уже состоишь в браке.")
            return
        if proposal["status"] == "target_married":
            await message.reply("💍 Этот участник уже состоит в браке.")
            return
        if proposal["status"] == "already_pending":
            await message.reply("💍 Между вами уже есть активное предложение брака.")
            return
        if proposal["status"] != "ok":
            await message.reply("💍 Не удалось создать предложение брака.")
            return

        await message.answer(
            "💍 <b>Предложение руки и сердца!</b>\n\n"
            f"{mention(actor)} предлагает {mention(target)} вступить в брак.\n\n"
            "❤️ Здоровье будущего брака: <b>100%</b>",
            reply_markup=proposal_keyboard(proposal["proposal_id"]),
        )
        return

    # Карточка текущего брака.
    if text in {"брак", "мой брак", "наш брак"}:
        marriage = get_active_marriage(message.from_user.id)
        if not marriage:
            await message.answer("💍 Ты пока не состоишь в браке.")
            return

        user1 = mention_by_id(marriage["user1_id"], marriage["user1_name"])
        user2 = mention_by_id(marriage["user2_id"], marriage["user2_name"])
        health = int(round(float(marriage["health"])))
        age = format_marriage_age(marriage["started_at"])

        await message.answer(
            "💍 <b>Брак</b>\n\n"
            f"{user1} ❤️ {user2}\n\n"
            f"❤️ Здоровье брака: <b>{health}%</b>\n"
            f"💕 Состояние: <b>{marriage_state(float(marriage['health']))}</b>\n"
            f"🕒 Вместе: <b>{age}</b>"
        )
        return

    # Ручной развод с подтверждением.
    if text in {"развестись", "развод"}:
        marriage = get_active_marriage(message.from_user.id)
        if not marriage:
            await message.answer("💍 Ты не состоишь в браке.")
            return

        partner_id = (
            marriage["user2_id"]
            if marriage["user1_id"] == message.from_user.id
            else marriage["user1_id"]
        )
        partner_name = (
            marriage["user2_name"]
            if marriage["user1_id"] == message.from_user.id
            else marriage["user1_name"]
        )

        await message.answer(
            "💔 <b>Расторгнуть брак?</b>\n\n"
            f"Ты действительно хочешь развестись с {mention_by_id(partner_id, partner_name)}?\n\n"
            "Это действие потребует подтверждения.",
            reply_markup=divorce_keyboard(marriage["id"], message.from_user.id),
        )
        return

    # Список команд
    if text in {"рп", "рп команды", "rp", "rp команды", "рп помощь"}:
        await message.answer(
            "🐝 <b>RP-команды MurrlyBot</b>\n\n"
            + action_list_text()
            + "\n\n"
            "💡 Любое действие отправляется <b>ответом на сообщение</b> участника.\n"
            "💕 <code>отношения</code> — статистика конкретной пары.\n"
            "👤 <code>рп профиль</code> — личная статистика.\n"
            "🏆 <code>рп топ</code> — самые близкие пары чата."
        )
        return

    # Профиль
    if text in {"рп профиль", "rp профиль", "рп профиль мой", "профиль рп"}:
        user = get_user(message.from_user.id)
        chat_actions = get_user_action_count(message.chat.id, message.from_user.id)
        total = user["total_actions"] if user else 0
        await message.answer(
            f"👤 <b>RP-профиль {mention(message.from_user)}</b>\n\n"
            f"🎭 Действий в этом чате: <b>{chat_actions}</b>\n"
            f"🌍 Всего действий: <b>{total}</b>"
        )
        return

    # Отношения пары
    if text in {"отношения", "наши отношения", "рп отношения"}:
        if not message.reply_to_message or not message.reply_to_message.from_user:
            await message.reply("💕 Отправь <code>отношения</code> ответом на сообщение нужного человека.")
            return

        target = message.reply_to_message.from_user
        if target.id == message.from_user.id:
            await message.reply("🐝 Для отношений нужен другой участник :3")
            return

        upsert_user(target.id, target.full_name)
        pair = get_pair(message.chat.id, message.from_user.id, target.id)
        top = top_actions_between(message.chat.id, message.from_user.id, target.id)

        details = ""
        if top:
            names = {key: data["title"] for key, data in ACTIONS.items()}
            details = "\n\n<b>Чаще всего:</b>\n" + "\n".join(
                f"• {names.get(row['action'], row['action'])}: <b>{row['c']}</b>"
                for row in top
            )

        await message.answer(
            f"💕 <b>{mention(message.from_user)} × {mention(target)}</b>\n\n"
            f"✨ Близость: <b>{pair['closeness']}</b>\n"
            f"🎭 Взаимодействий: <b>{pair['total_actions']}</b>\n"
            f"📈 Уровень: <b>{relationship_level(pair['closeness'])}</b>"
            + details
        )
        return

    # Топ пар чата
    if text in {"рп топ", "rp топ", "топ отношений", "топ пар"}:
        rows = top_pairs(message.chat.id)
        if not rows:
            await message.answer("🏆 В этом чате пока нет RP-статистики.")
            return

        lines = []
        medals = ["🥇", "🥈", "🥉"]
        for i, row in enumerate(rows, 1):
            icon = medals[i - 1] if i <= 3 else f"{i}."
            a = mention_by_id(row["user1_id"], row["name1"])
            b = mention_by_id(row["user2_id"], row["name2"])
            lines.append(
                f"{icon} {a} × {b} — <b>{row['closeness']}</b> ✨"
            )

        await message.answer(
            "🏆 <b>Самые близкие пары чата</b>\n\n" + "\n".join(lines)
        )
        return

    # RP-действия
    # Для двухстрочного формата командой считается только первая строка.
    action_key = NORMALIZED_ALIASES.get(rp_command_text)
    if not action_key:
        return

    if not message.reply_to_message or not message.reply_to_message.from_user:
        await message.reply(
            "🐝 Ответь этой RP-командой на сообщение нужного участника."
        )
        return

    actor = message.from_user
    target = message.reply_to_message.from_user

    if actor.id == target.id:
        await message.reply("🐝 Мря?.. С самим собой это действие выполнить нельзя :3")
        return

    if target.is_bot:
        await message.reply("🐝 С ботами RP-взаимодействия пока не работают.")
        return

    now = time.monotonic()
    last = last_action_time.get(actor.id, 0)
    if now - last < COOLDOWN_SECONDS:
        remain = COOLDOWN_SECONDS - (now - last)
        await message.reply(f"⏳ Не так быстро! Подожди ещё {remain:.1f} сек.")
        return
    last_action_time[actor.id] = now

    upsert_user(target.id, target.full_name)

    data = ACTIONS[action_key]
    points = random.randint(*data["points"])
    phrase = random.choice(data["phrases"]).format(
        actor=mention(actor),
        target=mention(target),
    )

    record_action(
        chat_id=message.chat.id,
        actor_id=actor.id,
        target_id=target.id,
        action=action_key,
        points=points,
    )

    # Обычные RP-действия между супругами поддерживают здоровье брака.
    # 18+ команды отсутствуют в RP_HEALTH_GAINS и поэтому сюда не влияют.
    marriage_health = apply_rp_health(actor.id, target.id, action_key)

    pair = get_pair(message.chat.id, actor.id, target.id)

    result_text = phrase

    # Если после команды была вторая строка — выводим её как реплику.
    if rp_extra_text:
        safe_extra = html.escape(rp_extra_text)
        result_text += f'\n💬 С репликой: «{safe_extra}»'

    result_text += (
        f"\n\n<blockquote>✨ +{points} близости · "
        f"Всего: {pair['closeness']}</blockquote>"
    )

    if marriage_health and marriage_health["gain"] > 0:
        gain = marriage_health["gain"]
        gain_text = f"{gain:.1f}".rstrip("0").rstrip(".")
        current_health = int(round(marriage_health["new_health"]))
        result_text += (
            f"\n❤️ Здоровье брака: <b>+{gain_text}%</b> · "
            f"Сейчас: <b>{current_health}%</b>"
        )

    if rp_extra_text:
        # В двухстрочном формате отвечаем на сообщение с командой.
        # Поэтому Telegram сверху показывает цитату команды и второй строки,
        # как в Iris.
        await message.reply(result_text)
    else:
        # Старый однострочный формат оставляем как был.
        await message.answer(result_text)


def initialize_services():
    """Инициализация таблиц и фоновых задач без запуска Telegram polling."""
    init_db()
    init_config_db()
    init_honey_db()
    winter.init_winter_db()
    init_greetings_db()
    init_marriage_db()
    init_vip_db()
    init_farm_db()
    init_gifts_db()
    init_profiles_db()

    # Планировщики не зависят от способа получения Telegram updates.
    tasks = [
        asyncio.create_task(honey_scheduler(bot)),
        asyncio.create_task(refresh_active_giveaway_messages(bot)),
        asyncio.create_task(honey_expiration_scheduler(bot)),
        asyncio.create_task(marriage_decay_scheduler()),
        asyncio.create_task(backup_scheduler(bot)),
    ]
    return tasks


async def main():
    tasks = initialize_services()
    try:
        # При запуске main.py вручную по-прежнему доступен polling.
        # Production start.py использует webhook вместо этого метода.
        await dp.start_polling(bot)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
