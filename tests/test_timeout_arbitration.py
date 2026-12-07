from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from meal_combo_feats.menu_schema_catalog import MenuSchemaCatalogService
from meal_combo_feats.rush_timeout_fallback import (
    BIT_RUSH_TIMEOUT,
    SLOT_SOURCE_LIVE,
    SLOT_SOURCE_STORE_PRIOR,
    RushTimeoutFallbackService,
    arbitrate_timeout_slots,
)
from meal_combo_feats.taste_psi_monitor.contracts import TastePsiReport


class TestTimeoutArbitration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.catalog = MenuSchemaCatalogService(Path(self._tmp.name) / "arb.db")
        self.edition = self.catalog.ensure_seeded()
        self.router = RushTimeoutFallbackService(default_deadline_ms=25.0)
        self.healthy_psi = TastePsiReport(
            schema_digest=self.edition.schema_digest,
            edition_id=self.edition.edition_id,
            psi_score=0.04,
            js_divergence=0.01,
            drift_alert=False,
            status="STABLE",
            zero_div_guarded=False,
            total_valid_samples=20,
            null_samples_skipped=0,
            cache_epoch=1,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pure_arbitration_table_thresholds(self) -> None:
        live = [0.1, 0.2, 0.3, 0.4, 0.5]
        prior = [0.9, 0.8, 0.7, 0.6, 0.55]
        resolved, arb, live_n, prior_n = arbitrate_timeout_slots(live, prior, seq_len=1)
        # Thresholds (2,2,1,2,1): only slots 2 and 4 are supported by one click.
        self.assertEqual([s.source for s in arb], [
            SLOT_SOURCE_STORE_PRIOR,
            SLOT_SOURCE_STORE_PRIOR,
            SLOT_SOURCE_LIVE,
            SLOT_SOURCE_STORE_PRIOR,
            SLOT_SOURCE_LIVE,
        ])
        self.assertEqual(live_n, 2)
        self.assertEqual(prior_n, 3)
        self.assertEqual(resolved, [0.9, 0.8, 0.3, 0.6, 0.5])
        for slot in arb:
            self.assertTrue(slot.reason)

    def test_two_clicks_support_entropy_but_keep_threshold_contract(self) -> None:
        live = [0.1, 0.2, 0.3, 0.4, 0.5]
        prior = [0.9, 0.8, 0.7, 0.6, 0.55]
        _, arb, live_n, _ = arbitrate_timeout_slots(live, prior, seq_len=2)
        self.assertEqual(live_n, 5)
        self.assertTrue(all(s.source == SLOT_SOURCE_LIVE for s in arb))

    def test_timeout_decision_carries_cutoff_metadata(self) -> None:
        dec = self.router.resolve_fallback(
            request_id="req_cut",
            store_id="store_cut",
            live_vector=[0.1, 0.2, 0.3, 0.4, 0.5],
            seq_len=1,
            elapsed_ms=30.0,
            psi_report=self.healthy_psi,
            edition=self.edition,
        )
        self.assertTrue(dec.downgrade_mask & BIT_RUSH_TIMEOUT)
        self.assertTrue(dec.late_click_cutoff)
        self.assertEqual(dec.arbitration_deadline_ms, 25.0)
        self.assertEqual(dec.live_slots_retained + dec.prior_slots_applied, 5)

    def test_healthy_request_does_not_activate_cutoff(self) -> None:
        dec = self.router.resolve_fallback(
            request_id="req_ok",
            store_id="store_ok",
            live_vector=[0.1, 0.2, 0.3, 0.4, 0.5],
            seq_len=1,
            elapsed_ms=5.0,
            psi_report=self.healthy_psi,
            edition=self.edition,
        )
        self.assertFalse(dec.late_click_cutoff)
        self.assertIsNone(dec.arbitration_deadline_ms)
        self.assertEqual(dec.slot_arbitrations, [])
        self.assertEqual(dec.fallback_tier, "TIER_0_HEALTHY_LIVE")

    def test_live_features_that_finished_in_time_are_not_erased_by_prior(self) -> None:
        """The central requirement: a timed-out request with enough computed clicks
        keeps its accurate taste features instead of being overwritten wholesale."""
        live_vector = [0.31, -0.22, 0.66, 1.05, 0.33]
        dec = self.router.resolve_fallback(
            request_id="req_partial",
            store_id="store_partial",
            live_vector=live_vector,
            seq_len=3,
            elapsed_ms=26.0,
            psi_report=self.healthy_psi,
            edition=self.edition,
        )
        self.assertEqual(dec.fallback_tier, "TIER_3_TIMEOUT_LIVE_RETAINED")
        self.assertEqual(dec.resolved_vector, live_vector)
        self.assertNotIn("NO_SLOT_SUPPORTED", " ".join(dec.reasons))


if __name__ == "__main__":
    unittest.main()
