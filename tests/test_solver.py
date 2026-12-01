"""Unit tests for the pure re-assignment solver.

Each test builds a complete batch snapshot (every manuscript starts with two
active orders except the slots under test), so "replacements" only reflect
the voided slots rather than pre-existing deficits.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.solver import Assignment, Reviewer, SolverInput, solve  # noqa: E402

QUOTAS = {"R1": 3, "R2": 2, "R3": 3, "R4": 3}
NEEDED = {m: 2 for m in ("M1", "M2", "M3", "M4", "M5")}

# Seed batch minus ORD-001 (the R1->M1 order assumed voided by the recusal).
SEED_MINUS_ORD001 = [
    Assignment("ORD-002", "M1", "R2", "claimed"),
    Assignment("ORD-003", "M2", "R1", "claimed"),
    Assignment("ORD-004", "M2", "R3", "pending"),
    Assignment("ORD-005", "M3", "R2", "pending"),
    Assignment("ORD-006", "M3", "R4", "pending"),
    Assignment("ORD-007", "M4", "R3", "pending"),
    Assignment("ORD-008", "M4", "R4", "pending"),
    Assignment("ORD-009", "M5", "R1", "pending"),
    Assignment("ORD-010", "M5", "R3", "pending"),
]


def make_input(assignments, quotas=QUOTAS, forbidden=None, needed=NEEDED):
    reviewers = [Reviewer(id=r, quota=q) for r, q in sorted(quotas.items())]
    return SolverInput(
        reviews_needed=dict(needed),
        reviewers=reviewers,
        forbidden=set(forbidden or []),
        assignments=assignments,
    )


class SolverTests(unittest.TestCase):
    def test_recusal_void_creates_one_replacement(self):
        data = make_input(SEED_MINUS_ORD001, forbidden=[("R1", "M1")])
        result = solve(data)
        self.assertEqual(result.shortages, {})
        self.assertEqual(len(result.replacements), 1)
        rep = result.replacements[0]
        self.assertEqual(rep.manuscript_id, "M1")
        self.assertNotEqual(rep.reviewer_id, "R1")  # forbidden pair respected
        # every surviving order, claimed/submitted or pending, is retained
        self.assertEqual(set(result.kept_order_nos),
                         {a.order_no for a in SEED_MINUS_ORD001})
        self.assertEqual(result.active_before, 9)
        self.assertEqual(result.active_after, 10)

    def test_never_reuses_reviewer_already_on_manuscript(self):
        data = make_input(SEED_MINUS_ORD001, forbidden=[("R1", "M1")])
        result = solve(data)
        self.assertEqual(result.replacements[0].manuscript_id, "M1")
        self.assertNotEqual(result.replacements[0].reviewer_id, "R2")  # already on M1

    def test_respects_quota(self):
        # R3 already holds 4 active orders against a quota of 4 -> no capacity;
        # the other three reviewers are forbidden on M1's open slot.
        assignments = [
            Assignment("ORD-010", "M5", "R3", "claimed"),
            Assignment("ORD-011", "M5", "R3", "submitted"),
            Assignment("ORD-007", "M4", "R3", "pending"),
            Assignment("ORD-004", "M2", "R3", "pending"),
            Assignment("ORD-002", "M1", "R2", "claimed"),
            Assignment("ORD-003", "M2", "R1", "claimed"),
            Assignment("ORD-005", "M3", "R2", "pending"),
            Assignment("ORD-006", "M3", "R4", "pending"),
            Assignment("ORD-008", "M4", "R4", "pending"),
            Assignment("ORD-009", "M5", "R1", "pending"),
        ]
        data = make_input(assignments,
                          quotas={**QUOTAS, "R3": 4},
                          forbidden=[("R1", "M1"), ("R2", "M1"), ("R4", "M1")])
        result = solve(data)
        self.assertEqual(result.shortages, {"M1": 1})
        self.assertEqual(result.replacements, [])

    def test_shortage_reported_per_manuscript(self):
        assignments = [Assignment("ORD-002", "M1", "R2", "claimed")]
        data = make_input(assignments,
                          quotas={"R2": 2},
                          forbidden=[("R2", "M1")],
                          needed={"M1": 2})
        result = solve(data)
        self.assertEqual(result.shortages, {"M1": 1})

    def test_pending_originals_are_retained_even_when_tight(self):
        # R3 is the only reviewer eligible for M1's open slot, but R3's quota
        # (2) is fully used — partly by the *pending* ORD-004.  The solver must
        # keep ORD-004 and report M1 short rather than reshuffle pending orders.
        assignments = [
            Assignment("ORD-002", "M1", "R2", "claimed"),
            Assignment("ORD-003", "M2", "R1", "claimed"),
            Assignment("ORD-004", "M2", "R3", "pending"),
            Assignment("ORD-005", "M3", "R2", "pending"),
            Assignment("ORD-006", "M3", "R4", "pending"),
            Assignment("ORD-007", "M4", "R3", "pending"),
            Assignment("ORD-008", "M4", "R4", "pending"),
            Assignment("ORD-009", "M5", "R1", "pending"),
            Assignment("ORD-010", "M5", "R4", "pending"),
        ]
        data = make_input(
            assignments,
            quotas={**QUOTAS, "R3": 2},
            forbidden=[("R1", "M1"), ("R4", "M1")],
        )
        result = solve(data)
        self.assertIn("ORD-004", result.kept_order_nos)
        self.assertEqual(result.shortages, {"M1": 1})

    def test_forbidden_pair_never_assigned(self):
        data = make_input(
            SEED_MINUS_ORD001,
            forbidden=[("R1", "M1"), ("R3", "M1"), ("R4", "M1"), ("R2", "M1")],
        )
        result = solve(data)
        self.assertEqual(result.shortages, {"M1": 1})
        self.assertEqual(result.replacements, [])

    def test_two_voided_slots_are_both_filled(self):
        # Both original orders for M1 are gone; two distinct reviewers needed.
        assignments = [a for a in SEED_MINUS_ORD001 if a.order_no != "ORD-002"]
        data = make_input(assignments,
                          quotas={"R1": 3, "R2": 2, "R3": 4, "R4": 4},
                          forbidden=[("R1", "M1"), ("R2", "M1")])
        result = solve(data)
        self.assertEqual(result.shortages, {})
        pairs = {(r.manuscript_id, r.reviewer_id) for r in result.replacements}
        self.assertEqual(pairs, {("M1", "R3"), ("M1", "R4")})

    def test_snapshot_does_not_see_voided_orders(self):
        # void orders are simply ignored
        assignments = SEED_MINUS_ORD001 + [Assignment("ORD-001", "M1", "R1", "void")]
        data = make_input(assignments, forbidden=[("R1", "M1")])
        result = solve(data)
        self.assertEqual(len(result.replacements), 1)
        self.assertNotIn("ORD-001", result.kept_order_nos)


if __name__ == "__main__":
    unittest.main(verbosity=2)
