from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from meal_combo_feats import MealComboFeaturePipeline, load_sample_json


class TestIdempotentIssuance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "idempotent.db"
        self.pipe = MealComboFeaturePipeline(self.db_path)
        self.base_request = {
            "request_id": "req_idem_001",
            "store_id": "store_idem",
            "order_cutoff_ts": 1733371200000,
            "elapsed_ms": 9.0,
            "deadline_ms": 25.0,
            "clicks": [
                {
                    "dish_id": "d_a",
                    "event_ts": 1733371100000,
                    "combo_price_cents": 2600,
                    "combo_energy_kcal": 580,
                    "primary_taste": "savory",
                    "is_drink": False,
                }
            ],
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_retry_returns_frozen_issuance_and_appends_no_receipt(self) -> None:
        first = self.pipe.process_request(self.base_request)
        self.assertFalse(first["idempotent_replay"])
        first_vec = first["packed_batch"]["rows"][0]["feature_vector"]
        first_seq = first["receipt"]["event_seq"]
        self.assertEqual(self.pipe.receipts.summarize().total_events, 1)

        retry = self.pipe.process_request(dict(self.base_request))
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["receipt"]["event_seq"], first_seq)
        self.assertEqual(
            retry["packed_batch"]["rows"][0]["feature_vector"], first_vec
        )
        # No duplicate audit event was written.
        self.assertEqual(self.pipe.receipts.summarize().total_events, 1)

    def test_late_clicks_on_retry_are_not_mixed_into_pack(self) -> None:
        first = self.pipe.process_request(self.base_request)
        first_vec = first["packed_batch"]["rows"][0]["feature_vector"]

        retry_payload = dict(self.base_request)
        retry_payload["clicks"] = list(self.base_request["clicks"]) + [
            {
                "dish_id": "d_late",
                "event_ts": 1733371190000,
                "combo_price_cents": 9900,
                "combo_energy_kcal": 1200,
                "primary_taste": "spicy",
                "is_drink": True,
            },
            {
                "dish_id": "d_late2",
                "event_ts": 1733371195000,
                "combo_price_cents": 4200,
                "combo_energy_kcal": 700,
                "primary_taste": "sweet",
                "is_drink": False,
            },
        ]
        retry = self.pipe.process_request(retry_payload)
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(
            retry["packed_batch"]["rows"][0]["feature_vector"], first_vec
        )
        self.assertEqual(retry["schema_digest"], first["schema_digest"])
        self.assertEqual(self.pipe.receipts.summarize().total_events, 1)

    def test_retry_after_menu_republish_still_returns_old_edition_features(self) -> None:
        first = self.pipe.process_request(self.base_request)
        old_digest = first["schema_digest"]
        old_vec = first["packed_batch"]["rows"][0]["feature_vector"]

        self.pipe.publish_menu_edition(
            {
                "edition_id": "menu_v3_idem",
                "effective_start_ts": 1890000000000,
                "effective_end_ts": 1970000000000,
                "slot_aliases": {},
                "taste_histogram": {"spicy": 0.6, "savory": 0.2, "light": 0.1, "sweet": 0.1},
                "price_scale": {"mean": 4000.0, "std": 1200.0},
                "calorie_scale": {"mean": 800.0, "std": 220.0},
            },
            expected_revision=0,
            activate=True,
        )
        active_digest = self.pipe.catalog.get_active_edition().schema_digest
        self.assertNotEqual(active_digest, old_digest)

        retry = self.pipe.process_request(dict(self.base_request))
        self.assertTrue(retry["idempotent_replay"])
        # The frozen issuance stays bound to the original digest and vector.
        self.assertEqual(retry["schema_digest"], old_digest)
        self.assertEqual(retry["receipt"]["schema_digest"], old_digest)
        self.assertEqual(
            retry["packed_batch"]["rows"][0]["feature_vector"], old_vec
        )
        self.assertEqual(self.pipe.receipts.summarize().total_events, 1)

    def test_timeout_retry_with_completed_clicks_does_not_override_prior_pack(self) -> None:
        timeout_req = dict(self.base_request)
        timeout_req["elapsed_ms"] = 40.0  # past the 25ms deadline
        first = self.pipe.process_request(timeout_req)
        self.assertTrue(first["fallback"]["is_degraded"])
        self.assertTrue(first["fallback"]["late_click_cutoff"])
        frozen_vec = first["packed_batch"]["rows"][0]["feature_vector"]
        frozen_tier = first["fallback"]["fallback_tier"]

        # Retry claims the clicks have now all finished and arrives in time.
        completed = dict(timeout_req)
        completed["elapsed_ms"] = 5.0
        completed["clicks"] = list(timeout_req["clicks"]) + [
            {
                "dish_id": "d_extra",
                "event_ts": 1733371150000,
                "combo_price_cents": 3100,
                "combo_energy_kcal": 650,
                "primary_taste": "spicy",
                "is_drink": False,
            }
        ]
        retry = self.pipe.process_request(completed)
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["fallback"]["fallback_tier"], frozen_tier)
        self.assertEqual(
            retry["packed_batch"]["rows"][0]["feature_vector"], frozen_vec
        )

    def test_issuance_survives_pipeline_restart(self) -> None:
        first = self.pipe.process_request(self.base_request)
        first_vec = first["packed_batch"]["rows"][0]["feature_vector"]

        restarted = MealComboFeaturePipeline(self.db_path)
        retry = restarted.process_request(dict(self.base_request))
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(
            retry["packed_batch"]["rows"][0]["feature_vector"], first_vec
        )
        self.assertEqual(restarted.receipts.summarize().total_events, 1)

    def test_distinct_request_ids_are_packed_independently(self) -> None:
        self.pipe.process_request(self.base_request)
        other = dict(self.base_request)
        other["request_id"] = "req_idem_002"
        res = self.pipe.process_request(other)
        self.assertFalse(res["idempotent_replay"])
        self.assertEqual(self.pipe.receipts.summarize().total_events, 2)

    def test_sample_requests_pack_once_under_duplicate_submission(self) -> None:
        requests = load_sample_json("lunch_rush_requests.json")
        self.pipe.process_request(requests[0])
        dup = self.pipe.process_request(dict(requests[0]))
        self.assertTrue(dup["idempotent_replay"])
        self.assertEqual(self.pipe.receipts.summarize().total_events, 1)


if __name__ == "__main__":
    unittest.main()
