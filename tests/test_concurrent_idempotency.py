from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from meal_combo_feats import MealComboFeaturePipeline


class TestConcurrentIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "concurrent.db"
        self.pipe = MealComboFeaturePipeline(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parallel_retries_collapse_to_single_issuance(self) -> None:
        request = {
            "request_id": "req_concurrent_1",
            "store_id": "store_conc",
            "order_cutoff_ts": 1733371200000,
            "elapsed_ms": 8.0,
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
        barrier = threading.Barrier(8)

        def submit() -> dict:
            barrier.wait()
            return self.pipe.process_request(dict(request))

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: submit(), range(8)))

        fresh = [r for r in results if not r["idempotent_replay"]]
        replays = [r for r in results if r["idempotent_replay"]]
        self.assertEqual(len(fresh), 1)
        self.assertEqual(len(replays), 7)
        # Every caller observed the identical frozen feature vector.
        vectors = {tuple(r["packed_batch"]["rows"][0]["feature_vector"]) for r in results}
        self.assertEqual(len(vectors), 1)
        self.assertEqual(self.pipe.receipts.summarize().total_events, 1)
        # Exactly one durable issuance row exists.
        self.assertIsNotNone(self.pipe.receipts.get_issuance("req_concurrent_1"))

    def test_concurrent_distinct_requests_all_issue(self) -> None:
        def submit(idx: int) -> dict:
            req = {
                "request_id": f"req_distinct_{idx}",
                "store_id": "store_conc",
                "order_cutoff_ts": 1733371200000,
                "elapsed_ms": 8.0,
                "deadline_ms": 25.0,
                "clicks": [
                    {
                        "dish_id": f"d_{idx}",
                        "event_ts": 1733371100000 + idx,
                        "combo_price_cents": 2600,
                        "combo_energy_kcal": 580,
                        "primary_taste": "savory",
                        "is_drink": False,
                    }
                ],
            }
            return self.pipe.process_request(req)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(8)))
        self.assertTrue(all(not r["idempotent_replay"] for r in results))
        self.assertEqual(self.pipe.receipts.summarize().total_events, 8)


if __name__ == "__main__":
    unittest.main()
