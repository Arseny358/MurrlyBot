"""Local smoke tests for additive chat migration and webhook URL.

Run: python -m unittest discover -s tests -v
Tests use a temporary SQLite database and a dummy BOT_TOKEN.
"""
import os
import tempfile
import unittest
from unittest.mock import patch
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
from start import get_webhook_url, notify_groups_on_shutdown, SHUTDOWN_MESSAGE
from main import bot_membership_changed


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


if __name__ == "__main__":
    unittest.main()
