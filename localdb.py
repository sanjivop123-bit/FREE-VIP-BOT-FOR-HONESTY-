"""Small local database for WIN/LOSS results when PostgreSQL (DATABASE_URL) is not available, e.g. in Termux.
It speaks the same few calls the status monitor uses with asyncpg: execute / fetch / fetchrow / fetchval.
Data is stored in one file (local_results.sqlite3 next to the bot, or LOCAL_DB_PATH). No extra install needed."""
import os
import re
import sqlite3
import threading
from pathlib import Path

_PATH = os.environ.get("LOCAL_DB_PATH", "").strip() or str(Path(__file__).resolve().parent / "local_results.sqlite3")
_POOL = None


class LocalPool:
    def __init__(self, path):
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._con.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
        self._lock = threading.Lock()
        self._con.execute("CREATE TABLE IF NOT EXISTS master_outcomes (k TEXT PRIMARY KEY, pair TEXT, r TEXT, ts BIGINT)")

    @staticmethod
    def _sql(q):
        q = re.sub(r"\$(\d+)", r"?\1", q)
        return re.sub(r"(?i)\bUPDATE\s+(\w+)\s+(?!AS\b|SET\b)(\w+)\s+SET\b", r"UPDATE \1 AS \2 SET", q)

    def _run(self, q, args):
        with self._lock:
            return self._con.execute(self._sql(q), args).fetchall()

    async def execute(self, q, *args):
        self._run(q, args)
        return "OK"

    async def fetch(self, q, *args):
        return self._run(q, args)

    async def fetchrow(self, q, *args):
        rows = self._run(q, args)
        return rows[0] if rows else None

    async def fetchval(self, q, *args):
        rows = self._run(q, args)
        return next(iter(rows[0].values())) if rows else None


def get():
    """The local results database (created on first use). Returns None if it cannot be opened."""
    global _POOL
    if _POOL is None:
        try:
            _POOL = LocalPool(_PATH)
        except Exception:  # noqa: BLE001
            return None
    return _POOL
