"""Local smoke tests for additive chat migration and webhook URL.

Run: python -m unittest discover -s tests -v
Tests use a temporary SQLite database and a dummy BOT_TOKEN.
"""
import os
import tempfile
import unittest
from unittest.mock import patch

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
from start import get_webhook_url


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


if __name__ == "__main__":
    unittest.main()
