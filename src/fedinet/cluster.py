"""Group accounts that follow each other."""

from collections.abc import Iterable

import networkx as nx

MIN_SIZE = 4
MAX_CLUSTERS = 8  # as many as the report can tell apart by color and shape
ATTEMPTS = 10


def find_clusters(nodes: Iterable[int], edges: Iterable[tuple[int, int]]) -> list[list[int]]:
    """Largest cluster first, best connected member first. Loosely tied nodes are left out."""
    graph = nx.Graph()
    graph.add_nodes_from(nodes)
    for source, target in edges:
        if source in graph and target in graph:
            mutual = graph.has_edge(source, target)
            graph.add_edge(source, target, weight=2 if mutual else 1)
    if not graph.number_of_edges():
        return []
    # Louvain depends on the visiting order, so keep the best of several fixed ones.
    attempts = [
        nx.community.louvain_communities(graph, weight="weight", seed=seed)
        for seed in range(ATTEMPTS)
    ]
    found = max(attempts, key=lambda c: nx.community.modularity(graph, c, weight="weight"))
    found = sorted((c for c in found if len(c) >= MIN_SIZE), key=lambda c: (-len(c), min(c)))
    result = []
    for members in found[:MAX_CLUSTERS]:
        degree = dict(graph.subgraph(members).degree(weight="weight"))
        result.append(sorted(members, key=lambda n: (-degree[n], n)))
    return result
