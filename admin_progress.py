"""Targeted corrections for the Mini App admin panel."""
from fastapi import HTTPException

import farm
from config import bot_now
from database import connect


FIELDS = {
    "level": ("Уровень фермы", 1, farm.MAX_FARM_LEVEL),
    **{key: (meta["name"], 0, meta["max_level"])
       for key, meta in farm.IMPROVEMENTS.items()},
    "honey": ("Мёд в кошельке", 0, 2**53 - 1),
    "golden": ("Золотой мёд", 0, 2**53 - 1),
}

# Some players have a farm but no entry in users. Never create an unknown ID.
PLAYERS = """
    SELECT ids.user_id, COALESCE(u.name, '') AS name,
           COALESCE(p.display_name, '') AS nickname
    FROM (
        SELECT user_id FROM users UNION SELECT user_id FROM profiles
        UNION SELECT user_id FROM honey_farms UNION SELECT user_id FROM honey_wallets
        UNION SELECT user_id FROM golden_honey_wallets
        UNION SELECT user_id FROM farm_improvements
    ) ids
    LEFT JOIN users u USING(user_id)
    LEFT JOIN profiles p USING(user_id)
"""


def search(query):
    term = query.strip().casefold()
    if not term or len(term) > 100:
        raise HTTPException(400, "Введите имя или Telegram ID.")
    with connect() as db:
        if term.isascii() and term.isdigit():
            if len(term) > 16:
                return []
            rows = db.execute(PLAYERS + " WHERE ids.user_id=?", (int(term),))
        else:
            db.create_function("fold", 1, lambda s: (s or "").casefold())
            rows = db.execute(PLAYERS + """
                WHERE instr(fold(u.name), ?) OR instr(fold(p.display_name), ?)
                ORDER BY u.last_seen DESC LIMIT 20
            """, (term, term))
        return [dict(row) for row in rows]


def _snapshot(db, uid):
    if not 0 < uid < 2**53:
        raise HTTPException(404, "Пользователь не найден.")
    player = db.execute(PLAYERS + " WHERE ids.user_id=?", (uid,)).fetchone()
    if not player:
        raise HTTPException(404, "Пользователь не найден.")
    row = db.execute("SELECT level FROM honey_farms WHERE user_id=?", (uid,)).fetchone()
    balances = db.execute("""
        SELECT COALESCE((SELECT balance FROM honey_wallets WHERE user_id=?), 0) AS honey,
               COALESCE((SELECT balance FROM golden_honey_wallets WHERE user_id=?), 0) AS golden
    """, (uid, uid)).fetchone()
    values = {"level": row["level"] if row else 1,
              **farm._improvement_levels(db, uid), **dict(balances)}
    return {**dict(player), "has_farm": bool(row), "values": values, "fields": FIELDS}


def read(uid):
    with connect() as db:
        db.execute("BEGIN")
        return _snapshot(db, uid)


def update(uid, admin, payload):
    changes, before = payload.get("changes"), payload.get("before")
    if (not isinstance(changes, dict) or not changes or not isinstance(before, dict)
            or changes.keys() != before.keys() or not changes.keys() <= FIELDS.keys()):
        raise HTTPException(400, "Проверьте выбранные параметры.")
    for key, val in changes.items():
        name, low, high = FIELDS[key]
        if (type(before[key]) is not int or type(val) is not int
                or not low <= val <= high or val == before[key]):
            raise HTTPException(400, f"Проверьте значение поля «{name}».")

    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = _snapshot(db, uid)["values"]
        if any(current[k] != v for k, v in before.items()):
            raise HTTPException(409, "Данные изменились. Откройте карточку заново.")
        if changes.keys() & ({"level"} | farm.IMPROVEMENTS.keys()):
            # Settle elapsed production at the old rate, including active bonuses.
            farm._sync_farm(db, farm._ensure_farm(db, uid))
        if "level" in changes:
            db.execute("UPDATE honey_farms SET level=? WHERE user_id=?", (changes["level"], uid))
        for key in changes.keys() & farm.IMPROVEMENTS.keys():
            db.execute("""
                INSERT INTO farm_improvements(user_id, improvement_key, level, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, improvement_key) DO UPDATE SET
                    level=excluded.level, updated_at=excluded.updated_at
            """, (uid, key, changes[key], farm._now().isoformat(timespec="seconds")))
        for key, table in (("honey", "honey_wallets"), ("golden", "golden_honey_wallets")):
            if key in changes:
                db.execute(f"""
                    INSERT INTO {table}(user_id, balance) VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET balance=excluded.balance
                """, (uid, changes[key]))

        def summary(values):
            return ", ".join(f"{FIELDS[k][0]} {values[k]}" for k in changes)

        db.execute("""
            INSERT INTO admin_audit(user_id, action, old_value, new_value, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (admin, f"Правка игрока {uid} · админ {admin}", summary(before),
              summary(changes), bot_now().isoformat(timespec="seconds")))
        return _snapshot(db, uid)
