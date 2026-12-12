import asyncio
import os
from urllib.parse import urlparse

import uvicorn
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

import main as bot_main
from daily_tasks import init_daily_tasks_db
from exchange import init_exchange_db, market_scheduler
from miniapp_server import app, set_bot_instance, WEBHOOK_PATH, WEBHOOK_SECRET


GROUP_APP_ALIASES = {
    "приложение",
    "мини приложение",
    "миниапп",
    "mini app",
    "app",
    "/app",
    "/приложение",
}


def _normalize_app_command(text: str) -> str:
    value = " ".join(
        (text or "")
        .strip()
        .lower()
        .replace("ё", "е")
        .split()
    )
    return value.split("@", 1)[0]


async def miniapp_group_middleware(handler, event, data):
    if (
        isinstance(event, Message)
        and event.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}
        and event.text
        and _normalize_app_command(event.text) in GROUP_APP_ALIASES
    ):
        if event.from_user:
            try:
                bot_main.upsert_user(event.from_user.id, event.from_user.full_name)
                await bot_main.remember_group_chat(event)
                bot_main.record_chat_message(event.chat.id, event.from_user.id)
            except Exception as exc:
                print(f"Mini App group activity tracking failed: {exc}")

        me = await event.bot.get_me()
        if not me.username:
            await event.answer(
                "⚠️ У бота не настроен username, поэтому Mini App пока нельзя открыть по ссылке."
            )
            return

        app_url = f"https://t.me/{me.username}?startapp=group"
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="🍯 Открыть MurrlyBot", url=app_url)
            ]]
        )

        await event.answer(
            "🐝 <b>MurrlyBot Mini App</b>\n\n"
            "🍯 Развивай медовую ферму\n"
            "🎁 Покупай и продавай подарки\n"
            "📈 Торгуй игровым HNY\n"
            "👑 Проверяй VIP\n"
            "👤 Смотри профиль и правила\n\n"
            "Нажми кнопку ниже, чтобы открыть приложение.",
            reply_markup=keyboard,
        )
        return

    return await handler(event, data)


bot_main.dp.message.outer_middleware(miniapp_group_middleware)


@bot_main.bot.session.middleware()
async def telegram_network_retry_middleware(make_request, current_bot, method):
    # Ограничиваем число попыток, чтобы один недоступный запрос не зависал вечно.
    # setWebhook повторяется отдельно через register_webhook_forever().
    for attempt in range(1, 4):
        try:
            return await make_request(current_bot, method)
        except TelegramNetworkError as exc:
            if attempt == 3:
                raise
            delay = 3 * attempt
            print(
                "Telegram network error: "
                f"method={method.__class__.__name__}, "
                f"attempt={attempt}, retry_in={delay}s, error={exc}"
            )
            await asyncio.sleep(delay)


def get_webhook_url() -> str:
    """Публичный HTTPS адрес Bothost. Указывается при необходимости через env."""
    configured = (
        os.getenv("WEBHOOK_PUBLIC_URL")
        or os.getenv("PUBLIC_URL")
        or os.getenv("APP_URL")
        or "https://bot-1793029284-8604-nerstaphillka.bothost.tech"
    ).strip().rstrip("/")
    parsed = urlparse(configured)
    if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError("WEBHOOK_PUBLIC_URL должен быть полным HTTPS адресом без параметров")
    if parsed.path not in ("", "/"):
        raise ValueError("WEBHOOK_PUBLIC_URL должен содержать только домен без пути")
    return configured + WEBHOOK_PATH


async def register_webhook_forever():
    """Восстанавливает регистрацию после временных ошибок Bot API."""
    try:
        url = get_webhook_url()
    except ValueError as exc:
        print(f"Webhook configuration error: {exc}")
        raise

    while True:
        try:
            result = await bot_main.bot.set_webhook(
                url=url,
                secret_token=WEBHOOK_SECRET,
                allowed_updates=bot_main.dp.resolve_used_update_types(),
                drop_pending_updates=False,
                max_connections=1,
            )
            if result:
                print(f"Telegram webhook registered: {url}")
                return
            print("Telegram rejected webhook registration; retrying in 30s.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Telegram webhook registration failed: {exc}; retrying in 30s.")
        await asyncio.sleep(30)


async def run():
    set_bot_instance(bot_main.bot)

    # Важно: инициализируем старые таблицы до новых, без обнуления данных.
    background_tasks = bot_main.initialize_services()
    init_daily_tasks_db()
    init_exchange_db()
    exchange_task = asyncio.create_task(market_scheduler())

    port = int(os.getenv("PORT", "8000"))
    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=port,
        log_level="info",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    web_task = asyncio.create_task(server.serve())

    # Дожидаемся доступности веб-сервера до регистрации URL.
    while not server.started and not web_task.done():
        await asyncio.sleep(0.1)

    if web_task.done():
        await web_task
        raise RuntimeError("FastAPI не смог запуститься.")

    webhook_task = asyncio.create_task(register_webhook_forever())
    print(f"MurrlyBot webhook + Mini App starting on 0.0.0.0:{port}")

    all_tasks = [*background_tasks, exchange_task, webhook_task, web_task]
    try:
        # Не прекращаем сервис при завершении однократной регистрации webhook.
        # background_tasks[1] восстанавливает сообщения один раз и штатно
        # завершается; это не является причиной останавливать FastAPI.
        long_running_tasks = [task for i, task in enumerate(background_tasks) if i != 1]
        done, _ = await asyncio.wait(
            [web_task, exchange_task, *long_running_tasks],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            if not task.cancelled() and task.exception():
                raise task.exception()
    finally:
        server.should_exit = True
        for task in all_tasks:
            if task is not web_task:
                task.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        await bot_main.bot.session.close()


if __name__ == "__main__":
    asyncio.run(run())
