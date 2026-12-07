from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from meal_combo_feats import MealComboFeaturePipeline


class TestRushPackIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "rush.db"
        self.pipe = MealComboFeaturePipeline(self.db_path)
        self.edition = self.pipe.catalog.get_active_edition()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _request(self, req_id: str, elapsed: float, clicks: list[dict]) -> dict:
        return {
            "request_id": req_id,
            "store_id": "store_rush",
            "order_cutoff_ts": 1733371200000,
            "elapsed_ms": elapsed,
            "deadline_ms": 25.0,
            "clicks": clicks,
        }

    def test_post_watermark_click_never_enters_pack_even_without_timeout(self) -> None:
        clean_click = {
            "dish_id": "d_clean",
            "event_ts": 1733371100000,
            "combo_price_cents": 2600,
            "combo_energy_kcal": 580,
            "primary_taste": "savory",
            "is_drink": False,
        }
        late_click = {
            "dish_id": "d_late",
            "event_ts": 1733371208500,  # after order cutoff -> leakage
            "combo_price_cents": 9900,
            "combo_energy_kcal": 1200,
            "primary_taste": "spicy",
            "is_drink": True,
        }
        res = self.pipe.process_request(self._request("req_late_1", 8.0, [clean_click, late_click]))
        self.assertEqual(res["watermark"]["leakage_dropped_count"], 1)
        # The encoder only saw the single causal click.
        self.assertEqual(res["sequence_features"]["seq_len"], 1)
        accepted_ids = [e["dish_id"] for e in res["watermark"]["accepted_events"]]
        self.assertEqual(accepted_ids, ["d_clean"])

    def test_timeout_pack_uses_registry_prior_for_unsupported_slots(self) -> None:
        prior = [0.11, 0.22, 0.33, 0.44, 0.55]
        self.pipe.register_store_prior("store_rush", prior)
        persisted = self.pipe.prior_registry.get_prior("store_rush", self.edition)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted.prior_vector, prior)

        one_click = [{
            "dish_id": "d_one",
            "event_ts": 1733371100000,
            "combo_price_cents": 2600,
            "combo_energy_kcal": 580,
            "primary_taste": "savory",
            "is_drink": False,
        }]
        res = self.pipe.process_request(self._request("req_rush_1", 40.0, one_click))
        fb = res["fallback"]
        self.assertTrue(fb["late_click_cutoff"])
        self.assertEqual(fb["fallback_tier"], "TIER_3_TIMEOUT_PARTIAL_LIVE")
        # Unsupported slots (0,1,3) come from the registered prior; ratio slots stay live.
        self.assertEqual(fb["resolved_vector"][0], prior[0])
        self.assertEqual(fb["resolved_vector"][1], prior[1])
        self.assertEqual(fb["resolved_vector"][3], prior[3])
        self.assertTrue(
            any("REGISTRY:MANUAL_REGISTERED" in r for r in fb["reasons"])
        )
        # Receipt persisted the degraded mask and tier.
        receipt = res["receipt"]
        self.assertTrue(receipt["downgrade_mask"] & 1)
        self.assertEqual(receipt["fallback_tier"], "TIER_3_TIMEOUT_PARTIAL_LIVE")

    def test_prior_registered_on_old_edition_ignored_after_upgrade(self) -> None:
        self.pipe.register_store_prior("store_rush", [0.11, 0.22, 0.33, 0.44, 0.55])
        self.pipe.publish_menu_edition(
            {
                "edition_id": "menu_v3_rush",
                "effective_start_ts": 1890000000000,
                "effective_end_ts": 1970000000000,
                "slot_aliases": {},
                "taste_histogram": {"spicy": 0.5, "savory": 0.5},
                "price_scale": {"mean": 3500.0, "std": 1000.0},
                "calorie_scale": {"mean": 720.0, "std": 190.0},
            },
            expected_revision=0,
            activate=True,
        )
        v3 = self.pipe.catalog.get_edition("menu_v3_rush")
        # No registry prior exists under the new digest.
        self.assertIsNone(self.pipe.prior_registry.get_prior("store_rush", v3))
        one_click = [{
            "dish_id": "d_one",
            "event_ts": 1890000500000,
            "combo_price_cents": 2600,
            "combo_energy_kcal": 580,
            "primary_taste": "savory",
            "is_drink": False,
        }]
        req = self._request("req_new_edition_rush", 40.0, one_click)
        req["order_cutoff_ts"] = 1890000600000
        res = self.pipe.process_request(req)
        # Falls back to deterministic synthesis, never the old-edition vector.
        self.assertNotEqual(
            res["fallback"]["resolved_vector"][:3], [0.11, 0.22, 0.33]
        )
        self.assertEqual(res["schema_digest"], v3.schema_digest)


if __name__ == "__main__":
    unittest.main()
