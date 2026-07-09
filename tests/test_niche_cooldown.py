"""tests/test_niche_cooldown.py
================================
Unit tests for the niche failure-history + cooldown system.

Covers:
- normalize_niche_key collapses case/punctuation/spacing variants.
- A niche that fails every threshold tier writes a niche_failures row.
- A candidate whose niche_key is on cooldown is filtered out BEFORE scoring
  (marketplace-signal scoring is never called for it).
- Advancing time past the cooldown window makes the niche eligible again.
- Duplicate failure inserts don't crash and don't create a second row.
- The 55/53/52 threshold ladder is unchanged (regression guard).

The DB is a real temporary sqlite file so multiple SessionLocal() calls (the
filter read and the failure write) share state. Network/LLM calls are mocked.
"""

import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import agents.niche_discovery_agent as nda
from agents.niche_discovery_agent import (
    handle_niche_discovery,
    NICHE_BASE_OPP_THRESHOLD,
    NICHE_ATTEMPT2_OFFSET,
    NICHE_ATTEMPT3_OFFSET,
)
from config import NICHE_FAILURE_COOLDOWN_DAYS
from models import Base, NicheFailure
from niche_utils import (
    normalize_niche_key,
    record_niche_failure,
    get_blocked_niche_keys,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_event(product_type="t-shirt"):
    evt = MagicMock()
    evt.task_id = 42
    evt.payload = json.dumps({"product_type": product_type})
    return evt


def _raw_candidate(name, query, prelim=8):
    return {
        "niche_name":   name,
        "query":        query,
        "angle":        "humor",
        "buyer_intent": f"buyers for {name}",
        "prelim_score": prelim,
    }


def _llm_response(candidates):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps(
            {"product_type": "t-shirt", "candidates": candidates}
        )}}]
    }
    return resp


def _make_ms():
    ms = MagicMock()
    ms.rank_proxy_value = 10.0
    ms.rank_proxy_label = "etsy_index"
    return ms


class _CooldownTestBase(unittest.TestCase):
    """Sets up a real temp-file sqlite DB and a SessionLocal bound to it."""

    def setUp(self):
        fd, self._db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.engine = create_engine(f"sqlite:///{self._db_path}")
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)

    def tearDown(self):
        self.engine.dispose()
        os.remove(self._db_path)

    def _run_discovery(self, raw_candidates, opp, published, capture_mock):
        """Run handle_niche_discovery with all network/LLM layers mocked.

        DB-facing SessionLocal points at the temp DB; the demand-signal inserts
        are stubbed so the test focuses on failure-history behaviour. capture is
        the marketplace-signal entry point used as a spy.
        """
        synth = {
            "opportunity_score": opp, "competition_score": 50,
            "confidence_score": 55, "bestseller_flag": 0,
            "price_estimate": 25, "risk_flags": [], "rationale": "r",
        }
        with ExitStack() as es:
            es.enter_context(patch("agents.niche_discovery_agent.requests.post",
                                   return_value=_llm_response(raw_candidates)))
            es.enter_context(patch("agents.niche_discovery_agent.capture_marketplace_signals",
                                   capture_mock))
            es.enter_context(patch("agents.niche_discovery_agent.build_evidence_summary",
                                   return_value="ev"))
            es.enter_context(patch("agents.niche_discovery_agent._call_synthesis_scorer",
                                   return_value=synth))
            es.enter_context(patch("agents.niche_discovery_agent._override_scores_with_real_data",
                                   side_effect=lambda s, ms: s))
            es.enter_context(patch("agents.niche_discovery_agent._insert_demand_signal",
                                   return_value=1))
            es.enter_context(patch("agents.niche_discovery_agent._insert_rank_snapshot"))
            es.enter_context(patch("agents.niche_discovery_agent.SessionLocal", self.Session))
            es.enter_context(patch("agents.niche_discovery_agent.publish_event",
                                   side_effect=lambda **kw: published.append(kw)))
            es.enter_context(patch("agents.niche_discovery_agent.time.sleep"))
            handle_niche_discovery(_make_event())


# ---------------------------------------------------------------------------
# 1. Normalizer
# ---------------------------------------------------------------------------

class TestNormalizeNicheKey(unittest.TestCase):

    def test_case_punctuation_spacing_collapse(self):
        a = normalize_niche_key("Funny Nurse Gift Shirt!!")
        b = normalize_niche_key("  funny   nurse-gift  shirt ")
        self.assertEqual(a, b)
        self.assertEqual(a, "funny nurse gift shirt")

    def test_distinct_phrasing_stays_distinct(self):
        a = normalize_niche_key("funny nurse gift shirt")
        b = normalize_niche_key("funny nurse life t-shirt")
        self.assertNotEqual(a, b)

    def test_empty_input(self):
        self.assertEqual(normalize_niche_key(""), "")
        self.assertEqual(normalize_niche_key(None), "")


# ---------------------------------------------------------------------------
# 2. Failing thresholds writes a niche_failures row
# ---------------------------------------------------------------------------

class TestFailureWrite(_CooldownTestBase):

    def test_all_fail_writes_failure_row(self):
        published = []
        capture = MagicMock(return_value=_make_ms())
        raw = [_raw_candidate("nurse", "funny nurse gift shirt", prelim=7)]
        # opp below the lowest tier (52) → no candidate selected
        self._run_discovery(raw, opp=30.0, published=published, capture_mock=capture)

        s = self.Session()
        try:
            rows = s.query(NicheFailure).all()
        finally:
            s.close()

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.product_type, "t-shirt")
        self.assertEqual(row.niche_key, "funny nurse gift shirt")
        self.assertEqual(row.failure_reason, "no_viable_niche_found")
        self.assertEqual(row.failure_score, 30.0)

    def test_selected_candidate_writes_no_failure(self):
        published = []
        capture = MagicMock(return_value=_make_ms())
        raw = [_raw_candidate("nurse", "funny nurse gift shirt", prelim=7)]
        # opp above base threshold → selected → no failure recorded
        self._run_discovery(raw, opp=80.0, published=published, capture_mock=capture)

        s = self.Session()
        try:
            rows = s.query(NicheFailure).all()
        finally:
            s.close()
        self.assertEqual(len(rows), 0)
        self.assertIn("niche.selected", [p["event_type"] for p in published])


# ---------------------------------------------------------------------------
# 3. Cooldown filters a re-run candidate before scoring
# ---------------------------------------------------------------------------

class TestCooldownFiltering(_CooldownTestBase):

    def _seed_failure(self, niche_key, product_type="t-shirt", created_at=None):
        s = self.Session()
        try:
            row = NicheFailure(
                product_type=product_type,
                niche_key=niche_key,
                failure_reason="no_viable_niche_found",
                failure_score=30.0,
            )
            if created_at is not None:
                row.created_at = created_at
            s.add(row)
            s.commit()
        finally:
            s.close()

    def test_recent_failure_filtered_before_scoring(self):
        """An equivalent candidate on cooldown is never scored."""
        self._seed_failure("funny nurse gift shirt")
        published = []
        capture = MagicMock(return_value=_make_ms())
        # Same niche but different case/punctuation → same niche_key.
        raw = [_raw_candidate("nurse", "Funny Nurse Gift Shirt!", prelim=9)]
        self._run_discovery(raw, opp=80.0, published=published, capture_mock=capture)

        # Scoring must not have been called for the blocked candidate.
        scored_queries = [c.args[0] for c in capture.call_args_list]
        self.assertNotIn("Funny Nurse Gift Shirt!", scored_queries)
        # All candidates blocked → clean stop, no selection.
        types = [p["event_type"] for p in published]
        self.assertIn("niche.rejected", types)
        self.assertNotIn("niche.selected", types)

    def test_all_blocked_payload_flags_history(self):
        self._seed_failure("funny nurse gift shirt")
        published = []
        capture = MagicMock(return_value=_make_ms())
        raw = [_raw_candidate("nurse", "funny nurse gift shirt", prelim=9)]
        self._run_discovery(raw, opp=80.0, published=published, capture_mock=capture)

        rejected = next(p for p in published if p["event_type"] == "niche.rejected")
        self.assertEqual(rejected["payload"]["reason"], "no_viable_niche_found")
        self.assertTrue(rejected["payload"].get("blocked_by_failure_history"))
        self.assertEqual(rejected["payload"]["cooldown_days"], NICHE_FAILURE_COOLDOWN_DAYS)
        capture.assert_not_called()

    def test_unblocked_candidate_still_scored(self):
        """A blocked candidate is dropped but an unrelated one is still scored."""
        self._seed_failure("funny nurse gift shirt")
        published = []
        capture = MagicMock(return_value=_make_ms())
        raw = [
            _raw_candidate("nurse", "funny nurse gift shirt", prelim=9),
            _raw_candidate("coffee", "funny coffee addiction tee", prelim=8),
        ]
        self._run_discovery(raw, opp=80.0, published=published, capture_mock=capture)

        scored_queries = [c.args[0] for c in capture.call_args_list]
        self.assertNotIn("funny nurse gift shirt", scored_queries)
        self.assertIn("funny coffee addiction tee", scored_queries)

    def test_expired_cooldown_makes_niche_eligible(self):
        """A backdated failure beyond the window no longer blocks the niche."""
        old = datetime.now(timezone.utc) - timedelta(days=NICHE_FAILURE_COOLDOWN_DAYS + 5)
        self._seed_failure("funny nurse gift shirt", created_at=old)
        published = []
        capture = MagicMock(return_value=_make_ms())
        raw = [_raw_candidate("nurse", "funny nurse gift shirt", prelim=9)]
        self._run_discovery(raw, opp=80.0, published=published, capture_mock=capture)

        scored_queries = [c.args[0] for c in capture.call_args_list]
        self.assertIn("funny nurse gift shirt", scored_queries)
        self.assertIn("niche.selected", [p["event_type"] for p in published])


# ---------------------------------------------------------------------------
# 4. Duplicate insert handling
# ---------------------------------------------------------------------------

class TestDuplicateFailureInsert(_CooldownTestBase):

    def test_duplicate_insert_no_crash_no_second_row(self):
        s = self.Session()
        try:
            first = record_niche_failure(s, "t-shirt", "funny nurse gift shirt",
                                         "no_viable_niche_found", 30.0)
            s.commit()
            second = record_niche_failure(s, "t-shirt", "funny nurse gift shirt",
                                          "no_viable_niche_found", 31.0)
            s.commit()
            self.assertTrue(first)
            self.assertFalse(second)
            rows = s.query(NicheFailure).filter_by(
                product_type="t-shirt", niche_key="funny nurse gift shirt",
                failure_reason="no_viable_niche_found",
            ).all()
            self.assertEqual(len(rows), 1)
        finally:
            s.close()

    def test_different_reason_creates_distinct_row(self):
        s = self.Session()
        try:
            record_niche_failure(s, "t-shirt", "funny nurse gift shirt",
                                 "no_viable_niche_found", 30.0)
            record_niche_failure(s, "t-shirt", "funny nurse gift shirt",
                                 "design_rejected", 30.0)
            s.commit()
            rows = s.query(NicheFailure).filter_by(niche_key="funny nurse gift shirt").all()
            self.assertEqual(len(rows), 2)
        finally:
            s.close()


# ---------------------------------------------------------------------------
# 5. get_blocked_niche_keys direct behaviour
# ---------------------------------------------------------------------------

class TestGetBlockedNicheKeys(_CooldownTestBase):

    def test_returns_only_matching_within_window(self):
        s = self.Session()
        try:
            s.add(NicheFailure(product_type="t-shirt", niche_key="a key",
                               failure_reason="no_viable_niche_found"))
            old = datetime.now(timezone.utc) - timedelta(days=NICHE_FAILURE_COOLDOWN_DAYS + 5)
            row_old = NicheFailure(product_type="t-shirt", niche_key="old key",
                                   failure_reason="no_viable_niche_found")
            row_old.created_at = old
            s.add(row_old)
            s.commit()
            blocked = get_blocked_niche_keys(
                s, "t-shirt", ["a key", "old key", "never seen"],
                NICHE_FAILURE_COOLDOWN_DAYS,
            )
        finally:
            s.close()
        self.assertIn("a key", blocked)
        self.assertNotIn("old key", blocked)
        self.assertNotIn("never seen", blocked)

    def test_product_type_scoping(self):
        s = self.Session()
        try:
            s.add(NicheFailure(product_type="mug", niche_key="shared key",
                               failure_reason="no_viable_niche_found"))
            s.commit()
            blocked = get_blocked_niche_keys(
                s, "t-shirt", ["shared key"], NICHE_FAILURE_COOLDOWN_DAYS,
            )
        finally:
            s.close()
        self.assertEqual(blocked, {})


# ---------------------------------------------------------------------------
# 6. Threshold ladder unchanged (regression)
# ---------------------------------------------------------------------------

class TestThresholdLadderUnchanged(unittest.TestCase):

    def test_ladder_is_55_53_52(self):
        self.assertEqual(NICHE_BASE_OPP_THRESHOLD, 55.0)
        self.assertEqual(NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT2_OFFSET, 53.0)
        self.assertEqual(NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT3_OFFSET, 52.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
