"""Server discovery and the API differences between fediverse software."""

from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit

import httpx

from .client import Client, check_host
from .models import Account, FetchFailed, Page, normalize_acct

MASTODON_API = {
    "mastodon", "hometown", "fedibird", "kmyblue", "glitchsoc",
    "pleroma", "akkoma", "gotosocial", "pixelfed",
}  # fmt: skip
MISSKEY_API = {"misskey", "sharkey", "cherrypick", "firefish", "calckey", "foundkey", "iceshrimp"}
MASTODON_PAGE = 80
MISSKEY_PAGE = 100


def json_body(response: httpx.Response, kind: type) -> Any:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, kind):
        raise FetchFailed("error", f"想定外の応答です: {response.url}")
    return body


def check_status(response: httpx.Response) -> None:
    code = response.status_code
    if code in (401, 403):
        raise FetchFailed("unauthorized", f"HTTP {code}: 未認証では取得できません")
    if code in (404, 410):
        raise FetchFailed("not_found", f"HTTP {code}")
    if code != 200:
        raise FetchFailed("error", f"HTTP {code}")


async def webfinger(client: Client, acct: str) -> tuple[str, str]:
    """Resolve user@domain to its canonical address and ActivityPub URI."""
    domain = acct.rpartition("@")[2]
    query = urlencode({"resource": f"acct:{acct}"})
    response = await client.get(
        f"https://{domain}/.well-known/webfinger?{query}", follow_redirects=True
    )
    check_status(response)
    body = json_body(response, dict)
    for link in body.get("links") or []:
        is_activity = "activity" in str(link.get("type"))
        if link.get("rel") == "self" and is_activity and link.get("href"):
            check_host(link["href"])
            subject = str(body.get("subject", ""))
            try:
                return normalize_acct(subject if subject.startswith("acct:") else acct), link[
                    "href"
                ]
            except ValueError:
                return acct, link["href"]
    raise FetchFailed("not_found", "WebFinger に ActivityPub のアカウントがありません")


async def detect_software(client: Client, host: str) -> str:
    response = await client.get(f"https://{host}/.well-known/nodeinfo", follow_redirects=True)
    check_status(response)
    links = [
        link["href"]
        for link in json_body(response, dict).get("links") or []
        if "nodeinfo" in str(link.get("rel")) and link.get("href")
    ]
    if not links:
        raise FetchFailed("unsupported", "NodeInfo がありません")
    response = await client.get(urljoin(f"https://{host}/", links[-1]), follow_redirects=True)
    check_status(response)
    software = json_body(response, dict).get("software") or {}
    return str(software.get("name", "")).lower()


def mastodon_account(data: dict, domain: str) -> Account:
    acct = normalize_acct(data["acct"], domain)
    return Account(
        acct=acct,
        uri=data.get("uri"),
        url=data.get("url"),
        display_name=data.get("display_name"),
        note=data.get("note"),
        bot=data.get("bot"),
        locked=data.get("locked"),
        discoverable=data.get("discoverable"),
        followers_count=data.get("followers_count"),
        following_count=data.get("following_count"),
        statuses_count=data.get("statuses_count"),
        last_status_at=data.get("last_status_at"),
        authoritative=acct.endswith(f"@{domain}"),
    )


def misskey_account(data: dict, host: str, domain: str) -> Account:
    local = not data.get("host")
    return Account(
        acct=normalize_acct(f"{data['username']}@{data.get('host') or domain}"),
        uri=f"https://{host}/users/{data['id']}" if local else data.get("uri"),
        url=f"https://{host}/@{data['username']}" if local else data.get("url"),
        display_name=data.get("name"),
        note=data.get("description"),
        bot=data.get("isBot"),
        locked=data.get("isLocked"),
        followers_count=data.get("followersCount"),
        following_count=data.get("followingCount"),
        statuses_count=data.get("notesCount"),
        last_status_at=data.get("updatedAt"),
        authoritative=local,
    )


class MastodonAPI:
    def __init__(self, client: Client, host: str):
        self.client = client
        self.host = host

    async def prepare(self, acct: str) -> tuple[Account | None, str | None, bool]:
        """Return the profile, the first cursor, and whether the list is marked hidden."""
        user, _, domain = acct.partition("@")
        query = urlencode({"acct": user})
        response = await self.client.get(f"https://{self.host}/api/v1/accounts/lookup?{query}")
        check_status(response)
        data = json_body(response, dict)
        try:
            account = mastodon_account(data, domain)
            first = f"/api/v1/accounts/{data['id']}/following?limit={MASTODON_PAGE}"
        except (KeyError, ValueError) as e:
            raise FetchFailed("error", f"想定外のアカウント情報です: {e!r}") from e
        return account, f"https://{self.host}{first}", bool(data.get("hide_collections"))

    async def page(self, acct: str, cursor: str | None) -> Page:
        assert cursor is not None
        response = await self.client.get(cursor)
        check_status(response)
        domain = acct.rpartition("@")[2]
        accounts = []
        for item in json_body(response, list):
            try:
                accounts.append(mastodon_account(item, domain))
            except (KeyError, TypeError, ValueError):
                continue  # one malformed remote profile should not lose the list
        following = response.links.get("next", {}).get("url")
        if following and urlsplit(following).netloc.lower() != self.host:
            raise FetchFailed("error", f"次のページが別のホストを指しています: {following}")
        return Page(accounts, following if following != cursor else None)


class MisskeyAPI:
    def __init__(self, client: Client, host: str):
        self.client = client
        self.host = host

    async def prepare(self, acct: str) -> tuple[Account | None, str | None, bool]:
        # users/following accepts a username, so no lookup: requests may cost a minute each.
        return None, None, False

    async def page(self, acct: str, cursor: str | None) -> Page:
        user, _, domain = acct.partition("@")
        payload = {"username": user, "host": None, "limit": MISSKEY_PAGE}
        if cursor:
            payload["untilId"] = cursor
        response = await self.client.request(
            "POST", f"https://{self.host}/api/users/following", json=payload
        )
        if response.status_code != 200:
            try:
                code = response.json()["error"]["code"]
            except (ValueError, KeyError, TypeError):
                code = None
            if code == "FORBIDDEN":
                raise FetchFailed("hidden", "フォロー一覧が非公開です")
            if code == "NO_SUCH_USER":
                raise FetchFailed("not_found", "ユーザーが存在しません")
        check_status(response)
        items = json_body(response, list)
        accounts = []
        for item in items:
            try:
                accounts.append(misskey_account(item["followee"], self.host, domain))
            except (KeyError, TypeError, ValueError):
                continue
        more = len(items) >= MISSKEY_PAGE and items[-1].get("id") != cursor
        return Page(accounts, items[-1]["id"] if more else None)


async def connect(client: Client, host: str) -> MastodonAPI | MisskeyAPI:
    software = await detect_software(client, host)
    if software in MASTODON_API:
        return MastodonAPI(client, host)
    if software in MISSKEY_API:
        return MisskeyAPI(client, host)
    raise FetchFailed("unsupported", f"未対応のソフトウェアです: {software or '不明'}")
