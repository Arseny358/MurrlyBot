import asyncio
import os
import secrets
import signal
from urllib.parse import urlparse

import uvicorn
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

import main as bot_main
import winter
from daily_tasks import init_daily_tasks_db
from exchange import init_exchange_db, market_scheduler
from honey import get_registered_chats, handle_unavailable_chat
from bot_lifecycle import init_lifecycle_db, claim_active_instance, is_active_instance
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


async def register_webhook_forever(webhook_ready=None):
    """Retry Telegram webhook setup separately from lifecycle notices.

    Telegram can keep an already registered webhook while this call fails.
    A failure here must not silently disable the status announcements.
    """
    try:
        url = get_webhook_url()
    except ValueError as exc:
        print(
            f"Webhook configuration error: {exc}. "
            "Existing webhook may still serve commands; check WEBHOOK_PUBLIC_URL.",
            flush=True,
        )
        return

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
                print(f"Telegram webhook registered: {url}", flush=True)
                if webhook_ready is not None:
                    webhook_ready.set()
                return
            print("Telegram rejected webhook registration; retrying in 30s.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Telegram webhook registration failed: {exc}; retrying in 30s.")
        await asyncio.sleep(30)


def register_lifecycle_instance(instance_token):
    """Fence older instances, but never disable announcements on SQLite errors."""
    try:
        claim_active_instance(instance_token)
        print("Lifecycle: active instance registered", flush=True)
        return instance_token
    except Exception as exc:
        print(
            f"Lifecycle state unavailable ({exc}); "
            "continuing with best-effort notices without instance fencing.",
            flush=True,
        )
        return None


def can_send_lifecycle_notice(instance_token):
    """Fail open on transient SQLite errors instead of suppressing all notices."""
    if instance_token is None:
        return True
    try:
        return is_active_instance(instance_token)
    except Exception as exc:
        print(
            f"Lifecycle status check failed ({exc}); attempting notice anyway.",
            flush=True,
        )
        return True


async def announce_startup_after_server_ready(
    bot, *, webhook_ready, shutdown_requested, instance_token,
    chat_ids=None, wait_seconds=5.0,
):
    """Announce once per process; prefer confirmed webhook without requiring it.

    A running bot may still receive commands through Telegram's previously
    registered webhook even when the new setWebhook call is rejected or the
    WEBHOOK_PUBLIC_URL setting is invalid.
    """
    if not webhook_ready.is_set() and wait_seconds > 0:
        try:
            await asyncio.wait_for(webhook_ready.wait(), timeout=wait_seconds)
        except asyncio.TimeoutError:
            print(
                "Startup notice: webhook not yet confirmed; "
                "attempting announcement because HTTP server is running.",
                flush=True,
            )

    if shutdown_requested.is_set():
        print("Startup notice skipped: shutdown already requested", flush=True)
        return {"sent": 0, "total": 0}

    return await notify_groups_on_startup(
        bot,
        chat_ids=chat_ids,
        instance_token=instance_token,
        shutdown_requested=shutdown_requested,
    )


STARTUP_MESSAGE = (
    "🟢 <b>MurrlyBot снова в сети!</b>\n\n"
    "🐝 Бот запущен! Команды, раздачи мёдика и Mini App снова доступны. "
    "Добро пожаловать обратно в наш улей! 🍯"
)


async def notify_groups_on_startup(bot, chat_ids=None, *, instance_token=None, shutdown_requested=None):
    """Best-effort start notice after successful Telegram webhook registration.

    Uses the same active-chat list as the existing shutdown notice. Keep
    network failures from blocking a healthy bot startup.
    """
    if os.getenv("STARTUP_NOTICE_ENABLED", "1").strip().lower() in {
        "0", "false", "no", "off",
    }:
        print("Startup chat notice disabled by STARTUP_NOTICE_ENABLED")
        return {"sent": 0, "total": 0}

    if shutdown_requested is not None and shutdown_requested.is_set():
        print("Startup notice skipped: shutdown already requested")
        return {"sent": 0, "total": 0}
    if not can_send_lifecycle_notice(instance_token):
        print("Startup notice skipped: newer process already active")
        return {"sent": 0, "total": 0}

    ids = list(chat_ids if chat_ids is not None else get_registered_chats())
    if not ids:
        print("Startup chat notice: no active groups")
        return {"sent": 0, "total": 0}

    semaphore = asyncio.Semaphore(3)
    sent = 0

    async def notify_one(chat_id):
        nonlocal sent
        async with semaphore:
            try:
                if shutdown_requested is not None and shutdown_requested.is_set():
                    return
                if not can_send_lifecycle_notice(instance_token):
                    return
                await asyncio.wait_for(
                    bot.send_message(
                        chat_id,
                        STARTUP_MESSAGE,
                        disable_notification=True,
                    ),
                    timeout=8.0,
                )
                sent += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not handle_unavailable_chat(chat_id, exc):
                    print(f"Startup notice failed for chat {chat_id}: {exc}")

    print(f"Startup notice: {len(ids)} active group(s) targeted", flush=True)
    tasks = [asyncio.create_task(notify_one(chat_id)) for chat_id in ids]
    try:
        # Runs in its own task, so this does not delay serving commands.
        _done, pending = await asyncio.wait(tasks, timeout=20.0)
        if pending:
            print(f"Startup notice: {len(pending)} group(s) timed out")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    print(f"Startup notice: sent to {sent}/{len(ids)} active group(s)")
    return {"sent": sent, "total": len(ids)}


SHUTDOWN_MESSAGE = (
    "🛑 <b>MurrlyBot остановлен.</b>\n\n"
    "Команды, раздачи мёдика и Mini App временно недоступны. "
    "Когда сервер включат снова, бот продолжит работу. 🐝"
)


async def notify_groups_on_shutdown(bot, chat_ids=None, *, instance_token=None):
    """Best-effort notification before closing Telegram's HTTP session.

    Docker may send SIGKILL before the send finishes, so keep a short timeout
    and avoid delaying container shutdown indefinitely.
    """
    if os.getenv("SHUTDOWN_NOTICE_ENABLED", "1").strip().lower() in {
        "0", "false", "no", "off",
    }:
        print("Shutdown chat notice disabled by SHUTDOWN_NOTICE_ENABLED")
        return {"sent": 0, "total": 0}

    if not can_send_lifecycle_notice(instance_token):
        print("Shutdown notice skipped: newer process already active")
        return {"sent": 0, "total": 0}

    ids = list(chat_ids if chat_ids is not None else get_registered_chats())
    if not ids:
        print("Shutdown chat notice: no active groups")
        return {"sent": 0, "total": 0}

    semaphore = asyncio.Semaphore(3)
    sent = 0

    async def notify_one(chat_id):
        nonlocal sent
        async with semaphore:
            try:
                # Recheck the active token for each chat; a replacement
                # process may start while an old instance is notifying.
                if not can_send_lifecycle_notice(instance_token):
                    return
                # The bot session middleware retries network errors. Bound each
                # request so a broken connection cannot stall shutdown.
                await asyncio.wait_for(
                    bot.send_message(
                        chat_id,
                        SHUTDOWN_MESSAGE,
                        disable_notification=True,
                    ),
                    timeout=2.5,
                )
                sent += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not handle_unavailable_chat(chat_id, exc):
                    print(f"Shutdown notice failed for chat {chat_id}: {exc}")

    tasks = [asyncio.create_task(notify_one(chat_id)) for chat_id in ids]
    try:
        # Keep within the typical Docker stop grace period.
        done, pending = await asyncio.wait(tasks, timeout=6.0)
        if pending:
            print(f"Shutdown notice: {len(pending)} group(s) timed out")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    print(f"Shutdown notice: sent to {sent}/{len(ids)} active group(s)")
    return {"sent": sent, "total": len(ids)}


async def run():
    set_bot_instance(bot_main.bot)

    # Bothost / Docker normally stops the container with SIGTERM.
    # Uvicorn signal handlers are disabled below because asyncio owns shutdown.
    shutdown_requested = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals = []
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, shutdown_requested.set)
            installed_signals.append(signum)
        except (NotImplementedError, RuntimeError, ValueError):
            print(f"Lifecycle: could not install handler for {signum}", flush=True)

    # Важно: инициализируем старые таблицы до новых, без обнуления данных.
    background_tasks = bot_main.initialize_services()
    init_lifecycle_db()
    instance_token = secrets.token_hex(16)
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

    # Fence any older process as soon as the new HTTP server is healthy.
    # This is intentionally independent of setWebhook, which may fail even
    # while an already registered Telegram webhook continues to function.
    instance_token = register_lifecycle_instance(instance_token)
    webhook_ready = asyncio.Event()
    webhook_task = asyncio.create_task(register_webhook_forever(webhook_ready))
    startup_task = asyncio.create_task(
        announce_startup_after_server_ready(
            bot_main.bot,
            webhook_ready=webhook_ready,
            shutdown_requested=shutdown_requested,
            instance_token=instance_token,
        )
    )
    print("Mini App: player editor v27-3", flush=True)
    print(f"MurrlyBot webhook + Mini App starting on 0.0.0.0:{port}", flush=True)

    shutdown_task = asyncio.create_task(shutdown_requested.wait())
    # A completed holiday broadcast must never stop the webhook server.
    winter_task = asyncio.create_task(winter.scheduler(bot_main.bot))
    all_tasks = [winter_task, *background_tasks, exchange_task, webhook_task, startup_task, web_task, shutdown_task]
    try:
        # Не прекращаем сервис при завершении однократной регистрации webhook.
        # background_tasks[1] восстанавливает сообщения один раз и штатно
        # завершается; это не является причиной останавливать FastAPI.
        long_running_tasks = [task for i, task in enumerate(background_tasks) if i != 1]
        done, _ = await asyncio.wait(
            [web_task, exchange_task, *long_running_tasks, shutdown_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            if not task.cancelled() and task.exception():
                raise task.exception()
    finally:
        server.should_exit = True

        # Stop schedulers first to prevent competing Telegram requests.
        for task in all_tasks:
            if task is not web_task:
                task.cancel()
        await asyncio.gather(
            *(task for task in all_tasks if task is not web_task),
            return_exceptions=True,
        )

        # Only a graceful explicit SIGTERM triggers the notification.
        # Failures, startup errors, and routine task exits do not send it.
        if shutdown_requested.is_set():
            print("Lifecycle: graceful shutdown signal received", flush=True)
            try:
                # Give a replacement process a brief chance to register.
                # This helps prevent a late red shutdown message after
                # a green startup announcement during Bothost redeploys.
                await asyncio.sleep(1.5)
                await notify_groups_on_shutdown(
                    bot_main.bot, instance_token=instance_token
                )
            except Exception as exc:
                print(f"Shutdown notice unexpectedly failed: {exc}")

        # Telegram HTTP session must stay open until messages are sent.
        await asyncio.gather(web_task, return_exceptions=True)
        await bot_main.bot.session.close()
        for signum in installed_signals:
            loop.remove_signal_handler(signum)


if __name__ == "__main__":
    asyncio.run(run())
