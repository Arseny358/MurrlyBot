"""Coordinate lifecycle notices across overlapping Bothost container processes.

Telegram sends should never be attempted by a superseded instance: during
redeploy, the replacement process can become healthy before the old one exits.
Only the latest successfully registered webhook instance may announce status.

Uses one additive SQLite table on the existing persistent DATA_DIR volume.
"""
import hmac

from database import connect


def init_lifecycle_db():
    """Idempotent additive migration; does not touch any gameplay data."""
    with connect() as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_lifecycle_state (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                instance_token TEXT NOT NULL,
                registered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def claim_active_instance(instance_token: str):
    """Mark this instance as the latest one with a registered webhook."""
    if not instance_token:
        raise ValueError("Missing lifecycle instance token")
    with connect() as con:
        con.execute(
            """
            INSERT INTO bot_lifecycle_state (id, instance_token, registered_at)
            VALUES (1, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                instance_token=excluded.instance_token,
                registered_at=excluded.registered_at
            """,
            (instance_token,),
        )


def is_active_instance(instance_token: str) -> bool:
    """Safe read-only guard for notifications from old processes."""
    if not instance_token:
        return False
    with connect() as con:
        row = con.execute(
            "SELECT instance_token FROM bot_lifecycle_state WHERE id=1"
        ).fetchone()
    return row is not None and hmac.compare_digest(
        row["instance_token"], instance_token
    )
