import json
import re

import pytest
from typer.testing import CliRunner

from fedinet.cli import app
from fedinet.cluster import find_clusters
from fedinet.db import Database
from fedinet.language import detect
from fedinet.models import Account

ME = "me@a.example"


@pytest.fixture
def path(tmp_path):
    return tmp_path / "t.db"


def store(path, follows, **profiles):
    """Store {user: followees}; everyone is discoverable unless `profiles` says otherwise."""
    db = Database(path)
    names = {*follows, *(t for targets in follows.values() for t in targets), *profiles}
    ids = {}
    for name in sorted(names):
        fields = {"discoverable": True, "url": f"https://a.example/@{name}"}
        account = Account(acct=f"{name}@a.example", **(fields | profiles.get(name, {})))
        ids[name] = db.upsert_account(account)
    with db.conn:
        db.conn.executemany(
            "INSERT INTO follows VALUES (?, ?, 0)",
            [(ids[s], ids[t]) for s, targets in follows.items() for t in targets],
        )
    db.close()


def run(path, *args, acct=ME):
    output = path.parent / "out" / "r.html"
    result = CliRunner().invoke(
        app, ["recommend", acct, "--db", str(path), "-o", str(output), *args]
    )
    page = output.read_text(encoding="utf-8") if output.exists() else ""
    return result, page


def payload(page):
    return json.loads(re.search(r'id="data">(.*?)</script>', page, re.S)[1])


def ranking(data, method):
    ranked = [n for n in data["nodes"] if n[method]]
    return [n["acct"].partition("@")[0] for n in sorted(ranked, key=lambda n: n[method])]


# "twin" shares my taste and likes "niche"; the crowd shares nothing with me and likes "star".
TASTES = {
    "me": ["x", "y"],
    "twin": ["x", "y", "niche"],
    "half": ["x", "other", "second"],
    **{f"fan{i}": ["star", "other"] for i in range(5)},
}


def test_methods_rank_by_taste_and_by_popularity(path):
    store(path, TASTES)
    result, page = run(path)
    assert result.exit_code == 0, result.output
    data = payload(page)
    assert ranking(data, "collaborative") == ["niche", "other", "second"]
    assert ranking(data, "popular")[:2] == ["other", "star"]


def test_never_recommends_followed_hidden_or_bot_accounts(path):
    store(
        path,
        TASTES | {"twin": ["x", "y", "me", "niche", "shy", "unknown", "robot"]},
        shy={"discoverable": False},
        unknown={"discoverable": None},
        robot={"bot": True},
    )
    data = payload(run(path)[1])
    for method in ("collaborative", "popular"):
        assert not {"me", "x", "y", "shy", "unknown", "robot"} & set(ranking(data, method))


def test_similar_people_are_named_only_with_consent(path):
    store(path, TASTES, twin={"discoverable": False})
    data = payload(run(path)[1])
    assert ranking(data, "collaborative")[0] == "niche"  # still counted
    assert [n["acct"] for n in data["nodes"] if n["kind"] == "similar"] == ["half@a.example"]
    assert "twin@" not in json.dumps(data)


def test_edges_connect_the_listed_nodes(path):
    store(path, TASTES)
    data = payload(run(path)[1])
    names = [n["acct"].partition("@")[0] for n in data["nodes"]]
    edges = {(names[s], names[t]) for s, t in data["edges"]}
    assert names[0] == "me"
    assert {("me", "x"), ("twin", "niche"), ("half", "x")} <= edges
    assert edges <= {(s, t) for s, targets in TASTES.items() for t in targets}


def test_limit(path):
    store(path, TASTES)
    data = payload(run(path, "--limit", "1")[1])
    assert ranking(data, "collaborative") == ["niche"]
    assert len(ranking(data, "popular")) == 1


def test_untrusted_profiles_cannot_inject_markup(path):
    attack = "</script><script>alert(1)</script>"
    store(
        path,
        TASTES,
        niche={
            "display_name": attack,
            "note": "<p>a &lt;b&gt;</p><p>c</p>",
            "url": "javascript:alert(1)",
            "uri": "https://a.example/niche",
            "followers_count": "?",
            "following_count": -397,
        },
    )
    page = run(path)[1]
    assert attack not in page
    node = next(n for n in payload(page)["nodes"] if n["acct"] == "niche@a.example")
    assert node["name"] == attack
    assert node["note"] == "a <b>\nc"
    assert node["url"] == "https://a.example/niche"
    assert node["followers"] is None and node["following"] is None


def test_counts_contradicted_by_observed_followers_are_unknown(path):
    zero = {"followers_count": 0, "following_count": 0}
    store(path, TASTES, star=zero, me=zero)
    nodes = {n["acct"].partition("@")[0]: n for n in payload(run(path)[1])["nodes"]}
    assert (nodes["star"]["followers"], nodes["star"]["following"]) == (None, None)
    assert (nodes["me"]["followers"], nodes["me"]["following"]) == (0, 0)


@pytest.mark.parametrize(
    ("name", "note", "expected"),
    [
        ("こてっと", "", "ja"),
        ("Kotet", "Software engineer。漢字とカナ", "ja"),
        ("하늘", "안녕하세요", "ko"),
        ("某人", "喜欢编程和音乐", "zh"),
        ("Ann", "I write software and take long walks with my two dogs.", "en"),
        ("Jan", "Ich wohne in Berlin und schreibe gerne über Fahrräder und Musik.", "de"),
        ("dev", "Rust, Go", None),
        ("dev", "https://example.com/a/very/long/link/that/says/nothing/at/all", None),
    ],
)
def test_detect_language(name, note, expected):
    assert detect(name, note) == expected


def test_clusters_are_groups_that_follow_each_other():
    groups = [range(1, 7), range(7, 12)]
    edges = [(a, b) for g in groups for a in g for b in g if a != b and (a, b) != (1, 2)]
    # 0 is not to be grouped, 6-7 is a lone bridge, 12 and 13 are too few to be a cluster.
    edges += [(0, n) for n in range(1, 14)] + [(6, 7), (12, 13)]
    found = find_clusters(range(1, 14), edges)
    assert [set(c) for c in found] == [set(g) for g in groups]
    assert found[0][0] == 3  # 1 and 2 are not mutual, so 3 is the best connected
    assert find_clusters(range(1, 4), []) == []


def test_report_carries_language_and_cluster(path):
    clique = ["p", "q", "r", "s", "t"]
    follows = {"me": clique} | {a: [b for b in clique if b != a] for a in clique}
    store(path, follows, p={"display_name": "ひらがな", "note": "<p>です</p>"})
    data = payload(run(path)[1])
    nodes = {n["acct"].partition("@")[0]: n for n in data["nodes"]}
    assert nodes["p"]["language"] == "ja" and nodes["q"]["language"] is None
    assert nodes["me"]["cluster"] is None
    assert {nodes[n]["cluster"] for n in clique} == {0}
    assert len(data["clusters"]) == 1 and len(data["clusters"][0]) == 3


def test_needs_a_stored_following_list(path):
    result, page = run(path)
    assert result.exit_code == 1 and "データベースがありません" in result.output
    store(path, TASTES)
    for acct in ("x@a.example", "nobody@a.example"):
        result, page = run(path, acct=acct)
        assert result.exit_code == 1 and "fedinet fetch" in result.output
        assert not page
