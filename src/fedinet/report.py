"""Render recommendations and the graph around them as one self-contained HTML file."""

import html
import json
import re
import sqlite3
from datetime import datetime
from importlib.resources import files

import numpy as np

from .cluster import find_clusters
from .language import detect
from .recommend import Recommendations

MAX_FOLLOWING = 300  # the browser lays the graph out itself, comparing every pair of nodes
MAX_SIMILAR = 30


def plain_text(note: str | None) -> str:
    text = re.sub(r"<br\s*/?>|</p>", "\n", note or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def counts(followers: object, following: object, seen: int) -> tuple[int | None, int | None]:
    """Follower and following counts, or None where the server hides or garbles them.

    Hidden counts arrive as '?', a negative number, or a 0 that the followers we saw contradict.
    """
    if isinstance(followers, int) and 0 <= followers < seen:
        followers, following = None, following or None
    return tuple(n if isinstance(n, int) and n >= 0 else None for n in (followers, following))


def web_url(url: str | None) -> str | None:
    return url if url and url.startswith(("https://", "http://")) else None


def build(conn: sqlite3.Connection, result: Recommendations, now: datetime) -> dict:
    follows = result.follows
    collaborative = {int(i): rank for rank, i in enumerate(result.collaborative, 1)}
    popular = {int(i): rank for rank, i in enumerate(result.popular, 1)}
    recommended = [*collaborative, *(i for i in popular if i not in collaborative)]

    # Keep the followees that say the most about the recommendations.
    ties = follows[result.following][:, recommended].sum(axis=1)
    ties += follows[result.following][:, result.following].sum(axis=1)
    following = result.following[np.argsort(-ties, kind="stable")][:MAX_FOLLOWING]

    def account(i: int) -> sqlite3.Row:
        return conn.execute("SELECT * FROM accounts WHERE id = ?", (i,)).fetchone()

    kinds = {result.seed: "seed"} | {int(i): "following" for i in following}
    followed = set(result.following.tolist())
    similar = 0
    for i in map(int, result.neighbors):
        if similar == MAX_SIMILAR:
            break
        # Naming someone the user does not follow yet needs their consent, as above.
        if i not in followed and account(i)["discoverable"] == 1:
            kinds[i] = "similar"
            similar += 1

    ids = [*kinds, *(i for i in recommended if i not in kinds)]
    seen = follows.sum(axis=0)
    by_following = follows[result.following].sum(axis=0)
    by_similar = follows[result.neighbors].sum(axis=0)
    edges = np.column_stack(follows[ids][:, ids].tocoo().coords).tolist()
    # Everyone hangs off the seed, which would blur the groups between them.
    clusters = find_clusters(range(1, len(ids)), edges)
    cluster_of = {n: c for c, members in enumerate(clusters) for n in members}
    nodes = []
    for index, i in enumerate(ids):
        row = account(i)
        followers, followees = counts(row["followers_count"], row["following_count"], seen[i])
        note = plain_text(row["note"])
        nodes.append(
            {
                "acct": row["acct"],
                "name": row["display_name"] or row["acct"].partition("@")[0],
                "url": web_url(row["url"]) or web_url(row["uri"]),
                "note": note,
                "language": detect(row["display_name"], note),
                "cluster": cluster_of.get(index),
                "followers": followers,
                "following": followees,
                "last": (row["last_status_at"] or "")[:10] or None,
                "kind": kinds.get(i),
                "collaborative": collaborative.get(i),
                "popular": popular.get(i),
                "seen": int(seen[i]),
                "byFollowing": int(by_following[i]),
                "bySimilar": int(by_similar[i]),
            }
        )
    return {
        "generated": now.strftime("%Y-%m-%d %H:%M"),
        "accounts": conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
        "follows": follows.nnz,
        "followingTotal": len(result.following),
        "followingShown": len(following),
        "neighbors": len(result.neighbors),
        "nodes": nodes,
        "edges": edges,
        "clusters": [[nodes[n]["name"] for n in members[:3]] for members in clusters],
    }


def render(data: dict) -> str:
    template = files(__package__).joinpath("report.html").read_text(encoding="utf-8")
    # Profiles are written by strangers: "<" must not be able to close the script element.
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return template.replace("__DATA__", payload)
