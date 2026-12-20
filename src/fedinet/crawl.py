import asyncio
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable
from urllib.parse import urlsplit

from .client import Client, check_host
from .db import Database
from .models import Account, FetchFailed
from .platforms import MastodonAPI, MisskeyAPI, connect, webfinger

RESUME_WITHIN = 7 * 86400
MAX_CONSECUTIVE_ERRORS = 3
# These describe the server rather than one account, so the rest of the host is skipped.
HOST_WIDE = ("unauthorized", "unsupported")

Report = Callable[[str, str, str], None]  # acct, state, detail


class Crawler:
    def __init__(
        self,
        db: Database,
        client: Client,
        *,
        max_age: float,
        max_following: int,
        report: Report = lambda *_: None,
    ):
        self.db = db
        self.client = client
        self.max_age = max_age
        self.max_following = max_following
        self.report = report
        self.apis: dict[str, MastodonAPI | MisskeyAPI] = {}

    async def fetch_seed(self, acct: str) -> int:
        """Fetch the starting account's list unless a fresh one is stored; return its id."""
        acct, uri = await webfinger(self.client, acct)
        self.client.token_host = check_host(uri)
        seed_id = self.db.upsert_account(Account(acct=acct, uri=uri))
        row = self.db.fetch(seed_id)
        fresh = row and row["state"] in ("ok", "partial")
        if not fresh or row["updated_at"] < time.time() - self.max_age:
            await self.fetch_account(self.db.account(seed_id))
        self.db.enqueue_followees(seed_id)
        return seed_id

    def due(self, seed_id: int) -> list[sqlite3.Row]:
        return self.db.due(seed_id, time.time() - self.max_age)

    async def fetch_all(self, accounts: list[sqlite3.Row]) -> None:
        """Fetch accounts, hosts in parallel and each host sequentially."""
        groups = defaultdict(list)
        for account in accounts:
            host = urlsplit(account["uri"] or "").netloc.lower()
            groups[host or account["acct"].rpartition("@")[2]].append(account)
        async with asyncio.TaskGroup() as tasks:
            for group in groups.values():
                tasks.create_task(self._fetch_host(group))

    async def _fetch_host(self, accounts: list[sqlite3.Row]) -> None:
        errors = 0
        for i, account in enumerate(accounts):
            try:
                state, listed = await self.fetch_account(account)
                self.report(account["acct"], state, f"{listed} 件")
                errors = 0
            except FetchFailed as e:
                self.report(account["acct"], e.state, str(e))
                errors = errors + 1 if e.state == "error" else 0
                if e.state in HOST_WIDE or errors >= MAX_CONSECUTIVE_ERRORS:
                    for rest in accounts[i + 1 :]:
                        self.db.fail(rest["id"], e.state, str(e))
                        self.report(rest["acct"], e.state, "同じサーバーの失敗によりスキップ")
                    return

    async def fetch_account(self, account: sqlite3.Row) -> tuple[str, int]:
        """Fetch one following list. Failures are recorded, then re-raised."""
        try:
            return await self._fetch_account(account)
        except FetchFailed as e:
            self.db.fail(account["id"], e.state, str(e))
            raise

    async def _fetch_account(self, account: sqlite3.Row) -> tuple[str, int]:
        account_id, acct, uri = account["id"], account["acct"], account["uri"]
        if not uri:
            _, uri = await webfinger(self.client, acct)
            self.db.upsert_account(Account(acct=acct, uri=uri))
        host = check_host(uri)
        if host not in self.apis:
            self.apis[host] = await connect(self.client, host)
        api = self.apis[host]

        row = self.db.fetch(account_id)
        hidden = False
        if (
            row
            and row["cursor"]
            and row["api_host"] == host
            and row["started_at"] > time.time() - RESUME_WITHIN
        ):
            cursor, reported, listed = row["cursor"], row["reported"], row["listed"]
        else:
            profile, cursor, hidden = await api.prepare(acct)
            reported = profile.following_count if profile else None
            listed = 0
            if profile and profile.acct == acct:
                self.db.upsert_account(profile)
            self.db.begin(account_id, host, reported)

        while True:
            page = await api.page(acct, cursor)
            truncated = False
            if page.accounts:
                listed = self.db.save_page(account_id, page.accounts, page.cursor)
                truncated = page.cursor is not None and listed >= self.max_following
            cursor = page.cursor
            if cursor is None or not page.accounts or truncated:
                break

        if listed == 0 and (hidden or reported):
            raise FetchFailed("hidden", "フォロー一覧が非公開です")
        short = reported is not None and listed < reported * 0.9
        state = "partial" if truncated or short else "ok"
        self.db.finish(account_id, state)
        return state, listed
