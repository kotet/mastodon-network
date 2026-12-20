from dataclasses import dataclass


class FetchFailed(Exception):
    """An expected failure; `state` is what gets recorded for the account."""

    def __init__(self, state: str, message: str):
        super().__init__(message)
        self.state = state


@dataclass(slots=True)
class Account:
    acct: str  # user@domain, lowercase
    uri: str | None = None
    url: str | None = None
    display_name: str | None = None
    note: str | None = None
    bot: bool | None = None
    locked: bool | None = None
    discoverable: bool | None = None
    followers_count: int | None = None
    following_count: int | None = None
    statuses_count: int | None = None
    last_status_at: str | None = None
    authoritative: bool = False  # reported by the account's own server


@dataclass(slots=True)
class Page:
    accounts: list[Account]
    cursor: str | None  # None when this was the last page


def normalize_domain(domain: str) -> str:
    domain = domain.strip().rstrip(".").lower()
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        return domain


def normalize_acct(acct: str, default_domain: str | None = None) -> str:
    """Return user@domain. Raises ValueError when it is not a usable address."""
    user, _, domain = acct.strip().removeprefix("acct:").removeprefix("@").partition("@")
    domain = domain or default_domain or ""
    if not user or not domain or "@" in domain or "/" in domain:
        raise ValueError(f"user@domain の形式ではありません: {acct}")
    return f"{user.lower()}@{normalize_domain(domain)}"
