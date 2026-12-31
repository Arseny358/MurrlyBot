import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import database
import honey
import winter


class WinterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(database, "DB_PATH", Path(tmp.name) / "test.sqlite3"))
        self.clock = self.enterContext(patch.object(winter, "bot_now", return_value=winter.START))
        database.init_db()
        honey.init_honey_db()
        winter.init_winter_db()

    def test_calendar_and_permanent_rewards(self):
        self.clock.return_value = winter.START - timedelta(microseconds=1)
        self.assertIsNone(winter.open_present(1))
        with database.connect() as db:
            db.execute("INSERT INTO honey_wallets(user_id,balance) VALUES(1,100)")
        for day in range(0, 31, 2):
            self.clock.return_value = winter.START + timedelta(days=day)
            winter.open_present(1)
            self.assertIn("уже открыт", winter.open_present(1))
            self.assertEqual(len(winter.badges(1)), sum(day // 2 + 1 >= n for n in (1, 7, 15)))
        self.clock.return_value = winter.END - timedelta(microseconds=1)
        self.assertIn("Первая снежинка", winter.open_present(2))
        self.clock.return_value = winter.END
        self.assertFalse(winter.active())
        self.assertIsNone(winter.open_present(1))
        winter.init_winter_db()
        self.assertEqual(len(winter.badges(1)), 3)
        self.assertEqual(honey.get_wallet(1)["balance"], 148)
        self.assertEqual(honey.get_wallet(2)["balance"], 3)

    async def test_greeting_and_group_link(self):
        honey.register_chat(-1, "group")
        bot = AsyncMock()
        bot.me.return_value.username = "ExampleBot"
        await winter.announce(bot)
        payload = bot.send_animation.await_args.kwargs
        self.assertEqual(payload["caption"], winter.GREETING)
        self.assertLess(len(winter.GREETING), 1024)
        self.assertEqual(Path(payload["animation"].path).read_bytes()[4:8], b"ftyp")
        button = payload["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.url, "https://t.me/ExampleBot?startapp=winter27")
        bot.send_message.assert_not_awaited()

    async def test_animation_forbidden_keeps_button(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendAnimation
        honey.register_chat(-1, "group")
        bot = AsyncMock()
        bot.me.return_value.username = "ExampleBot"
        bot.send_animation.side_effect = TelegramBadRequest(
            method=SendAnimation(chat_id=-1, animation="id"), message="CHAT_SEND_GIFS_FORBIDDEN")
        await winter.announce(bot)
        await winter.announce(bot)
        bot.send_message.assert_awaited_once_with(
            -1, winter.GREETING, reply_markup=bot.send_animation.await_args.kwargs["reply_markup"])
        bot.send_animation.assert_awaited_once()

    async def test_parallel_claims(self):
        await asyncio.gather(*(asyncio.to_thread(winter.open_present, 7) for _ in range(5)))
        self.assertEqual(honey.get_wallet(7)["balance"], 3)

    async def test_restart_and_overlapping_instances(self):
        for cid in (-1, -2, -3):
            honey.register_chat(cid, "supergroup")
        honey.deactivate_chat(-3)
        bot = AsyncMock()
        await asyncio.gather(winter.scheduler(bot), winter.scheduler(bot))
        await winter.scheduler(bot)
        self.assertCountEqual([c.args[0] for c in bot.send_animation.await_args_list], [-1, -2])

    async def test_recover_after_failure_and_stop_january_second(self):
        honey.register_chat(-1, "group")
        bot = AsyncMock()
        bot.send_animation.side_effect = [TimeoutError(), None]
        self.assertEqual(await winter.announce(bot), 1)
        bot.send_message.assert_not_awaited()
        self.clock.return_value += timedelta(minutes=3)
        await winter.scheduler(bot)
        self.assertEqual(bot.send_animation.await_count, 2)
        honey.register_chat(-2, "group")
        self.clock.return_value = winter.ANNOUNCE_UNTIL
        await winter.scheduler(bot)
        self.assertEqual(bot.send_animation.await_count, 2)

    def test_miniapp_and_chat_share_gifts_and_badges(self):
        from miniapp_server import api_winter, api_winter_claim
        user = {"id": 13}
        self.assertFalse(api_winter(user)["winter"]["claimed"])
        first = api_winter_claim(user)
        self.assertTrue(first["added"])
        self.assertEqual(first["wallet"]["balance"], 3)
        self.assertIn("уже открыт", winter.open_present(13))
        self.clock.return_value += timedelta(days=1)
        self.assertFalse(api_winter(user)["winter"]["claimed"])
        winter.open_present(13)
        second = api_winter_claim(user)
        self.assertFalse(second["added"])
        self.assertEqual(second["winter"]["lights"], 2)
        self.assertEqual(second["wallet"]["balance"], 6)
        self.assertEqual(api_winter({"id": 14})["winter"]["lights"], 0)
        self.clock.return_value = winter.END
        closed = api_winter_claim(user)
        self.assertFalse(closed["added"])
        self.assertFalse(closed["winter"]["active"])
        self.assertEqual(closed["winter"]["badges"][0]["name"], winter.BADGES[1])

    def test_perfect_january_title_is_permanent_and_shared(self):
        from miniapp_server import api_winter_claim
        for day in range(30):
            self.clock.return_value = winter.START + timedelta(days=day)
            winter.open_present(42)
            api_winter_claim({"id": 43})
        self.assertEqual(winter.status(42)["next"]["goal"], 31)
        self.assertEqual(len(winter.badges(42)), 3)
        self.clock.return_value = winter.END - timedelta(seconds=1)
        self.assertIn("Твой титул навсегда", winter.open_present(42))
        self.assertTrue(api_winter_claim({"id": 43})["added"])
        self.assertFalse(api_winter_claim({"id": 42})["added"])
        self.clock.return_value = winter.END
        for uid in (42, 43):
            self.assertIn(winter.PERFECT_TITLE, winter.badges(uid)[-1])
            self.assertEqual(winter.status(uid)["badges"][-1]["goal"], 31)
            self.assertIsNone(winter.status(uid)["next"])
            self.assertEqual(honey.get_wallet(uid)["balance"], 93)

    def test_one_missed_day_cannot_be_made_up(self):
        for day in range(31):
            if day != 12:
                self.clock.return_value = winter.START + timedelta(days=day)
                winter.open_present(99)
        winter.open_present(99)
        self.clock.return_value = winter.END
        self.assertIsNone(winter.open_present(99))
        self.assertEqual(winter.status(99)["lights"], 30)
        self.assertEqual(len(winter.badges(99)), 3)
