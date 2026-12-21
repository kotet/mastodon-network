"""Whom to follow next, computed from the stored follow graph."""

import sqlite3
from dataclasses import dataclass
from itertools import chain

import numpy as np
from scipy import sparse

NEIGHBORS = 100


class NoFollows(Exception):
    """The seed has no stored follows to base recommendations on."""


@dataclass(slots=True)
class Recommendations:
    seed: int
    follows: sparse.csr_array  # follows[source, target] == 1, indexed by account id
    following: np.ndarray
    neighbors: np.ndarray  # accounts with the most similar follows, best first
    collaborative: np.ndarray  # account ids, best first
    popular: np.ndarray


def load_follows(conn: sqlite3.Connection) -> sparse.csr_array:
    cursor = conn.cursor()
    cursor.row_factory = None
    rows = cursor.execute("SELECT source_id, target_id FROM follows WHERE source_id <> target_id")
    edges = np.fromiter(chain.from_iterable(rows), np.int64).reshape(-1, 2)
    size = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM accounts").fetchone()[0]
    return sparse.csr_array(
        (np.ones(len(edges), np.float32), (edges[:, 0], edges[:, 1])), shape=(size, size)
    )


def similarities(follows: sparse.csr_array, seed: int) -> np.ndarray:
    """Cosine similarity of everyone's follows to the seed's.

    Sharing an obscure followee says more than sharing a celebrity, hence the IDF weights.
    """
    followers = follows.sum(axis=0)
    idf = np.log1p(follows.nnz / (1 + followers)).astype(np.float32)
    weighted = follows @ sparse.diags_array(idf)
    norms = np.sqrt(weighted.multiply(weighted).sum(axis=1))
    overlap = weighted @ weighted[[seed]].toarray().ravel()
    result = np.divide(
        overlap, norms * norms[seed], out=np.zeros(len(norms), np.float64), where=norms > 0
    )
    result[seed] = 0
    return result


def best(scores: np.ndarray, limit: int) -> np.ndarray:
    """Indices of the highest positive scores; ties go to the lower id."""
    order = np.argsort(-scores, kind="stable")[:limit]
    return order[scores[order] > 0]


def recommend(conn: sqlite3.Connection, seed: int, limit: int) -> Recommendations:
    follows = load_follows(conn)
    following = follows[[seed]].indices
    if not len(following):
        raise NoFollows

    allowed = np.zeros(follows.shape[0], bool)
    # Same rule as Mastodon's own suggestions: only people who opted in to being discovered.
    allowed[
        [
            row[0]
            for row in conn.execute(
                "SELECT id FROM accounts WHERE discoverable = 1 AND COALESCE(bot, 0) = 0"
            )
        ]
    ] = True
    allowed[following] = False
    allowed[seed] = False

    similarity = similarities(follows, seed)
    neighbors = best(similarity, NEIGHBORS)
    collaborative = similarity[neighbors] @ follows[neighbors]
    popular = follows.sum(axis=0)
    return Recommendations(
        seed=seed,
        follows=follows,
        following=following,
        neighbors=neighbors,
        collaborative=best(np.where(allowed, collaborative, 0), limit),
        popular=best(np.where(allowed, popular, 0), limit),
    )
