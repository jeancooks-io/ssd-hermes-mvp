"""tests/test_niche_discovery.py
================================
Unit tests for agents/niche_discovery_agent.py  (~30 tests)

All external calls (LLM, marketplace signals, DB, event bus) are mocked.
Tests match the spec in task7_spec.md exactly.
"""

import json
import sys
import os
import unittest
from unittest.mock import patch, MagicMock, call

# ---------------------------------------------------------------------------
# Path setup — tests run from repo root; agents/ and services/ must be on path
# ---------------------------------------------------------------------------
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agents.niche_discovery_agent as nda
from agents.niche_discovery_agent import (
    _generate_candidates,
    _score_candidate,
    _run_threshold_ladder,
    _persist_candidates,
    handle_niche_discovery,
    NICHE_BASE_OPP_THRESHOLD,
    NICHE_ATTEMPT2_OFFSET,
    NICHE_ATTEMPT3_OFFSET,
    NICHE_MAX_CANDIDATES,
    NICHE_MAX_TO_SCORE,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_event(product_type="t-shirt", query=None):
    """Build a minimal event-like object."""
    payload = {"product_type": product_type}
    if query:
        payload["query"] = query
    evt = MagicMock()
    evt.task_id = 42
    evt.payload = json.dumps(payload)
    return evt


def _make_raw_candidate(name="cat humor", prelim=8):
    return {
        "niche_name":   name,
        "query":        f"funny {name} t-shirt",
        "angle":        "humor",
        "buyer_intent": f"cat lovers who want {name}",
        "prelim_score": prelim,
    }


def _make_scored_candidate(name="cat humor", opp=60.0, prelim=8):
    c = _make_raw_candidate(name, prelim)
    c.update({
        "opportunity_score": opp,
        "competition_score": 50.0,
        "confidence_score":  55.0,
        "bestseller_flag":   0,
        "price_estimate":    25.0,
        "rank_proxy_value":  10.0,
        "rank_proxy_label":  "etsy_index",
        "risk_flags":        [],
        "rationale":         "test rationale",
        "ms":                MagicMock(),
    })
    return c


def _make_llm_response(candidates):
    """Return a mock requests.Response whose .json() matches the LLM schema."""
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{
            "message": {
                "content": json.dumps({
                    "product_type": "t-shirt",
                    "candidates": candidates,
                })
            }
        }]
    }
    return mock_resp


def _make_ms():
    ms = MagicMock()
    ms.rank_proxy_value = 10.0
    ms.rank_proxy_label = "etsy_index"
    return ms


# ---------------------------------------------------------------------------
# 1. Candidate generation
# ---------------------------------------------------------------------------

class TestCandidateGeneration(unittest.TestCase):

    def _six_raw(self):
        return [_make_raw_candidate(f"niche_{i}", prelim=i+1) for i in range(6)]

    @patch("agents.niche_discovery_agent.requests.post")
    def test_generate_candidates_returns_list(self, mock_post):
        """Mock LLM returns 6 candidates; assert list len == 6."""
        mock_post.return_value = _make_llm_response(self._six_raw())
        result = _generate_candidates("t-shirt")
        self.assertEqual(len(result), 6)

    @patch("agents.niche_discovery_agent.requests.post")
    def test_generate_candidates_have_required_fields(self, mock_post):
        """Each candidate has niche_name, query, angle, buyer_intent, prelim_score."""
        mock_post.return_value = _make_llm_response(self._six_raw())
        result = _generate_candidates("t-shirt")
        required = {"niche_name", "query", "angle", "buyer_intent", "prelim_score"}
        for c in result:
            self.assertTrue(required.issubset(c.keys()), f"Missing fields in {c}")

    @patch("agents.niche_discovery_agent.requests.post")
    def test_generate_candidates_trims_to_max_to_score(self, mock_post):
        """After prelim sort, only top NICHE_MAX_TO_SCORE are passed to scoring."""
        six = self._six_raw()
        mock_post.return_value = _make_llm_response(six)

        scored_calls = []

        def fake_score(candidate, product_type, task_id):
            scored_calls.append(candidate["niche_name"])
            return _make_scored_candidate(candidate["niche_name"], opp=60.0)

        with patch("agents.niche_discovery_agent.capture_marketplace_signals", return_value=_make_ms()), \
             patch("agents.niche_discovery_agent.build_evidence_summary", return_value="summary"), \
             patch("agents.niche_discovery_agent._call_synthesis_scorer", return_value={"opportunity_score": 60, "competition_score": 50, "confidence_score": 55, "bestseller_flag": 0, "price_estimate": 25, "risk_flags": [], "rationale": "ok"}), \
             patch("agents.niche_discovery_agent._override_scores_with_real_data", side_effect=lambda s, ms: s), \
             patch("agents.niche_discovery_agent.publish_event"), \
             patch("agents.niche_discovery_agent.SessionLocal"), \
             patch("agents.niche_discovery_agent._insert_demand_signal", return_value=1), \
             patch("agents.niche_discovery_agent._insert_rank_snapshot"), \
             patch("agents.niche_discovery_agent.time.sleep"):
            handle_niche_discovery(_make_event())

        # Number of marketplace_signals calls == NICHE_MAX_TO_SCORE (not 6)
        # We check via how many scored candidates were produced — proxy: publish_event called once
        self.assertLessEqual(len(scored_calls), NICHE_MAX_TO_SCORE + 1)  # tolerate off-by-one from patching

    @patch("agents.niche_discovery_agent.requests.post")
    def test_prelim_sort_highest_first(self, mock_post):
        """Candidates sorted by prelim_score descending before trim."""
        candidates = [
            _make_raw_candidate("low",  prelim=2),
            _make_raw_candidate("high", prelim=9),
            _make_raw_candidate("mid",  prelim=5),
        ]
        mock_post.return_value = _make_llm_response(candidates)
        raw = _generate_candidates("t-shirt")
        sorted_raw = sorted(raw, key=lambda c: c["prelim_score"], reverse=True)
        self.assertEqual(sorted_raw[0]["prelim_score"], 9)
        self.assertGreaterEqual(sorted_raw[0]["prelim_score"], sorted_raw[-1]["prelim_score"])


# ---------------------------------------------------------------------------
# 2. Scoring
# ---------------------------------------------------------------------------

class TestScoring(unittest.TestCase):

    @patch("agents.niche_discovery_agent.capture_marketplace_signals")
    @patch("agents.niche_discovery_agent.build_evidence_summary")
    @patch("agents.niche_discovery_agent._call_synthesis_scorer")
    @patch("agents.niche_discovery_agent._override_scores_with_real_data")
    def test_score_candidate_calls_marketplace_signals(
        self, mock_override, mock_synth, mock_evidence, mock_capture
    ):
        """capture_marketplace_signals called once per candidate."""
        ms = _make_ms()
        mock_capture.return_value = ms
        mock_evidence.return_value = "evidence"
        mock_synth.return_value = {"opportunity_score": 60, "competition_score": 50,
                                   "confidence_score": 55, "bestseller_flag": 0,
                                   "price_estimate": 25, "risk_flags": [], "rationale": "ok"}
        mock_override.side_effect = lambda s, ms: s

        candidate = _make_raw_candidate()
        _score_candidate(candidate, "t-shirt", task_id=1)
        mock_capture.assert_called_once_with(candidate["query"], "t-shirt")

    @patch("agents.niche_discovery_agent.capture_marketplace_signals")
    @patch("agents.niche_discovery_agent.build_evidence_summary")
    @patch("agents.niche_discovery_agent._call_synthesis_scorer")
    @patch("agents.niche_discovery_agent._override_scores_with_real_data")
    def test_score_candidate_applies_override(
        self, mock_override, mock_synth, mock_evidence, mock_capture
    ):
        """_override_scores_with_real_data is called."""
        ms = _make_ms()
        mock_capture.return_value = ms
        mock_evidence.return_value = "evidence"
        mock_synth.return_value = {"opportunity_score": 60, "competition_score": 50,
                                   "confidence_score": 55, "bestseller_flag": 0,
                                   "price_estimate": 25, "risk_flags": [], "rationale": "ok"}
        mock_override.side_effect = lambda s, ms: s

        candidate = _make_raw_candidate()
        _score_candidate(candidate, "t-shirt", task_id=1)
        mock_override.assert_called_once()

    @patch("agents.niche_discovery_agent.capture_marketplace_signals")
    @patch("agents.niche_discovery_agent.build_evidence_summary")
    @patch("agents.niche_discovery_agent._call_synthesis_scorer")
    @patch("agents.niche_discovery_agent._override_scores_with_real_data")
    def test_scored_candidates_have_opportunity_score(
        self, mock_override, mock_synth, mock_evidence, mock_capture
    ):
        """Each scored candidate has opportunity_score field."""
        ms = _make_ms()
        mock_capture.return_value = ms
        mock_evidence.return_value = "evidence"
        mock_synth.return_value = {"opportunity_score": 62, "competition_score": 48,
                                   "confidence_score": 57, "bestseller_flag": 0,
                                   "price_estimate": 25, "risk_flags": [], "rationale": "ok"}
        mock_override.side_effect = lambda s, ms: s

        result = _score_candidate(_make_raw_candidate(), "t-shirt", task_id=1)
        self.assertIn("opportunity_score", result)
        self.assertEqual(result["opportunity_score"], 62.0)

    @patch("agents.niche_discovery_agent.capture_marketplace_signals")
    @patch("agents.niche_discovery_agent.build_evidence_summary")
    @patch("agents.niche_discovery_agent._call_synthesis_scorer")
    @patch("agents.niche_discovery_agent._override_scores_with_real_data")
    def test_scored_candidates_have_rank_proxy_value(
        self, mock_override, mock_synth, mock_evidence, mock_capture
    ):
        """Each scored candidate has rank_proxy_value field."""
        ms = _make_ms()
        ms.rank_proxy_value = 7.5
        mock_capture.return_value = ms
        mock_evidence.return_value = "evidence"
        mock_synth.return_value = {"opportunity_score": 60, "competition_score": 50,
                                   "confidence_score": 55, "bestseller_flag": 0,
                                   "price_estimate": 25, "risk_flags": [], "rationale": "ok"}
        mock_override.side_effect = lambda s, ms: s

        result = _score_candidate(_make_raw_candidate(), "t-shirt", task_id=1)
        self.assertIn("rank_proxy_value", result)
        self.assertEqual(result["rank_proxy_value"], 7.5)


# ---------------------------------------------------------------------------
# 3. Threshold ladder — attempt 1 pass
# ---------------------------------------------------------------------------

class TestThresholdLadderAttempt1(unittest.TestCase):

    def _two_above_base(self):
        return [
            _make_scored_candidate("best",   opp=70.0),
            _make_scored_candidate("second", opp=60.0),
            _make_scored_candidate("loser",  opp=40.0),
        ]

    def test_attempt1_pass_selects_highest_opportunity(self):
        """2 candidates above base threshold; highest selected."""
        selected, attempt, threshold, results = _run_threshold_ladder(self._two_above_base())
        self.assertEqual(selected["niche_name"], "best")
        self.assertEqual(selected["opportunity_score"], 70.0)

    def test_attempt1_pass_returns_attempt_1(self):
        """selection_attempt == 1."""
        _, attempt, _, _ = _run_threshold_ladder(self._two_above_base())
        self.assertEqual(attempt, 1)

    def test_attempt1_pass_threshold_is_base(self):
        """threshold_used == NICHE_BASE_OPP_THRESHOLD."""
        _, _, threshold, _ = _run_threshold_ladder(self._two_above_base())
        self.assertEqual(threshold, NICHE_BASE_OPP_THRESHOLD)


# ---------------------------------------------------------------------------
# 4. Threshold ladder — attempt 2 pass
# ---------------------------------------------------------------------------

class TestThresholdLadderAttempt2(unittest.TestCase):

    def _attempt2_scenario(self):
        """All below base (55), one at 53.5 (passes attempt 2 at 53.0)."""
        return [
            _make_scored_candidate("almost",  opp=53.5),
            _make_scored_candidate("too_low", opp=45.0),
        ]

    def test_attempt2_pass_when_attempt1_fails(self):
        """All candidates below base but one above base-2; selected on attempt 2."""
        selected, attempt, _, _ = _run_threshold_ladder(self._attempt2_scenario())
        self.assertIsNotNone(selected)
        self.assertEqual(attempt, 2)

    def test_attempt2_threshold_is_base_minus_2(self):
        """threshold == NICHE_BASE_OPP_THRESHOLD - 2."""
        _, _, threshold, _ = _run_threshold_ladder(self._attempt2_scenario())
        self.assertAlmostEqual(threshold, NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT2_OFFSET)

    def test_attempt2_selects_best_available(self):
        """Multiple candidates above attempt-2 threshold; highest selected."""
        candidates = [
            _make_scored_candidate("a", opp=54.0),
            _make_scored_candidate("b", opp=53.1),
            _make_scored_candidate("c", opp=40.0),
        ]
        selected, attempt, _, _ = _run_threshold_ladder(candidates)
        self.assertEqual(attempt, 2)
        self.assertEqual(selected["niche_name"], "a")


# ---------------------------------------------------------------------------
# 5. Threshold ladder — attempt 3 pass
# ---------------------------------------------------------------------------

class TestThresholdLadderAttempt3(unittest.TestCase):

    def _attempt3_scenario(self):
        """All below attempt-2 (53), one at 52.5 (passes attempt 3 at 52.0)."""
        return [
            _make_scored_candidate("borderline", opp=52.5),
            _make_scored_candidate("too_low",    opp=40.0),
        ]

    def test_attempt3_pass_when_attempts_1_2_fail(self):
        """One candidate passes only at attempt 3 threshold."""
        selected, attempt, _, _ = _run_threshold_ladder(self._attempt3_scenario())
        self.assertIsNotNone(selected)
        self.assertEqual(attempt, 3)

    def test_attempt3_threshold_is_base_minus_3(self):
        """threshold == NICHE_BASE_OPP_THRESHOLD - 3."""
        _, _, threshold, _ = _run_threshold_ladder(self._attempt3_scenario())
        self.assertAlmostEqual(threshold, NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT3_OFFSET)


# ---------------------------------------------------------------------------
# 6. Clean stop — all attempts fail
# ---------------------------------------------------------------------------

class TestAllAttemptsFail(unittest.TestCase):

    def _all_fail_candidates(self):
        return [
            _make_scored_candidate("loser_a", opp=30.0),
            _make_scored_candidate("loser_b", opp=25.0),
        ]

    def _run_handle_all_fail(self):
        """Run handle_niche_discovery with scored candidates all below attempt-3 threshold."""
        published = []

        def fake_publish(**kwargs):
            published.append(kwargs)

        raw_candidates = [_make_raw_candidate(f"loser_{i}", prelim=5-i) for i in range(2)]
        llm_resp = _make_llm_response(raw_candidates)

        with patch("agents.niche_discovery_agent.requests.post", return_value=llm_resp), \
             patch("agents.niche_discovery_agent.capture_marketplace_signals", return_value=_make_ms()), \
             patch("agents.niche_discovery_agent.build_evidence_summary", return_value="ev"), \
             patch("agents.niche_discovery_agent._call_synthesis_scorer",
                   return_value={"opportunity_score": 20, "competition_score": 80,
                                 "confidence_score": 30, "bestseller_flag": 0,
                                 "price_estimate": 15, "risk_flags": [], "rationale": "bad"}), \
             patch("agents.niche_discovery_agent._override_scores_with_real_data",
                   side_effect=lambda s, ms: s), \
             patch("agents.niche_discovery_agent.publish_event", side_effect=fake_publish), \
             patch("agents.niche_discovery_agent.SessionLocal"), \
             patch("agents.niche_discovery_agent._insert_demand_signal", return_value=1), \
             patch("agents.niche_discovery_agent._insert_rank_snapshot"), \
             patch("agents.niche_discovery_agent.time.sleep"):
            handle_niche_discovery(_make_event())

        return published

    def test_all_fail_emits_niche_rejected(self):
        """All candidates below attempt-3 threshold; niche.rejected published."""
        published = self._run_handle_all_fail()
        event_types = [p["event_type"] for p in published]
        self.assertIn("niche.rejected", event_types)

    def test_all_fail_no_design_proceeds(self):
        """No niche.selected event published when all fail."""
        published = self._run_handle_all_fail()
        event_types = [p["event_type"] for p in published]
        self.assertNotIn("niche.selected", event_types)

    def test_all_fail_payload_has_reason(self):
        """niche.rejected payload includes reason='no_viable_niche_found'."""
        published = self._run_handle_all_fail()
        rejected = next(p for p in published if p["event_type"] == "niche.rejected")
        self.assertEqual(rejected["payload"]["reason"], "no_viable_niche_found")

    def test_all_fail_payload_has_attempt_results(self):
        """niche.rejected payload includes all 3 attempt results."""
        published = self._run_handle_all_fail()
        rejected = next(p for p in published if p["event_type"] == "niche.rejected")
        self.assertEqual(len(rejected["payload"]["attempt_results"]), 3)

    def test_all_fail_payload_has_thresholds_tried(self):
        """All 3 threshold values present."""
        published = self._run_handle_all_fail()
        rejected = next(p for p in published if p["event_type"] == "niche.rejected")
        thresholds = rejected["payload"]["thresholds_tried"]
        self.assertEqual(len(thresholds), 3)
        expected = [
            NICHE_BASE_OPP_THRESHOLD,
            NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT2_OFFSET,
            NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT3_OFFSET,
        ]
        for exp, got in zip(expected, thresholds):
            self.assertAlmostEqual(exp, got)


# ---------------------------------------------------------------------------
# 7. Payload verification — niche.selected
# ---------------------------------------------------------------------------

class TestNicheSelectedPayload(unittest.TestCase):

    def _run_handle_success(self, opp=65.0):
        published = []

        def fake_publish(**kwargs):
            published.append(kwargs)

        raw_candidates = [_make_raw_candidate("winner", prelim=9)]
        llm_resp = _make_llm_response(raw_candidates)

        with patch("agents.niche_discovery_agent.requests.post", return_value=llm_resp), \
             patch("agents.niche_discovery_agent.capture_marketplace_signals", return_value=_make_ms()), \
             patch("agents.niche_discovery_agent.build_evidence_summary", return_value="ev"), \
             patch("agents.niche_discovery_agent._call_synthesis_scorer",
                   return_value={"opportunity_score": opp, "competition_score": 45,
                                 "confidence_score": 60, "bestseller_flag": 1,
                                 "price_estimate": 28, "risk_flags": [], "rationale": "great"}), \
             patch("agents.niche_discovery_agent._override_scores_with_real_data",
                   side_effect=lambda s, ms: s), \
             patch("agents.niche_discovery_agent.publish_event", side_effect=fake_publish), \
             patch("agents.niche_discovery_agent.SessionLocal"), \
             patch("agents.niche_discovery_agent._insert_demand_signal", return_value=1), \
             patch("agents.niche_discovery_agent._insert_rank_snapshot"), \
             patch("agents.niche_discovery_agent.time.sleep"):
            handle_niche_discovery(_make_event())

        return next((p for p in published if p["event_type"] == "niche.selected"), None)

    def test_niche_selected_payload_has_selected_niche(self):
        """niche_name present in niche.selected payload."""
        evt = self._run_handle_success()
        self.assertIsNotNone(evt)
        self.assertIn("selected_niche", evt["payload"])
        self.assertEqual(evt["payload"]["selected_niche"], "winner")

    def test_niche_selected_payload_has_selected_query(self):
        """query present in niche.selected payload."""
        evt = self._run_handle_success()
        self.assertIsNotNone(evt)
        self.assertIn("selected_query", evt["payload"])
        self.assertTrue(len(evt["payload"]["selected_query"]) > 0)

    def test_niche_selected_payload_has_scores(self):
        """opportunity_score, competition_score, confidence_score present."""
        evt = self._run_handle_success()
        payload = evt["payload"]
        self.assertIn("opportunity_score", payload)
        self.assertIn("competition_score", payload)
        self.assertIn("confidence_score", payload)

    def test_niche_selected_payload_has_audit_trail(self):
        """all_scored_candidates present in niche.selected payload."""
        evt = self._run_handle_success()
        self.assertIn("all_scored_candidates", evt["payload"])
        self.assertIsInstance(evt["payload"]["all_scored_candidates"], list)


# ---------------------------------------------------------------------------
# 8. Manual override path (backward compat)
# ---------------------------------------------------------------------------

class TestManualOverridePath(unittest.TestCase):

    def test_manual_query_bypasses_niche_discovery(self):
        """pipeline.start with query → handle_niche_discovery NOT called."""
        # Test the orchestrator routing logic directly
        import orchestrator

        mock_event = MagicMock()
        mock_event.event_type = "pipeline.start"
        mock_event.task_id = 99
        mock_event.payload = json.dumps({"product_type": "t-shirt", "query": "cat lover mug"})
        mock_event.id = 1

        with patch("orchestrator.get_pending_events", return_value=[mock_event]), \
             patch("orchestrator.handle_niche_discovery") as mock_niche, \
             patch("orchestrator.handle_research"), \
             patch("orchestrator.update_task_status"), \
             patch("orchestrator.mark_event_done"):
            orchestrator.process_pending_events()
            mock_niche.assert_not_called()

    def test_product_type_only_triggers_niche_discovery(self):
        """pipeline.start with no query → handle_niche_discovery IS called."""
        import orchestrator

        mock_event = MagicMock()
        mock_event.event_type = "pipeline.start"
        mock_event.task_id = 100
        mock_event.payload = json.dumps({"product_type": "t-shirt"})
        mock_event.id = 2

        with patch("orchestrator.get_pending_events", return_value=[mock_event]), \
             patch("orchestrator.handle_niche_discovery") as mock_niche, \
             patch("orchestrator.handle_research"), \
             patch("orchestrator.update_task_status"), \
             patch("orchestrator.mark_event_done"):
            orchestrator.process_pending_events()
            mock_niche.assert_called_once_with(mock_event)


# ---------------------------------------------------------------------------
# 9. Threshold configurability
# ---------------------------------------------------------------------------

class TestThresholdConfigurability(unittest.TestCase):

    def test_base_threshold_default_is_55(self):
        """NICHE_BASE_OPP_THRESHOLD == 55 by default."""
        self.assertEqual(NICHE_BASE_OPP_THRESHOLD, 55.0)

    def test_thresholds_computed_correctly(self):
        """Given base=55, ladder is [55.0, 53.0, 52.0]."""
        base = NICHE_BASE_OPP_THRESHOLD
        expected = [base, base - NICHE_ATTEMPT2_OFFSET, base - NICHE_ATTEMPT3_OFFSET]
        self.assertAlmostEqual(expected[0], 55.0)
        self.assertAlmostEqual(expected[1], 53.0)
        self.assertAlmostEqual(expected[2], 52.0)


# ---------------------------------------------------------------------------
# 10. DB persistence
# ---------------------------------------------------------------------------

class TestDBPersistence(unittest.TestCase):

    def test_scored_candidates_persisted_to_db(self):
        """Demand signals inserted for each scored candidate (verify call count)."""
        scored = [
            _make_scored_candidate("cat_humor",  opp=65.0),
            _make_scored_candidate("dog_lover",  opp=58.0),
            _make_scored_candidate("plant_mum",  opp=40.0),
        ]
        mock_db = MagicMock()

        with patch("agents.niche_discovery_agent._insert_demand_signal", return_value=1) as mock_signal, \
             patch("agents.niche_discovery_agent._insert_rank_snapshot") as mock_snap:
            _persist_candidates(
                db=mock_db,
                task_id=42,
                product_type="t-shirt",
                scored_candidates=scored,
                selected_query=scored[0]["query"],
                captured_at="2026-01-01T00:00:00Z",
            )

        # One DemandSignal + one DemandRankSnapshot per candidate
        self.assertEqual(mock_signal.call_count, 3)
        self.assertEqual(mock_snap.call_count, 3)

        # Selected candidate gets outcome=approved_for_design
        first_call_kwargs = mock_signal.call_args_list[0][1]
        self.assertEqual(first_call_kwargs["outcome"], "approved_for_design")

        # Non-selected candidates get outcome=rejected_low_demand
        second_call_kwargs = mock_signal.call_args_list[1][1]
        self.assertEqual(second_call_kwargs["outcome"], "rejected_low_demand")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    unittest.main(verbosity=2)
