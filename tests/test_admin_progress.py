import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import admin_progress as progress
import config
import database
import farm
import honey
import profiles
import vip


class ProgressTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_PATH", Path(tmp) / "test.sqlite3"))
        for init in (database.init_db, config.init_config_db, honey.init_honey_db,
                     farm.init_farm_db, vip.init_vip_db, profiles.init_profiles_db):
            init()
        database.upsert_user(10, "Лена")
        database.upsert_user(11, "Лена")

    def change(self, before, changes, uid=10):
        return progress.update(uid, 88, {"before": before, "changes": changes})

    def test_search_and_isolation(self):
        self.assertEqual(len(progress.search("лЕн")), 2)
        self.assertEqual(progress.search("10")[0]["user_id"], 10)
        self.assertFalse(progress.read(10)["has_farm"])
        self.assertFalse(progress.search("%"))
        with database.connect() as db:
            db.execute("INSERT INTO honey_wallets(user_id,balance,total_earned) VALUES(10,8,90)")
            db.execute("INSERT INTO honey_farms VALUES(10,2,7.5,?)", (farm._now().isoformat(),))
        result = self.change({"level": 2, "flowers": 0, "golden": 0},
                             {"level": 12, "flowers": 5, "golden": 6})
        self.assertEqual(result["values"]["honey"], 8)
        self.assertEqual(progress.read(11)["values"]["level"], 1)
        self.assertFalse(progress.read(11)["has_farm"])
        self.assertEqual(farm.get_farm(10)["level"], 12)
        self.assertGreaterEqual(farm.get_farm(10)["stored"], 7.5)
        self.assertEqual(progress.read(10)["values"]["flowers"], 5)
        self.assertEqual(farm.get_golden_wallet(10)["balance"], 6)
        self.change({"honey": 8}, {"honey": 0})
        self.assertEqual(honey.get_wallet(10)["total_earned"], 90)
        log = config.get_recent_audit()[0]
        self.assertEqual(log["user_id"], 88)
        self.assertIn("10", log["action"])
        self.assertIn("8", log["old_value"])
        self.assertIn("0", log["new_value"])

    def test_invalid_and_unknown(self):
        for key, value in (("level", 13), ("level", 0), ("queen", 4), ("honey", -1),
                           ("flowers", True), ("combs", 1.5), ("admin", 1)):
            with self.assertRaises(HTTPException):
                self.change({key: 0}, {key: value})
        with self.assertRaises(HTTPException):
            self.change({"level": 1}, {"level": 2}, 123)
        self.assertFalse(config.get_recent_audit())

    def test_stale_write(self):
        self.change({"honey": 0}, {"honey": 3})
        self.assertFalse(progress.read(10)["has_farm"])
        with self.assertRaises(HTTPException) as err:
            self.change({"honey": 0, "level": 1}, {"honey": 8, "level": 9})
        self.assertEqual(err.exception.status_code, 409)
        self.assertEqual(progress.read(10)["values"]["honey"], 3)
        self.change({"level": 1}, {"level": 9})
        self.assertEqual(progress.read(10)["values"]["level"], 9)

    def test_audit_failure_rolls_back(self):
        with database.connect() as db:
            db.execute("""CREATE TRIGGER reject_log BEFORE INSERT ON admin_audit
                          BEGIN SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.change({"level": 1, "honey": 0}, {"level": 9, "honey": 7})
        self.assertFalse(progress.read(10)["has_farm"])
        self.assertEqual(progress.read(10)["values"]["honey"], 0)

    def test_routes_require_session(self):
        import miniapp_server as server
        server._init_miniapp_db()
        routes = [r for r in server.app.routes if r.path.startswith("/api/admin/players")]
        self.assertEqual(len(routes), 3)
        for route in routes:
            self.assertIn(server.require_admin, [d.call for d in route.dependant.dependencies])
        with patch.dict(os.environ, {"ADMIN_USER_IDS": "88"}):
            token = server._create_admin_session(88)
            for uid, session in ((10, token), (88, "")):
                with self.assertRaises(HTTPException):
                    server.require_admin({"id": uid}, session)
            self.assertEqual(server.require_admin({"id": 88}, token)["id"], 88)
