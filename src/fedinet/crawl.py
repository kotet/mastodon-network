import asyncio
import sqlite3
import time
from collections.abc import Callable, Iterable

from .client import Client, check_host
from .db import Database
from .models import Account, FetchFailed
from .platforms import MastodonAPI, MisskeyAPI, connect, webfinger

RESUME_WITHIN = 7 * 86400
RETRY_AFTER = 86400
RESCAN_INTERVAL = 600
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
        self.active: set[str] = set()  # hosts being crawled
        self.paused: dict[str, float] = {}  # host -> when to try it again

    async def fetch_seed(self, acct: str) -> int:
        """Fetch the starting account's list unless a fresh one is stored; return its id."""
        acct, uri = await webfinger(self.client, acct)
        self.client.token_host = check_host(uri)
        seed_id = self.db.upsert_account(Account(acct=acct, uri=uri))
        row = self.db.fetch(seed_id)
        fresh = row and row["state"] in ("ok", "partial")
        if not fresh or row["updated_at"] < time.time() - self.max_age:
            await self.fetch_account(self.db.account(seed_id))
        return seed_id

    async def crawl(self, seed_id: int, limit: int | None = None) -> None:
        """Follow the graph outwards from the seed, forever unless a limit is given.

        Hosts run in parallel and each takes its accounts closest to the seed first. Waiting for
        a whole level instead would leave every host idle until the largest one had finished.
        """
        self.remaining = float("inf") if limit is None else limit
        self.db.build_queue(seed_id, self.max_age)
        async with asyncio.TaskGroup() as self.tasks:
            self._start(self.db.due_hosts(time.time()))
            while limit is None:
                await asyncio.sleep(RESCAN_INTERVAL)  # pick up retries and expired lists
                self._start(self.db.due_hosts(time.time()))

    def _start(self, hosts: Iterable[str]) -> None:
        for host in hosts:
            if host not in self.active and self.paused.get(host, 0) <= time.time():
                self.active.add(host)
                self.tasks.create_task(self._crawl_host(host))

    async def _crawl_host(self, host: str) -> None:
        errors = 0
        while self.remaining > 0 and (account := self.db.next_due(host, time.time())):
            self.remaining -= 1
            try:
                state, listed = await self.fetch_account(account)
                detail = f"{listed} 件"
            except FetchFailed as e:
                state, detail = e.state, str(e)
            errors = errors + 1 if state == "error" else 0
            wait = RETRY_AFTER if state == "error" else max(self.max_age, RETRY_AFTER)
            self.db.postpone(account["id"], time.time() + wait)
            self._start(self.db.expand(account["id"]))
            pause = state in HOST_WIDE or errors >= MAX_CONSECUTIVE_ERRORS
            if pause:
                self.paused[host] = time.time() + wait
                detail += f" ({host} を {wait / 86400:g} 日間スキップ)"
            self.report(account["acct"], state, f"{account['depth']} ホップ, {detail}")
            if pause:
                break
        self.active.discard(host)

    async def fetch_account(self, account: sqlite3.Row) -> tuple[str, int]:
        """Fetch one following list. Failures are recorded, then re-raised."""
        try:
            return await self._fetch_account(account)
        except FetchFailed as e:
            self.db.fail(account["id"], e.state, str(e))
            raise
        except sqlite3.Error:
            raise
        except Exception as e:  # one server's malformed data must not end an endless crawl
            message = f"想定外のエラー: {e!r}"
            self.db.fail(account["id"], "error", message)
            raise FetchFailed("error", message) from e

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
