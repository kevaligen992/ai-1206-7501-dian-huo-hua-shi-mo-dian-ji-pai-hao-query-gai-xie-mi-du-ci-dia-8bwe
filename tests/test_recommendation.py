"""Unit tests for post-gate recommendation judgement."""

import unittest
from types import SimpleNamespace

from graphite_elec_query.recommendation import (
    RECOMMEND,
    REJECT_ALL_BLOCKED,
    REJECT_AMBIGUOUS,
    REJECT_OOD,
    REJECT_SINGLE_WEAK,
    REJECT_WEAK_EVIDENCE,
    decide_recommendation,
)


def _branch(grade: str, score: float, relations: tuple[str, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(target_grade=grade, length_norm_score=score, relations=relations)


class TestRecommendationDecision(unittest.TestCase):
    def test_single_strong_survivor_recommended(self) -> None:
        decision = decide_recommendation(
            [_branch("POCO-EDM-3", 0.60, ("WORKSHOP_SLANG",))],
            ["POCO-EDM-3"],
        )
        self.assertEqual(decision.action, RECOMMEND)
        self.assertEqual(decision.recommended_grade, "POCO-EDM-3")

    def test_single_survivor_on_dirty_cross_tier_is_weak(self) -> None:
        decision = decide_recommendation(
            [_branch("ISO-63", 0.62, ("SHORT_CODE", "DIRTY_CROSS_TIER"))],
            ["ISO-63"],
        )
        self.assertEqual(decision.action, REJECT_SINGLE_WEAK)
        self.assertIsNone(decision.recommended_grade)
        self.assertIn("WEAK_EVIDENCE_RELATION", decision.reason_codes)

    def test_single_survivor_with_low_score_is_weak(self) -> None:
        decision = decide_recommendation(
            [_branch("TTK-4", 0.20, ("EQUIV_GRADE",))],
            ["TTK-4"],
        )
        self.assertEqual(decision.action, REJECT_SINGLE_WEAK)
        self.assertIn("LOW_LEADING_SCORE", decision.reason_codes)

    def test_single_survivor_without_any_branch_is_unevidenced(self) -> None:
        decision = decide_recommendation([], ["ISO-63"])
        self.assertEqual(decision.action, REJECT_SINGLE_WEAK)
        self.assertEqual(decision.reason_codes, ("NO_REWRITE_EVIDENCE",))

    def test_multiple_survivors_without_any_branch_are_weak(self) -> None:
        decision = decide_recommendation([], ["ISO-63", "TTK-4"])
        self.assertEqual(decision.action, REJECT_WEAK_EVIDENCE)
        self.assertEqual(decision.reason_codes, ("NO_REWRITE_EVIDENCE",))

    def test_all_blocked_wins_over_everything(self) -> None:
        decision = decide_recommendation(
            [_branch("G347", 0.80, ("WORKSHOP_SLANG",))],
            [],
            rejected_all_blocked=True,
            is_ood=False,
        )
        self.assertEqual(decision.action, REJECT_ALL_BLOCKED)
        self.assertEqual(decision.reason_codes, ("ALL_CANDIDATES_BLOCKED",))

    def test_no_candidate_found_is_all_blocked(self) -> None:
        decision = decide_recommendation([], [], rejected_all_blocked=False)
        # No surviving grade at all is still a refusal; the reason distinguishes
        # "everything we found was blocked" from "we found nothing".
        self.assertEqual(decision.action, REJECT_ALL_BLOCKED)
        self.assertEqual(decision.reason_codes, ("NO_ALLOWED_GRADE",))

    def test_ood_short_circuits(self) -> None:
        decision = decide_recommendation(
            [_branch("POCO-EDM-3", 0.70)],
            ["POCO-EDM-3"],
            is_ood=True,
        )
        self.assertEqual(decision.action, REJECT_OOD)
        self.assertIsNone(decision.recommended_grade)

    def test_two_survivors_with_clear_lead_recommended(self) -> None:
        decision = decide_recommendation(
            [_branch("TTK-4", 0.61, ("EQUIV_GRADE",)), _branch("ISO-63", 0.39, ("FINE_SUB",))],
            ["TTK-4", "ISO-63"],
        )
        self.assertEqual(decision.action, RECOMMEND)
        self.assertEqual(decision.recommended_grade, "TTK-4")
        self.assertAlmostEqual(decision.margin, 0.22, places=6)

    def test_two_survivors_within_margin_are_ambiguous(self) -> None:
        decision = decide_recommendation(
            [_branch("A", 0.55), _branch("B", 0.50)],
            ["A", "B"],
        )
        self.assertEqual(decision.action, REJECT_AMBIGUOUS)
        self.assertIn("INSUFFICIENT_MARGIN", decision.reason_codes)

    def test_blocked_branches_never_count_as_evidence(self) -> None:
        # G347 has the highest score but is blocked; it must not influence the margin.
        decision = decide_recommendation(
            [
                _branch("G347", 0.90, ("WORKSHOP_SLANG",)),
                _branch("POCO-EDM-3", 0.60),
            ],
            ["POCO-EDM-3"],
        )
        self.assertEqual(decision.action, RECOMMEND)
        self.assertEqual(decision.recommended_grade, "POCO-EDM-3")
        self.assertIsNone(decision.margin)


if __name__ == "__main__":
    unittest.main()
