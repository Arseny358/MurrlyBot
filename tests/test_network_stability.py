"""Local smoke tests for additive chat migration and webhook URL.

Run: python -m unittest discover -s tests -v
Tests use a temporary SQLite database and a dummy BOT_TOKEN.
"""
import asyncio
import os
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace
from aiogram.enums import ChatType

_TEMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TEMP_DIR.name
os.environ["BOT_TOKEN"] = "8601209447:TESTTOKEN_NOT_REAL"

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import SendMessage

from database import init_db
from honey import (
    deactivate_chat,
    get_registered_chats,
    handle_unavailable_chat,
    init_honey_db,
    is_message_not_modified,
    register_chat,
)
from start import (
    get_webhook_url, register_webhook_forever,
    notify_groups_on_shutdown, SHUTDOWN_MESSAGE,
    notify_groups_on_startup, STARTUP_MESSAGE,
    register_lifecycle_instance, can_send_lifecycle_notice,
    announce_startup_after_server_ready,
)
from bot_lifecycle import init_lifecycle_db, claim_active_instance, is_active_instance
from greetings import (
    init_greetings_db, get_greeting_settings, set_greeting_enabled,
    format_welcome, format_farewell,
)
from main import (
    bot_membership_changed, new_chat_members_handler,
    left_chat_member_handler, cmd_greetings,
)


class NetworkStabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        init_honey_db()

    def test_removed_group_is_skipped_and_can_rejoin(self):
        chat_id = -100900000001
        register_chat(chat_id, "supergroup", "test")
        self.assertIn(chat_id, get_registered_chats())
        deactivate_chat(chat_id)
        self.assertNotIn(chat_id, get_registered_chats())
        register_chat(chat_id, "supergroup", "restored")
        self.assertIn(chat_id, get_registered_chats())

    def test_permanent_error_deactivates_group(self):
        chat_id = -100900000002
        register_chat(chat_id, "supergroup", "test")
        method = SendMessage(chat_id=chat_id, text="hello")
        error = TelegramForbiddenError(method=method, message="Forbidden: bot was kicked from the supergroup chat")
        self.assertTrue(handle_unavailable_chat(chat_id, error))
        self.assertNotIn(chat_id, get_registered_chats())

    def test_transient_error_does_not_deactivate_group(self):
        chat_id = -100900000003
        register_chat(chat_id, "supergroup", "test")
        error = TelegramBadRequest(
            method=SendMessage(chat_id=chat_id, text="hello"),
            message="Bad Request: message to edit not found",
        )
        self.assertFalse(handle_unavailable_chat(chat_id, error))
        self.assertIn(chat_id, get_registered_chats())

    def test_message_not_modified(self):
        error = TelegramBadRequest(
            method=SendMessage(chat_id=1234, text="hello"),
            message="Bad Request: message is not modified",
        )
        self.assertTrue(is_message_not_modified(error))

    def test_webhook_url(self):
        with patch.dict(os.environ, {"WEBHOOK_PUBLIC_URL": "https://example.org/"}):
            self.assertEqual(get_webhook_url(), "https://example.org/telegram-webhook")
        with patch.dict(os.environ, {"WEBHOOK_PUBLIC_URL": "http://example.org"}):
            with self.assertRaises(ValueError):
                get_webhook_url()


class StartupNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_notice_sent_to_active_chats(self):
        class FakeBot:
            def __init__(self):
                self.messages = []

            async def send_message(self, chat_id, text, **kwargs):
                self.messages.append((chat_id, text, kwargs))

        bot = FakeBot()
        with patch.dict(os.environ, {"STARTUP_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_startup(
                bot, chat_ids=[-100900000051, -100900000052]
            )
        self.assertEqual(result, {"sent": 2, "total": 2})
        self.assertEqual(
            {m[0] for m in bot.messages},
            {-100900000051, -100900000052},
        )
        self.assertTrue(all(m[1] == STARTUP_MESSAGE for m in bot.messages))
        self.assertTrue(all(m[2]["disable_notification"] for m in bot.messages))

    async def test_notice_can_be_disabled(self):
        class FakeBot:
            async def send_message(self, chat_id, text, **kwargs):
                raise AssertionError("Startup message should be disabled")

        with patch.dict(os.environ, {"STARTUP_NOTICE_ENABLED": "0"}):
            result = await notify_groups_on_startup(
                FakeBot(), chat_ids=[-100900000053]
            )
        self.assertEqual(result, {"sent": 0, "total": 0})

    async def test_unavailable_group_removed(self):
        chat_id = -100900000054
        register_chat(chat_id, "supergroup", "test")

        class FakeBot:
            async def send_message(self, chat_id, text, **kwargs):
                raise TelegramForbiddenError(
                    method=SendMessage(chat_id=chat_id, text=text),
                    message="Forbidden: bot was kicked from the supergroup chat",
                )

        with patch.dict(os.environ, {"STARTUP_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_startup(
                FakeBot(), chat_ids=[chat_id]
            )
        self.assertEqual(result, {"sent": 0, "total": 1})
        self.assertNotIn(chat_id, get_registered_chats())

    async def test_successful_webhook_marks_ready_without_sending_twice(self):
        class FakeBot:
            def __init__(self):
                self.calls = 0

            async def set_webhook(self, **kwargs):
                self.calls += 1
                return True

        bot = FakeBot()
        ready = asyncio.Event()
        with patch("start.bot_main.bot", bot), \
             patch("start.notify_groups_on_startup", new_callable=AsyncMock) as notify, \
             patch.dict(os.environ, {"WEBHOOK_PUBLIC_URL": "https://example.org"}):
            await register_webhook_forever(ready)
        self.assertEqual(bot.calls, 1)
        self.assertTrue(ready.is_set())
        notify.assert_not_awaited()

    async def test_startup_message_fallback_when_webhook_is_not_confirmed(self):
        bot = object()
        ready = asyncio.Event()
        shutdown = asyncio.Event()
        with patch("start.notify_groups_on_startup", new_callable=AsyncMock) as notify:
            await announce_startup_after_server_ready(
                bot,
                webhook_ready=ready,
                shutdown_requested=shutdown,
                instance_token="current-process",
                wait_seconds=0.01,
            )
        notify.assert_awaited_once_with(
            bot,
            chat_ids=None,
            instance_token="current-process",
            shutdown_requested=shutdown,
        )

    async def test_invalid_webhook_setting_does_not_stop_lifecycle_announcement(self):
        ready = asyncio.Event()
        with patch("start.get_webhook_url", side_effect=ValueError("broken config")):
            await register_webhook_forever(ready)
        self.assertFalse(ready.is_set())
        bot = object()
        shutdown = asyncio.Event()
        with patch("start.notify_groups_on_startup", new_callable=AsyncMock) as notify:
            await announce_startup_after_server_ready(
                bot,
                webhook_ready=ready,
                shutdown_requested=shutdown,
                instance_token=None,
                wait_seconds=0.01,
            )
        notify.assert_awaited_once()



class LifecycleCoordinationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        init_honey_db()
        init_lifecycle_db()

    def test_new_process_supersedes_old_instance(self):
        claim_active_instance("instance-old")
        self.assertTrue(is_active_instance("instance-old"))
        claim_active_instance("instance-new")
        self.assertTrue(is_active_instance("instance-new"))
        self.assertFalse(is_active_instance("instance-old"))

    async def test_superseded_process_cannot_send_shutdown_after_new_startup(self):
        class FakeBot:
            def __init__(self):
                self.messages = []

            async def send_message(self, chat_id, text, **kwargs):
                self.messages.append(text)

        bot = FakeBot()
        claim_active_instance("instance-old-late")
        claim_active_instance("instance-new-late")
        with patch.dict(os.environ, {"SHUTDOWN_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_shutdown(
                bot, chat_ids=[-100900000061],
                instance_token="instance-old-late",
            )
        self.assertEqual(result, {"sent": 0, "total": 0})
        self.assertEqual(bot.messages, [])
        with patch.dict(os.environ, {"STARTUP_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_startup(
                bot, chat_ids=[-100900000061],
                instance_token="instance-new-late",
            )
        self.assertEqual(result, {"sent": 1, "total": 1})
        self.assertEqual(bot.messages, [STARTUP_MESSAGE])

    async def test_old_startup_cannot_send_after_new_instance_takes_over(self):
        class FakeBot:
            async def send_message(self, chat_id, text, **kwargs):
                raise AssertionError("Old startup must not send")

        claim_active_instance("instance-new-start")
        with patch.dict(os.environ, {"STARTUP_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_startup(
                FakeBot(),
                chat_ids=[-100900000062],
                instance_token="instance-old-start",
            )
        self.assertEqual(result, {"sent": 0, "total": 0})

    async def test_current_instance_can_announce_shutdown(self):
        class FakeBot:
            def __init__(self):
                self.messages = []

            async def send_message(self, chat_id, text, **kwargs):
                self.messages.append(text)

        bot = FakeBot()
        claim_active_instance("instance-live-shutdown")
        with patch.dict(os.environ, {"SHUTDOWN_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_shutdown(
                bot, chat_ids=[-100900000063],
                instance_token="instance-live-shutdown",
            )
        self.assertEqual(result, {"sent": 1, "total": 1})
        self.assertEqual(bot.messages, [SHUTDOWN_MESSAGE])

    async def test_shutdown_before_announcement_prevents_startup_notice(self):
        bot = object()
        stop = asyncio.Event()
        stop.set()
        ready = asyncio.Event()
        with patch("start.notify_groups_on_startup", new_callable=AsyncMock) as notify:
            await announce_startup_after_server_ready(
                bot,
                webhook_ready=ready,
                shutdown_requested=stop,
                instance_token="instance-stopped",
                wait_seconds=0,
            )
        notify.assert_not_awaited()

    async def test_claim_is_independent_of_webhook_registration(self):
        instance_token = "instance-claimed-early"
        self.assertEqual(register_lifecycle_instance(instance_token), instance_token)
        self.assertTrue(is_active_instance(instance_token))

    def test_sqlite_errors_do_not_disable_notices(self):
        from sqlite3 import OperationalError
        with patch("start.claim_active_instance", side_effect=OperationalError("locked")):
            self.assertIsNone(register_lifecycle_instance("token"))
        with patch("start.is_active_instance", side_effect=OperationalError("locked")):
            self.assertTrue(can_send_lifecycle_notice("token"))



class ShutdownNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_notice_sent_to_active_chats(self):
        class FakeBot:
            def __init__(self):
                self.messages = []

            async def send_message(self, chat_id, text, **kwargs):
                self.messages.append((chat_id, text, kwargs))

        bot = FakeBot()
        with patch.dict(os.environ, {"SHUTDOWN_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_shutdown(bot, chat_ids=[-100900000010, -100900000011])
        self.assertEqual(result, {"sent": 2, "total": 2})
        self.assertEqual({m[0] for m in bot.messages}, {-100900000010, -100900000011})
        self.assertTrue(all(m[1] == SHUTDOWN_MESSAGE for m in bot.messages))

    async def test_shutdown_notice_can_be_disabled(self):
        class FakeBot:
            async def send_message(self, chat_id, text, **kwargs):
                raise AssertionError("No message should be sent")

        with patch.dict(os.environ, {"SHUTDOWN_NOTICE_ENABLED": "0"}):
            result = await notify_groups_on_shutdown(FakeBot(), chat_ids=[-100900000012])
        self.assertEqual(result, {"sent": 0, "total": 0})

    async def test_unavailable_group_removed_after_failed_notice(self):
        chat_id = -100900000013
        register_chat(chat_id, "supergroup", "test")

        class FakeBot:
            async def send_message(self, chat_id, text, **kwargs):
                raise TelegramForbiddenError(
                    method=SendMessage(chat_id=chat_id, text=text),
                    message="Forbidden: bot was kicked from the supergroup chat",
                )

        with patch.dict(os.environ, {"SHUTDOWN_NOTICE_ENABLED": "1"}):
            result = await notify_groups_on_shutdown(FakeBot(), chat_ids=[chat_id])
        self.assertEqual(result["sent"], 0)
        self.assertNotIn(chat_id, get_registered_chats())


class GroupRejoinTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        init_honey_db()

    async def test_first_add_to_new_group(self):
        # Fresh group with no existing chat row, as in the reported error.
        chat_id = -100900000022
        self.assertNotIn(chat_id, get_registered_chats())
        event = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type="supergroup", title="Brand new group"),
            new_chat_member=SimpleNamespace(status="administrator"),
        )
        await bot_membership_changed(event)
        self.assertIn(chat_id, get_registered_chats())

    async def test_bot_rejoins_with_string_chat_type(self):
        # Telegram/aiogram can supply a bare string; this raised AttributeError
        # on event.chat.type.value before the fix.
        chat_id = -100900000020
        register_chat(chat_id, "supergroup", "Before removal")
        deactivate_chat(chat_id)
        self.assertNotIn(chat_id, get_registered_chats())

        event = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type="supergroup", title="After rejoin"),
            new_chat_member=SimpleNamespace(status="member"),
        )
        await bot_membership_changed(event)
        self.assertIn(chat_id, get_registered_chats())

    async def test_bot_rejoins_with_enum_chat_type(self):
        chat_id = -100900000021
        register_chat(chat_id, "supergroup", "Before removal")
        deactivate_chat(chat_id)
        event = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP, title="After rejoin"),
            new_chat_member=SimpleNamespace(status="administrator"),
        )
        await bot_membership_changed(event)
        self.assertIn(chat_id, get_registered_chats())


class GroupGreetingsTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        init_honey_db()
        init_greetings_db()

    def test_settings_are_independent_per_group_and_persistent(self):
        chat_one, chat_two = -100900000031, -100900000032
        self.assertEqual(
            get_greeting_settings(chat_one), {"welcome": True, "goodbye": True}
        )
        set_greeting_enabled(chat_one, "welcome", False)
        self.assertEqual(
            get_greeting_settings(chat_one), {"welcome": False, "goodbye": True}
        )
        self.assertEqual(
            get_greeting_settings(chat_two), {"welcome": True, "goodbye": True}
        )
        set_greeting_enabled(chat_one, "goodbye", False)
        self.assertEqual(
            get_greeting_settings(chat_one), {"welcome": False, "goodbye": False}
        )

    def test_bulk_welcome_and_farewell_formatting(self):
        with patch("greetings.random.choice", side_effect=lambda seq: seq[0]):
            text = format_welcome([f"<b>User{i}</b>" for i in range(12)])
            farewell = format_farewell("<b>Test</b>")
        self.assertIn("User0", text)
        self.assertIn("и ещё 4", text)
        self.assertNotIn("User8", text)
        self.assertIn("<b>Test</b>", farewell)

    def test_every_welcome_mentions_rules_without_changing_farewells(self):
        from greetings import WELCOME_TEMPLATES, FAREWELL_TEMPLATES

        for template in WELCOME_TEMPLATES:
            with self.subTest(template=template[:30]), patch(
                "greetings.random.choice", return_value=template
            ):
                text = format_welcome(["<b>New member</b>"])
                self.assertIn("Обязательно загляни в правила чата", text)
                self.assertIn("«Правила»", text)

        with patch("greetings.random.choice", return_value=FAREWELL_TEMPLATES[0]):
            text = format_farewell("<b>Leaving member</b>")
        self.assertNotIn("Обязательно загляни в правила чата", text)

    async def test_welcome_is_sent_once_to_humans_with_escaped_names(self):
        chat_id = -100900000033
        person_one = SimpleNamespace(
            id=1000331, full_name="Пчёлка <Кот>", is_bot=False
        )
        person_two = SimpleNamespace(
            id=1000332, full_name="Bee & Me", is_bot=False
        )
        added_bot = SimpleNamespace(
            id=1000333, full_name="Test Bot", is_bot=True
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(
                id=chat_id, type="supergroup", title="Our hive"
            ),
            new_chat_members=[person_one, person_two, added_bot],
            answer=AsyncMock(),
        )
        with patch("main.remember_group_chat", new_callable=AsyncMock), \
             patch("main.upsert_user") as upsert, \
             patch("main.record_member_join") as record:
            await new_chat_members_handler(message)
        self.assertEqual(upsert.call_count, 2)
        self.assertEqual(record.call_count, 2)
        message.answer.assert_awaited_once()
        greeting_text = message.answer.call_args.args[0]
        self.assertIn("Пчёлка &lt;Кот&gt;", greeting_text)
        self.assertIn("Bee &amp; Me", greeting_text)
        self.assertNotIn("Test Bot", greeting_text)
        self.assertTrue(message.answer.call_args.kwargs["disable_notification"])

    async def test_disable_welcome_does_not_disable_join_statistics(self):
        chat_id = -100900000034
        set_greeting_enabled(chat_id, "welcome", False)
        person = SimpleNamespace(id=1000341, full_name="User", is_bot=False)
        message = SimpleNamespace(
            chat=SimpleNamespace(
                id=chat_id, type="supergroup", title="Our hive"
            ),
            new_chat_members=[person],
            answer=AsyncMock(),
        )
        with patch("main.remember_group_chat", new_callable=AsyncMock), \
             patch("main.upsert_user") as upsert, \
             patch("main.record_member_join") as record:
            await new_chat_members_handler(message)
        message.answer.assert_not_awaited()
        upsert.assert_called_once()
        record.assert_called_once()

    async def test_farewell_only_to_human_and_no_profile_deletion(self):
        chat_id = -100900000035
        person = SimpleNamespace(
            id=1000351, full_name="Уходящий & кот", is_bot=False
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type="supergroup"),
            left_chat_member=person,
            answer=AsyncMock(),
        )
        await left_chat_member_handler(message)
        message.answer.assert_awaited_once()
        self.assertIn("Уходящий &amp; кот", message.answer.call_args.args[0])

        message.answer.reset_mock()
        message.left_chat_member = SimpleNamespace(
            id=1000352, full_name="A bot", is_bot=True
        )
        await left_chat_member_handler(message)
        message.answer.assert_not_awaited()
        set_greeting_enabled(chat_id, "goodbye", False)
        message.left_chat_member = person
        await left_chat_member_handler(message)
        message.answer.assert_not_awaited()

    async def test_only_admin_can_change_group_settings(self):
        chat_id = -100900000036
        member_lookup = AsyncMock(
            return_value=SimpleNamespace(status="member")
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type="supergroup"),
            sender_chat=None,
            from_user=SimpleNamespace(id=1000361),
            bot=SimpleNamespace(get_chat_member=member_lookup),
            text="/greetings off",
            answer=AsyncMock(),
        )
        with patch("main.remember_group_chat", new_callable=AsyncMock):
            await cmd_greetings(message)
        self.assertEqual(
            get_greeting_settings(chat_id), {"welcome": True, "goodbye": True}
        )
        member_lookup.return_value = SimpleNamespace(status="administrator")
        with patch("main.remember_group_chat", new_callable=AsyncMock):
            await cmd_greetings(message)
        self.assertEqual(
            get_greeting_settings(chat_id), {"welcome": False, "goodbye": False}
        )


if __name__ == "__main__":
    unittest.main()
