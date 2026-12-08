"""Integration tests for mirror-EDM recommendations, idempotent retries, and edition races."""

import tempfile
import threading
import unittest
from pathlib import Path

from graphite_elec_query.edm_rewrite_ledger import (
    EditionSupersededError,
    IdempotencyKeyConflictError,
)
from graphite_elec_query.pipeline import GraphiteQueryPipeline

CLASS_MIRROR = "MIRROR_EDM"
CLASS_FINE = "FINE_FINISHING"


class TestRecommendationFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "reco_vault.sqlite"
        self.pipeline = GraphiteQueryPipeline(db_path=self.db_path)

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmpdir.cleanup()

    def test_mirror_query_recommends_filtered_top_grade(self) -> None:
        res = self.pipeline.rewrite_query("波科3号 3um 1.81g/cm3", process_mode=CLASS_MIRROR)
        self.assertEqual(res["recommendation"]["action"], "RECOMMEND")
        self.assertEqual(res["recommendation"]["recommended_grade"], "POCO-EDM-3")

    def test_all_blocked_query_refuses_with_reasons(self) -> None:
        res = self.pipeline.rewrite_query("粗晶开粗料 18um", process_mode=CLASS_MIRROR)
        self.assertEqual(res["compat_gate"]["allowed_grades"], [])
        self.assertEqual(res["recommendation"]["action"], "REJECT_ALL_BLOCKED")
        self.assertIsNone(res["recommendation"]["recommended_grade"])
        self.assertIn("ALL_CANDIDATES_BLOCKED", res["recommendation"]["reason_codes"])
        self.assertEqual(res["calibration"]["action"], "BLOCKED_OR_EMPTY_CANDIDATES")

    def test_unknown_query_with_no_candidate_refuses(self) -> None:
        res = self.pipeline.rewrite_query("铜钨合金钨钢坯料", process_mode=CLASS_MIRROR)
        self.assertEqual(res["recommendation"]["action"], "REJECT_ALL_BLOCKED")
        self.assertEqual(res["recommendation"]["reason_codes"], ["NO_ALLOWED_GRADE"])

    def test_single_survivor_without_rewrite_evidence_is_refused(self) -> None:
        # The query text never names ISO-63; the only allowed grade is fed by an
        # unrelated explicit logit, so there is no branch tying it to the query.
        res = self.pipeline.rewrite_query(
            "未知牌号XYZ",
            process_mode=CLASS_MIRROR,
            raw_logits={"ISO-63": 7.0},
        )
        self.assertEqual(res["compat_gate"]["allowed_grades"], ["ISO-63"])
        self.assertEqual(res["recommendation"]["action"], "REJECT_SINGLE_WEAK")
        self.assertIn("NO_REWRITE_EVIDENCE", res["recommendation"]["reason_codes"])

    def test_thin_single_survivor_is_refused(self) -> None:
        # Two grades are supplied but the query names neither, so both have zero
        # rewrite evidence. The "single weak" refusal must trigger for the loan
        # survivor rather than promising a grade the query never supported.
        res = self.pipeline.rewrite_query(
            "未知牌号XYZ",
            process_mode=CLASS_MIRROR,
            raw_logits={"TTK-4": 6.0, "ISO-63": 5.9},
        )
        self.assertEqual(res["calibration"]["action"], "ACCEPT_CALIBRATED")
        self.assertEqual(res["recommendation"]["action"], "REJECT_WEAK_EVIDENCE")
        self.assertIn("NO_REWRITE_EVIDENCE", res["recommendation"]["reason_codes"])

    def test_blocked_high_logit_does_not_promote_unrelated_compliant_grade(self) -> None:
        # G347 (coarse) has a very high logit; ISO-63 has a modest one. Because
        # blocked grades are excluded from the denominator, ISO-63's calibrated
        # probability is 1.0, but the recommendation must still judge ISO-63 on
        # its *rewrite* evidence, not on G347's shadow.
        res = self.pipeline.rewrite_query(
            "东洋TTK4",
            process_mode=CLASS_FINE,
            raw_logits={"TTK-4": 2.0, "G347": 9.0, "HK-6": 1.5},
        )
        self.assertIn("G347", res["blocked_logit_grades"])
        self.assertEqual(res["recommendation"]["recommended_grade"], "TTK-4")
        self.assertEqual(res["recommendation"]["action"], "RECOMMEND")


class TestIdempotentRewrite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "idem_vault.sqlite"
        self.pipeline = GraphiteQueryPipeline(db_path=self.db_path)

    def tearDown(self) -> None:
        self.pipeline.close()
        self.tmpdir.cleanup()

    def _receipt_count(self) -> int:
        receipts, _ = self.pipeline.ledger.list_receipts(limit=500)
        return len(receipts)

    def test_retry_replays_identical_body_and_one_receipt(self) -> None:
        first = self.pipeline.rewrite_query("波科3号 3um", query_id="q-idem-1")
        second = self.pipeline.rewrite_query("波科3号 3um", query_id="q-idem-1")

        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(first["recommendation"], second["recommendation"])
        self.assertEqual(first["ledger_receipt"]["entry_hash"], second["ledger_receipt"]["entry_hash"])
        self.assertEqual(first["ledger_receipt"]["seq_no"], second["ledger_receipt"]["seq_no"])
        self.assertEqual(self._receipt_count(), 1)

        # Strip the replay marker and the bodies must be byte-for-byte equal.
        first_body = {k: v for k, v in first.items() if k != "replayed"}
        second_body = {k: v for k, v in second.items() if k != "replayed"}
        self.assertEqual(first_body, second_body)

    def test_concurrent_retries_share_one_receipt_and_decision(self) -> None:
        outcomes: list[dict[str, object]] = []
        lock = threading.Lock()

        def worker() -> None:
            res = self.pipeline.rewrite_query("东洋TTK4", query_id="q-idem-concurrent")
            with lock:
                outcomes.append(res)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(outcomes), 4)
        hashes = {o["ledger_receipt"]["entry_hash"] for o in outcomes}
        self.assertEqual(len(hashes), 1)
        self.assertEqual(self._receipt_count(), 1)
        actions = {o["recommendation"]["action"] for o in outcomes}
        self.assertEqual(actions, {"RECOMMEND"})
        self.assertEqual(sum(1 for o in outcomes if not o["replayed"]), 1)

    def test_same_key_different_payload_is_rejected(self) -> None:
        self.pipeline.rewrite_query("波科3号 3um", query_id="q-idem-2")
        with self.assertRaises(IdempotencyKeyConflictError) as ctx:
            self.pipeline.rewrite_query("ISO63", query_id="q-idem-2")
        self.assertEqual(ctx.exception.code, "ERR_IDEMPOTENCY_KEY_CONFLICT")
        self.assertEqual(self._receipt_count(), 1)

    def test_anonymous_queries_are_not_tracked(self) -> None:
        self.pipeline.rewrite_query("波科3号 3um")
        self.pipeline.rewrite_query("波科3号 3um")
        self.assertEqual(self._receipt_count(), 2)


class TestEditionRace(unittest.TestCase):
    def setUp(self) -> None:
        self.pipeline = GraphiteQueryPipeline()

    def tearDown(self) -> None:
        self.pipeline.close()

    def test_edition_rotated_before_commit_blocks_stale_receipt(self) -> None:
        original = self.pipeline.ledger._assert_edition_still_routable_in_tx
        fired = {"once": False}

        def race_then_guard(conn, edition_id, config_hash, routing_key):
            if not fired["once"]:
                fired["once"] = True
                # Another writer completes a publish in the instant between our
                # routing decision and the ledger's BEGIN IMMEDIATE.
                conn.execute(
                    "INSERT OR REPLACE INTO dictionary_editions "
                    "(edition_id, version_seq, config_hash, effective_start_utc, "
                    "effective_end_utc, payload_json, status, created_at_utc) "
                    "VALUES ('ed-rotated', 2, 'hash-rotated', '2026-12-01T00:00:00Z', "
                    "'2027-06-01T00:00:00Z', '{}', 'ACTIVE', 'now')"
                )
                conn.execute(
                    "UPDATE active_edition_state SET active_edition_id='ed-rotated', "
                    "version_seq=2, config_hash='hash-rotated' WHERE singleton_id=1"
                )
            return original(conn, edition_id, config_hash, routing_key)

        self.pipeline.ledger._assert_edition_still_routable_in_tx = race_then_guard
        with self.assertRaises(EditionSupersededError) as ctx:
            self.pipeline.rewrite_query("波科3号 3um", query_id="q-race-1")
        self.assertEqual(ctx.exception.code, "ERR_EDITION_SUPERSEDED")
        receipts, _ = self.pipeline.ledger.list_receipts(limit=500)
        self.assertEqual(len(receipts), 0)

    def test_canary_shrink_before_commit_blocks_stale_route(self) -> None:
        # Route a key into a canary edition, then shrink the canary to 0 while
        # the request is still being judged.
        self.pipeline.vault.publish_edition(
            edition_id="ed-canary-race",
            expected_version=1,
            grades=[
                {
                    "grade_code": "ISO-63",
                    "grain_size_um": 3.5,
                    "bulk_density_g_cm3": 1.82,
                    "resistivity_uohm_m": 15.0,
                    "shore_hsd": 78.0,
                    "priority": 98,
                }
            ],
            alias_edges=[{"source": "ISO63", "target": "ISO-63", "weight": 0.95}],
            effective_start_utc="2026-12-15T00:00:00Z",
            effective_end_utc="2027-07-01T00:00:00Z",
            activate=False,
        )
        self.pipeline.vault.set_canary(
            canary_edition_id="ed-canary-race",
            canary_percent=100,
            expected_version=1,
        )
        # canary_percent=100 -> every key routes to the canary for now
        before = self.pipeline.vault.route_request("mirror-operator")
        self.assertEqual(before.route_lane, "CANARY")

        original = self.pipeline.ledger._assert_edition_still_routable_in_tx
        fired = {"once": False}

        def shrink_then_guard(conn, edition_id, config_hash, routing_key):
            if not fired["once"]:
                fired["once"] = True
                conn.execute(
                    "UPDATE active_edition_state SET canary_edition_id=NULL, "
                    "canary_percent=0 WHERE singleton_id=1"
                )
            return original(conn, edition_id, config_hash, routing_key)

        self.pipeline.ledger._assert_edition_still_routable_in_tx = shrink_then_guard
        with self.assertRaises(EditionSupersededError) as ctx:
            self.pipeline.rewrite_query("ISO63", query_id="q-race-2", routing_key="mirror-operator")
        self.assertEqual(ctx.exception.code, "ERR_EDITION_SUPERSEDED")
        receipts, _ = self.pipeline.ledger.list_receipts(limit=500)
        self.assertEqual(len(receipts), 0)


if __name__ == "__main__":
    unittest.main()
