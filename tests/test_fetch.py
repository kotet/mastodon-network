import asyncio
import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from fedinet.cli import app
from fedinet.client import Client
from fedinet.crawl import Crawler
from fedinet.db import Database
from fedinet.models import Account, FetchFailed, normalize_acct


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds
        await asyncio.sleep(0)


@pytest.fixture
def web():
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    yield database
    database.close()


def server(web, host, software, robots="", robots_status=200):
    web.get(f"https://{host}/robots.txt").respond(robots_status, text=robots)
    web.get(f"https://{host}/.well-known/nodeinfo").respond(
        json={"links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                         "href": f"https://{host}/nodeinfo/2.0"}]}
    )  # fmt: skip
    web.get(f"https://{host}/nodeinfo/2.0").respond(json={"software": {"name": software}})


def profile(acct, host, **extra):
    user = acct.partition("@")[0]
    return {"id": f"id-{user}", "acct": acct, "uri": f"https://{host}/users/{user}", **extra}


def mastodon_user(web, host, user, pages, **extra):
    count = sum(map(len, pages))
    web.get(f"https://{host}/api/v1/accounts/lookup", params={"acct": user}).respond(
        json=profile(user, host, **{"following_count": count, **extra})
    )
    base = f"https://{host}/api/v1/accounts/id-{user}/following?limit=80"

    def respond(request):
        n = int(request.url.params.get("max_id", 0))
        headers = {}
        if n + 1 < len(pages):
            headers["Link"] = f'<{base}&max_id={n + 1}>; rel="next"'
        return httpx.Response(200, json=pages[n], headers=headers)

    return web.get(url__startswith=base).mock(side_effect=respond)


def run(db, work, *, max_following=5000, max_age=86400, clock=None, reports=None, **options):
    clock = clock or Clock()
    options = {"interval": 1, "slow_interval": 60, **options}

    async def main():
        async with Client(clock=clock, sleep=clock.sleep, **options) as client:
            crawler = Crawler(
                db, client, max_age=max_age, max_following=max_following,
                report=lambda *a: reports.append(a) if reports is not None else None,
            )  # fmt: skip
            return await work(crawler)

    return asyncio.run(main())


def add(db, acct, host):
    return db.account(
        db.upsert_account(Account(acct=acct, uri=f"https://{host}/users/{acct.split('@')[0]}"))
    )


async def crawl_from(crawler, *accounts):
    """Crawl just these accounts, as followees of an already fetched seed."""
    db = crawler.db
    seed = add(db, "seed@seed.example", "seed.example")["id"]
    db.begin(seed, "seed.example", None)
    db.save_page(seed, [Account(acct=a["acct"], uri=a["uri"]) for a in accounts], None)
    db.finish(seed, "ok")
    await crawler.crawl(seed, len(accounts))


def targets(db, acct):
    rows = db.conn.execute(
        """SELECT t.acct FROM follows f JOIN accounts s ON s.id = f.source_id
           JOIN accounts t ON t.id = f.target_id WHERE s.acct = ?""",
        (acct,),
    )
    return {r[0] for r in rows}


def webfinger(web, acct, uri):
    web.get(f"https://{acct.split('@')[1]}/.well-known/webfinger").respond(
        json={"subject": f"acct:{acct}", "links": [
            {"rel": "self", "type": "application/activity+json", "href": uri}]}
    )  # fmt: skip


def test_normalize_acct():
    assert normalize_acct("@Kotet@Example.COM") == "kotet@example.com"
    assert normalize_acct("a", "例え.jp") == "a@xn--r8jz45g.jp"
    for bad in ("kotet", "@", "a@b@c", "a@b/c"):
        with pytest.raises(ValueError):
            normalize_acct(bad)


def test_crawls_seed_then_followees_across_platforms(web, db):
    webfinger(web, "me@one.example", "https://one.example/users/me")
    server(web, "one.example", "mastodon")
    server(web, "mk.example", "misskey")
    mastodon_user(web, "one.example", "me", [
        [profile("bob", "one.example")], [profile("mio@mk.example", "mk.example")],
    ])  # fmt: skip
    mastodon_user(web, "one.example", "bob", [[profile("zed@two.example", "two.example")]])
    web.post("https://mk.example/api/users/following").respond(json=[
        {"id": "f1", "followee": {"id": "u9", "username": "Local", "host": None}},
        {"id": "f0", "followee": {"id": "u8", "username": "zed", "host": "two.example",
                                  "uri": "https://two.example/users/zed"}},
    ])  # fmt: skip

    async def work(crawler):
        seed = await crawler.fetch_seed("me@one.example")
        await crawler.crawl(seed, 2)

    run(db, work)
    assert targets(db, "me@one.example") == {"bob@one.example", "mio@mk.example"}
    assert targets(db, "bob@one.example") == {"zed@two.example"}
    assert targets(db, "mio@mk.example") == {"local@mk.example", "zed@two.example"}
    uri = db.conn.execute("SELECT uri FROM accounts WHERE acct='local@mk.example'").fetchone()[0]
    assert uri == "https://mk.example/users/u9"


@pytest.mark.parametrize(
    ("robots", "status", "gap"),
    [
        ("User-agent: *\nAllow: /\nDisallow: /api", 200, 60),
        ("User-agent: *\nDisallow: /media", 200, 1),
        ("User-agent: *\nCrawl-delay: 10", 200, 10),
        ("", 404, 1),
        ("", 503, 60),
    ],
)
def test_interval_follows_robots(web, db, robots, status, gap):
    server(web, "mk.example", "misskey", robots, status)
    clock, times = Clock(), []

    def respond(request):
        times.append(clock.now)
        n = len(times)
        size = 100 if n < 3 else 1
        return httpx.Response(200, json=[
            {"id": f"{n}-{i}", "followee": {"id": "u", "username": f"u{n}x{i}", "host": None}}
            for i in range(size)
        ])  # fmt: skip

    route = web.post("https://mk.example/api/users/following").mock(side_effect=respond)
    account = add(db, "mio@mk.example", "mk.example")
    assert run(db, lambda c: c.fetch_account(account), clock=clock) == ("ok", 201)
    assert [b - a for a, b in zip(times, times[1:], strict=False)] == [gap, gap]
    assert json.loads(route.calls[1].request.content)["untilId"] == "1-99"


def test_error_keeps_position_and_resumes(web, db):
    server(web, "one.example", "mastodon")
    people = [[profile(f"p{i}", "one.example")] for i in range(3)]
    route = mastodon_user(web, "one.example", "bob", people)
    working = route.side_effect
    route.mock(
        side_effect=lambda r: httpx.Response(500) if "max_id=1" in str(r.url) else working(r)
    )
    account = add(db, "bob@one.example", "one.example")
    with pytest.raises(FetchFailed):
        run(db, lambda c: c.fetch_account(account))
    assert db.fetch(account["id"])["state"] == "error"
    assert targets(db, "bob@one.example") == {"p0@one.example"}

    before = route.call_count
    route.mock(side_effect=working)
    assert run(db, lambda c: c.fetch_account(account)) == ("ok", 3)
    assert [c.request.url.params.get("max_id") for c in route.calls[before:]] == ["1", "2"]


def test_refetch_removes_unfollowed(web, db):
    server(web, "one.example", "mastodon")
    a, b = profile("a", "one.example"), profile("b", "one.example")
    account = add(db, "bob@one.example", "one.example")
    mastodon_user(web, "one.example", "bob", [[a, b]])
    run(db, lambda c: c.fetch_account(account))
    mastodon_user(web, "one.example", "bob", [[b]])
    run(db, lambda c: c.fetch_account(account))
    assert targets(db, "bob@one.example") == {"b@one.example"}


@pytest.mark.parametrize(
    ("extra", "pages", "state"),
    [
        ({"hide_collections": True, "following_count": 5}, [[]], "hidden"),
        ({"following_count": 5}, [[]], "hidden"),
        ({}, [[]], "ok"),
        ({"following_count": 5}, [[profile("a", "one.example")]], "partial"),
    ],
)
def test_mastodon_states(web, db, extra, pages, state):
    server(web, "one.example", "mastodon")
    mastodon_user(web, "one.example", "bob", pages, **extra)
    account = add(db, "bob@one.example", "one.example")
    run(db, lambda c: crawl_from(c, account))
    assert db.fetch(account["id"])["state"] == state


def test_max_following_stops_early(web, db):
    server(web, "one.example", "mastodon")
    people = [[profile(f"p{i}", "one.example")] for i in range(5)]
    route = mastodon_user(web, "one.example", "bob", people)
    account = add(db, "bob@one.example", "one.example")
    assert run(db, lambda c: c.fetch_account(account), max_following=2) == ("partial", 2)
    assert route.call_count == 2


def test_misskey_hidden_does_not_stop_host(web, db):
    server(web, "mk.example", "misskey")
    route = web.post("https://mk.example/api/users/following")
    route.side_effect = [
        httpx.Response(400, json={"error": {"code": "FORBIDDEN"}}),
        httpx.Response(200, json=[]),
    ]
    people = [add(db, f"{u}@mk.example", "mk.example") for u in "ab"]
    run(db, lambda c: crawl_from(c, *people))
    assert [db.fetch(p["id"])["state"] for p in people] == ["hidden", "ok"]


def test_unauthorized_skips_rest_of_host(web, db):
    server(web, "gts.example", "gotosocial")
    route = web.get(url__startswith="https://gts.example/api/").respond(401)
    people = [add(db, f"{u}@gts.example", "gts.example") for u in "abc"]
    reports = []
    run(db, lambda c: crawl_from(c, *people), reports=reports)
    assert route.call_count == 1
    assert [r[1] for r in reports] == ["unauthorized"]


def chain(web, host, *users):
    """Each user follows only the next one; the last follows nobody."""
    server(web, host, "mastodon")
    for user, following in zip(users, [*users[1:], None], strict=True):
        mastodon_user(web, host, user, [[profile(following, host)] if following else []])


def test_crawls_without_depth_limit_until_cancelled(web, db):
    chain(web, "one.example", *"abcdef")
    webfinger(web, "a@one.example", "https://one.example/users/a")
    reports = []

    async def work(crawler):
        task = asyncio.create_task(crawler.crawl(await crawler.fetch_seed("a@one.example")))
        async with asyncio.timeout(10):
            while len(reports) < 5:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert not task.done()  # keeps waiting for lists to expire
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(db, work, reports=reports)
    assert [r[0][0] for r in reports] == list("bcdef")
    assert [r[2].split()[0] for r in reports] == list("12345")


def test_limit_resumes_where_it_stopped(web, db):
    chain(web, "one.example", *"abcde")
    webfinger(web, "a@one.example", "https://one.example/users/a")
    reports = []

    async def work(crawler):
        await crawler.crawl(await crawler.fetch_seed("a@one.example"), 2)

    for _ in range(3):  # the last run ends early: nobody is left
        run(db, work, reports=reports)
    assert [r[0][0] for r in reports] == list("bcde")


def test_closest_account_on_a_host_goes_first(web, db):
    server(web, "one.example", "mastodon")
    webfinger(web, "a@one.example", "https://one.example/users/a")
    follows = {"a": "bc", "b": "d", "c": "e", "d": "", "e": ""}
    for user, following in follows.items():
        mastodon_user(web, "one.example", user, [[profile(f, "one.example") for f in following]])
    add(db, "d@one.example", "one.example")  # an older id must not beat a shorter distance
    reports = []

    async def work(crawler):
        await crawler.crawl(await crawler.fetch_seed("a@one.example"), 4)

    run(db, work, reports=reports)
    assert {r[0][0] for r in reports[:2]} == {"b", "c"}


def test_shorter_path_updates_distances_behind_it(db):
    ids = {u: add(db, f"{u}@one.example", "one.example")["id"] for u in "abcdx"}

    def follow(source, *names):
        db.begin(ids[source], "one.example", None)
        db.save_page(ids[source], [Account(acct=f"{n}@one.example") for n in names], None)
        db.finish(ids[source], "ok")

    def depths():
        rows = db.conn.execute("SELECT account_id, depth FROM queue")
        names = {i: u for u, i in ids.items()}
        return {names[i]: depth for i, depth in rows}

    for source, target in ("ab", "bc", "cd", "da"):
        follow(source, target)
    follow("a", "b", "x")
    db.build_queue(ids["a"], 86400)
    assert depths() == {"a": 0, "b": 1, "x": 1, "c": 2, "d": 3}
    follow("a", "b", "x", "c")
    assert db.expand(ids["a"]) == {"one.example"}
    assert depths() == {"a": 0, "b": 1, "x": 1, "c": 1, "d": 2}


def test_repeated_errors_pause_host_and_malformed_data_is_contained(web, db):
    server(web, "bad.example", "mastodon")
    server(web, "one.example", "mastodon")
    web.get(url__startswith="https://bad.example/api/").respond(
        json={"id": "1", "acct": 5, "uri": "x"}
    )
    mastodon_user(web, "one.example", "bob", [[]])
    people = [add(db, f"{u}@bad.example", "bad.example") for u in "abcde"]
    people.append(add(db, "bob@one.example", "one.example"))
    reports = []
    run(db, lambda c: crawl_from(c, *people), reports=reports)
    assert sorted(r[1] for r in reports) == ["error"] * 3 + ["ok"]
    assert db.fetch(people[4]["id"]) is None


def test_robots_is_reloaded_daily(web, db):
    robots = web.get("https://one.example/robots.txt").respond(404)
    web.get("https://one.example/x").respond(200)
    clock = Clock()

    async def work(crawler):
        for elapsed in (0, 80000, 90000):
            clock.now = elapsed
            await crawler.client.get("https://one.example/x")

    run(db, work, clock=clock)
    assert robots.call_count == 2


def test_rate_limits_are_waited_out(web, db):
    web.get("https://one.example/robots.txt").respond(404)
    route = web.get("https://one.example/x")
    low = {"X-RateLimit-Limit": "300", "X-RateLimit-Remaining": "10", "Retry-After": "200"}
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "100"}),
        httpx.Response(200, headers=low),
        httpx.Response(200),
    ]
    clock, seen = Clock(), []

    async def work(crawler):
        for _ in range(2):
            await crawler.client.get("https://one.example/x")
            seen.append(clock.now)

    run(db, work, clock=clock)
    assert seen == [102, 303]


def test_token_only_goes_to_seed_host(web, db):
    webfinger(web, "me@one.example", "https://one.example/users/me")
    server(web, "one.example", "mastodon")
    server(web, "two.example", "mastodon")
    mastodon_user(web, "one.example", "me", [[profile("bob@two.example", "two.example")]],
                  hide_collections=True)  # fmt: skip
    mastodon_user(web, "two.example", "bob", [[]])

    async def work(crawler):
        await crawler.crawl(await crawler.fetch_seed("me@one.example"), 1)

    run(db, work, token="secret")
    sent = {c.request.url.host for c in web.calls if "authorization" in c.request.headers}
    assert sent == {"one.example"}
    assert targets(db, "me@one.example") == {"bob@two.example"}


@pytest.mark.parametrize(
    "uri", ["http://one.example/u", "https://127.0.0.1/u", "https://localhost/u", "https://[::1]/u"]
)
def test_refuses_non_public_hosts(web, db, uri):
    account = db.account(db.upsert_account(Account(acct="x@one.example", uri=uri)))
    run(db, lambda c: crawl_from(c, account))
    assert db.fetch(account["id"])["state"] == "unsupported"
    assert not web.calls


def test_remote_copy_does_not_overwrite_authoritative(db):
    db.upsert_account(Account(acct="a@x.example", following_count=100, authoritative=True))
    row = db.account(db.upsert_account(Account(acct="a@x.example", following_count=3)))
    assert row["following_count"] == 100


def test_cli_explains_hidden_seed(web, tmp_path, monkeypatch):
    monkeypatch.delenv("FEDINET_TOKEN", raising=False)
    webfinger(web, "me@one.example", "https://one.example/users/me")
    server(web, "one.example", "mastodon")
    mastodon_user(web, "one.example", "me", [[]], hide_collections=True)
    path = str(tmp_path / "d" / "n.db")
    result = CliRunner().invoke(
        app, ["fetch", "@me@one.example", "--db", path, "--interval", "0.5"]
    )
    assert result.exit_code == 1
    assert "FEDINET_TOKEN" in result.output
    assert CliRunner().invoke(app, ["status", "--db", path]).exit_code == 0
