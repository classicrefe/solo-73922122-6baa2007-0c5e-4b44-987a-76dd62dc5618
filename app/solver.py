"""Pure re-assignment solver (no I/O, unit-test friendly).

Lexicographic objectives
------------------------
1. Minimise the total number of missing review slots across the batch
   (maximise active orders).
2. Among all such optimal fillings, keep as many *unclaimed original
   dispatches* (status = pending) as possible.

Why "keep every pending original + max-flow the rest" is optimal
----------------------------------------------------------------
A pending original order uses one unit of one reviewer's quota.  Dropping it
frees at most one quota unit, which can create at most one replacement slot,
so dropping a pending order can never *raise* the total number of active
orders: fill(keep) >= fill(drop).  Keeping all of them therefore never hurts
objective 1, and it trivially maximises objective 2 (the count of retained
pending originals).  The remaining deficits are then filled with a maximum
flow (source -> manuscripts -> reviewers -> sink), which maximises the total
filled slots under quota, conflict and no-duplicate-reviewer constraints.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple


@dataclass
class Assignment:
    order_no: str
    manuscript_id: str
    reviewer_id: str
    status: str  # pending | claimed | submitted | void


@dataclass
class Reviewer:
    id: str
    quota: int


@dataclass
class SolverInput:
    reviews_needed: Dict[str, int]
    reviewers: List[Reviewer]
    forbidden: Set[Tuple[str, str]]
    assignments: List[Assignment]


@dataclass
class Replacement:
    manuscript_id: str
    reviewer_id: str


@dataclass
class SolverResult:
    kept_order_nos: List[str] = field(default_factory=list)
    replacements: List[Replacement] = field(default_factory=list)
    # manuscript -> number of review slots still missing after solving
    shortages: Dict[str, int] = field(default_factory=dict)
    active_before: int = 0
    active_after: int = 0


ACTIVE_STATUSES = ("pending", "claimed", "submitted")


def _edmonds_karp(cap: List[List[int]], s: int, t: int) -> Tuple[int, List[List[int]]]:
    """Max flow on a small graph; returns (flow_value, residual_matrix)."""
    n = len(cap)
    residual = [row[:] for row in cap]
    flow = 0
    while True:
        parent = [-1] * n
        parent[s] = s
        q = deque([s])
        while q and parent[t] == -1:
            u = q.popleft()
            for v in range(n):
                if parent[v] == -1 and residual[u][v] > 0:
                    parent[v] = u
                    q.append(v)
        if parent[t] == -1:
            break
        # bottleneck along the augmenting path
        bottleneck = 10**9
        v = t
        while v != s:
            u = parent[v]
            bottleneck = min(bottleneck, residual[u][v])
            v = u
        v = t
        while v != s:
            u = parent[v]
            residual[u][v] -= bottleneck
            residual[v][u] += bottleneck
            v = u
        flow += bottleneck
    return flow, residual


def solve(data: SolverInput) -> SolverResult:
    manuscripts = list(data.reviews_needed.keys())
    reviewer_ids = [r.id for r in data.reviewers]
    quota = {r.id: r.quota for r in data.reviewers}

    active = [a for a in data.assignments if a.status in ACTIVE_STATUSES]
    kept = [a for a in active if a.status in ("claimed", "submitted")]
    flexible = [a for a in active if a.status == "pending"]

    # objective 2: retain every unclaimed original order
    kept_order_nos = [a.order_no for a in flexible] + [a.order_no for a in kept]

    # pairs already covered by an active order -> cannot be dispatched again
    covered_pairs: Set[Tuple[str, str]] = {
        (a.manuscript_id, a.reviewer_id) for a in active
    }
    # quota already consumed by claimed/submitted orders
    used_quota: Dict[str, int] = {r: 0 for r in reviewer_ids}
    for a in kept:
        used_quota[a.reviewer_id] = used_quota.get(a.reviewer_id, 0) + 1
    # retained pending orders keep consuming their reviewer's quota too
    for a in flexible:
        used_quota[a.reviewer_id] = used_quota.get(a.reviewer_id, 0) + 1

    active_count: Dict[str, int] = {m: 0 for m in manuscripts}
    for a in active:
        active_count[a.manuscript_id] = active_count.get(a.manuscript_id, 0) + 1
    deficit = {
        m: max(0, data.reviews_needed[m] - active_count.get(m, 0))
        for m in manuscripts
    }

    # ---- max flow: source -> manuscripts -> reviewers -> sink -------------
    m_index = {m: i for i, m in enumerate(manuscripts)}
    r_offset = len(manuscripts)
    source = len(manuscripts) + len(reviewer_ids)
    sink = source + 1
    n = sink + 1
    cap = [[0] * n for _ in range(n)]
    for m, d in deficit.items():
        cap[source][m_index[m]] = d
    for j, r in enumerate(reviewer_ids):
        cap[r_offset + j][sink] = max(0, quota.get(r, 0) - used_quota.get(r, 0))
    allowed_edges: List[Tuple[int, int, str, str]] = []
    for m in manuscripts:
        for r in reviewer_ids:
            if (r, m) in data.forbidden or (m, r) in covered_pairs:
                continue
            u, v = m_index[m], r_offset + reviewer_ids.index(r)
            cap[u][v] = 1
            allowed_edges.append((u, v, m, r))

    _, residual = _edmonds_karp(cap, source, sink)

    replacements: List[Replacement] = []
    filled: Dict[str, int] = {m: 0 for m in manuscripts}
    for u, v, m, r in allowed_edges:
        if residual[u][v] == 0 and cap[u][v] == 1:  # edge carries one unit
            replacements.append(Replacement(manuscript_id=m, reviewer_id=r))
            filled[m] += 1

    shortages = {
        m: max(0, deficit[m] - filled.get(m, 0))
        for m in manuscripts
        if deficit[m] - filled.get(m, 0) > 0
    }

    active_after = len(active) + len(replacements)
    return SolverResult(
        kept_order_nos=sorted(kept_order_nos),
        replacements=sorted(replacements, key=lambda x: (x.manuscript_id, x.reviewer_id)),
        shortages=shortages,
        active_before=len(active),
        active_after=active_after,
    )
