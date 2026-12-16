"""Group-specific welcome/farewell settings and friendly message templates.

Settings are stored separately from user/RP statistics. No history is deleted
when a bot leaves or is added back to a group.
"""
import random

from database import connect


WELCOME_TEMPLATES = (
    "🐝 <b>Добро пожаловать в наш улей!</b>\n\n"
    "{people}\n\n"
    "🍯 Осваивайся, общайся и собирай мёдик! "
    "Напиши «ферма», «копилка» или «рп команды», чтобы начать.",
    "🌼 <b>В нашем улье пополнение!</b>\n\n"
    "{people}\n\n"
    "💛 Располагайся поудобнее! Здесь можно завести друзей, "
    "играть в RP и развивать свою медовую ферму.",
    "✨ <b>Новые пчёлки прилетели в улей!</b>\n\n"
    "{people}\n\n"
    "🐝 Рады знакомству! Загляни в «рп команды» и «ферма».",
)

FAREWELL_TEMPLATES = (
    "🍂 <b>Из нашего улья улетела пчёлка</b>\n\n"
    "{person}\n\n"
    "🐝 Спасибо за время с нами. Двери улья всегда открыты!",
    "🌙 <b>Пчёлка покинула наш улей</b>\n\n"
    "{person}\n\n"
    "🍯 Желаем сладкой дороги и хороших приключений!",
    "💛 <b>До новых встреч!</b>\n\n"
    "{person} покидает нашу медовую компанию.\n\n"
    "🌼 Будем рады увидеться снова!",
)

SETTING_COLUMNS = {
    "welcome": "welcome_enabled",
    "goodbye": "farewell_enabled",
}


def init_greetings_db():
    """Additive SQLite table; existing statistics and user data are unchanged."""
    with connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_greeting_settings (
                chat_id INTEGER PRIMARY KEY,
                welcome_enabled INTEGER NOT NULL DEFAULT 1,
                farewell_enabled INTEGER NOT NULL DEFAULT 1
            )
            """
        )


def get_greeting_settings(chat_id: int) -> dict[str, bool]:
    with connect() as con:
        row = con.execute(
            "SELECT welcome_enabled, farewell_enabled "
            "FROM chat_greeting_settings WHERE chat_id=?",
            (int(chat_id),),
        ).fetchone()
    if row is None:
        return {"welcome": True, "goodbye": True}
    return {
        "welcome": bool(row["welcome_enabled"]),
        "goodbye": bool(row["farewell_enabled"]),
    }


def set_greeting_enabled(chat_id: int, kind: str, enabled: bool):
    """Persist independent per-chat switches without affecting other chat data."""
    if kind not in SETTING_COLUMNS:
        raise ValueError(f"Unknown greeting setting: {kind}")
    column = SETTING_COLUMNS[kind]
    with connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO chat_greeting_settings(chat_id) VALUES (?)",
            (int(chat_id),),
        )
        con.execute(
            f"UPDATE chat_greeting_settings SET {column}=? WHERE chat_id=?",
            (int(bool(enabled)), int(chat_id)),
        )


def format_welcome(mentions: list[str]) -> str:
    """HTML mentions supplied by the bot; combine bulk joins into one message."""
    if not mentions:
        raise ValueError("Welcome needs at least one member")
    max_mentions = 8
    visible = mentions[:max_mentions]
    people = ", ".join(visible)
    if len(mentions) > max_mentions:
        people += f" и ещё {len(mentions) - max_mentions}"
    return (
        random.choice(WELCOME_TEMPLATES).format(people=people)
        + "\n\n📜 <b>Обязательно загляни в правила чата — напиши «Правила».</b>"
    )


def format_farewell(mention: str) -> str:
    if not mention:
        raise ValueError("Farewell needs a member")
    return random.choice(FAREWELL_TEMPLATES).format(person=mention)
