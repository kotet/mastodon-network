import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import astuple, fields
from pathlib import Path
from urllib.parse import urlsplit

from .models import Account

SCHEMA = """
BEGIN;
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    acct TEXT NOT NULL UNIQUE,
    uri TEXT,
    url TEXT,
    display_name TEXT,
    note TEXT,
    bot INTEGER,
    locked INTEGER,
    discoverable INTEGER,
    followers_count INTEGER,
    following_count INTEGER,
    statuses_count INTEGER,
    last_status_at TEXT,
    authoritative INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS follows (
    source_id INTEGER NOT NULL REFERENCES accounts(id),
    target_id INTEGER NOT NULL REFERENCES accounts(id),
    seen_at REAL NOT NULL,
    PRIMARY KEY (source_id, target_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS follows_target ON follows(target_id);
CREATE TABLE IF NOT EXISTS fetches (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
    state TEXT NOT NULL DEFAULT 'pending',
    api_host TEXT,
    cursor TEXT,
    listed INTEGER NOT NULL DEFAULT 0,
    reported INTEGER,
    error TEXT,
    started_at REAL,
    updated_at REAL
);
PRAGMA user_version = 1;
COMMIT;
"""

# Who to fetch next. Distances depend on the seed, so this is rebuilt from `follows` on every run.
QUEUE = """
DROP TABLE IF EXISTS temp.queue;
CREATE TEMP TABLE queue (
    account_id INTEGER PRIMARY KEY,
    host TEXT NOT NULL,
    depth INTEGER NOT NULL,
    due_at REAL NOT NULL
);
CREATE INDEX temp.queue_order ON queue(host, depth, account_id);
"""

COLUMNS = [f.name for f in fields(Account)]
# A copy held by another server must not overwrite what the account's own server said.
UPSERT = f"""
INSERT INTO accounts ({", ".join(COLUMNS)}, updated_at)
VALUES ({", ".join("?" * (len(COLUMNS) + 1))})
ON CONFLICT(acct) DO UPDATE SET
    {", ".join(f"{c} = COALESCE(excluded.{c}, {c})" for c in COLUMNS if c != "acct")},
    updated_at = excluded.updated_at
WHERE excluded.authoritative >= accounts.authoritative
"""


def host_of(acct: str, uri: str | None) -> str:
    try:
        host = urlsplit(uri or "").netloc.lower()
    except ValueError:
        host = ""
    return host or acct.rpartition("@")[2]


class Database:
    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.create_function("host_of", 2, host_of, deterministic=True)

    def close(self) -> None:
        self.conn.close()

    def _upsert(self, account: Account) -> int:
        self.conn.execute(UPSERT, (*astuple(account), time.time()))
        return self.conn.execute(
            "SELECT id FROM accounts WHERE acct = ?", (account.acct,)
        ).fetchone()[0]

    def upsert_account(self, account: Account) -> int:
        with self.conn:
            return self._upsert(account)

    def account(self, account_id: int) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()

    def fetch(self, account_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM fetches WHERE account_id = ?", (account_id,)
        ).fetchone()

    def build_queue(self, seed_id: int, max_age: float) -> None:
        """Queue everyone reachable from the seed over the stored follows."""
        self.max_age = max_age
        self.conn.executescript(QUEUE)
        seed = self.account(seed_id)
        with self.conn:
            self.conn.execute(
                """INSERT INTO queue
                   SELECT account_id, ?, 0, updated_at + ? FROM fetches WHERE account_id = ?""",
                (host_of(seed["acct"], seed["uri"]), max_age, seed_id),
            )
        self.expand(seed_id)

    def expand(self, account_id: int) -> set[str]:
        """Queue an account's followees, or move them closer; return the hosts affected.

        A shorter path to someone already fetched also shortens the paths behind them.
        """
        depth = self.conn.execute(
            "SELECT depth FROM queue WHERE account_id = ?", (account_id,)
        ).fetchone()[0]
        sources, hosts = [account_id], set()
        with self.conn:
            while sources:
                depth += 1
                rows = self.conn.execute(
                    """INSERT INTO queue (account_id, host, depth, due_at)
                       SELECT DISTINCT a.id, host_of(a.acct, a.uri), :depth,
                              CASE WHEN q.state IN ('pending', 'in_progress', 'error')
                                   THEN 0 ELSE COALESCE(q.updated_at + :max_age, 0) END
                       FROM json_each(:sources) s
                       CROSS JOIN follows f ON f.source_id = s.value
                       CROSS JOIN accounts a ON a.id = f.target_id
                       LEFT JOIN fetches q ON q.account_id = a.id
                       WHERE NOT EXISTS (SELECT 1 FROM queue
                                         WHERE account_id = f.target_id AND depth <= :depth)
                       ON CONFLICT (account_id) DO UPDATE SET depth = excluded.depth
                       RETURNING account_id, host""",
                    {"depth": depth, "max_age": self.max_age, "sources": json.dumps(sources)},
                ).fetchall()
                sources = [row["account_id"] for row in rows]
                hosts.update(row["host"] for row in rows)
        return hosts

    def due_hosts(self, now: float) -> list[str]:
        """Hosts with someone to fetch, the closest to the seed first."""
        rows = self.conn.execute(
            "SELECT host FROM queue WHERE due_at <= ? GROUP BY host ORDER BY MIN(depth)", (now,)
        )
        return [row["host"] for row in rows]

    def next_due(self, host: str, now: float) -> sqlite3.Row | None:
        """The account on this host closest to the seed that needs fetching."""
        return self.conn.execute(
            """SELECT a.*, q.depth FROM queue q JOIN accounts a ON a.id = q.account_id
               WHERE q.host = ? AND q.due_at <= ? ORDER BY q.depth, q.account_id LIMIT 1""",
            (host, now),
        ).fetchone()

    def postpone(self, account_id: int, until: float) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE queue SET due_at = ? WHERE account_id = ?", (until, account_id)
            )

    def begin(self, account_id: int, api_host: str, reported: int | None) -> float:
        now = time.time()
        with self.conn:
            self.conn.execute(
                """INSERT OR REPLACE INTO fetches
                   (account_id, state, api_host, reported, started_at, updated_at)
                   VALUES (?, 'in_progress', ?, ?, ?, ?)""",
                (account_id, api_host, reported, now, now),
            )
        return now

    def save_page(self, account_id: int, accounts: Iterable[Account], cursor: str | None) -> int:
        """Store one page and the position after it atomically; return edges listed so far."""
        now = time.time()
        with self.conn:
            targets = {self._upsert(a) for a in accounts}
            self.conn.executemany(
                """INSERT INTO follows VALUES (?, ?, ?)
                   ON CONFLICT DO UPDATE SET seen_at = excluded.seen_at""",
                [(account_id, t, now) for t in targets],
            )
            listed = self.conn.execute(
                """SELECT COUNT(*) FROM follows WHERE source_id = ?
                   AND seen_at >= (SELECT started_at FROM fetches WHERE account_id = ?)""",
                (account_id, account_id),
            ).fetchone()[0]
            self.conn.execute(
                "UPDATE fetches SET cursor = ?, listed = ?, updated_at = ? WHERE account_id = ?",
                (cursor, listed, now, account_id),
            )
        return listed

    def finish(self, account_id: int, state: str) -> None:
        """Complete a listing and drop edges that were not seen during it."""
        with self.conn:
            self.conn.execute(
                """DELETE FROM follows WHERE source_id = ?
                   AND seen_at < (SELECT started_at FROM fetches WHERE account_id = ?)""",
                (account_id, account_id),
            )
            self.conn.execute(
                """UPDATE fetches SET state = ?, cursor = NULL, error = NULL, updated_at = ?
                   WHERE account_id = ?""",
                (state, time.time(), account_id),
            )

    def fail(self, account_id: int, state: str, message: str) -> None:
        """Record a failure. The cursor survives a temporary 'error' so it can be resumed."""
        with self.conn:
            self.conn.execute(
                """INSERT INTO fetches (account_id, state, error, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT DO UPDATE SET state = excluded.state, error = excluded.error,
                       updated_at = excluded.updated_at,
                       cursor = CASE WHEN excluded.state = 'error' THEN cursor END""",
                (account_id, state, message, time.time()),
            )
            if state in ("hidden", "not_found"):  # no longer public: forget the old list
                self.conn.execute("DELETE FROM follows WHERE source_id = ?", (account_id,))
