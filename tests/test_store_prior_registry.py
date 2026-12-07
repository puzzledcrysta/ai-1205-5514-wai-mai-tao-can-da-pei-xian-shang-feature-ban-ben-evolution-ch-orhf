from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from meal_combo_feats.menu_schema_catalog import MenuSchemaCatalogService
from meal_combo_feats.store_prior_registry import (
    SOURCE_MANUAL,
    SOURCE_SYNTHESIZED,
    StorePriorRegistryService,
)


class TestStorePriorRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "priors.db"
        self.catalog = MenuSchemaCatalogService(self.db_path)
        self.edition = self.catalog.ensure_seeded()
        self.registry = StorePriorRegistryService(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _publish_v3(self) -> object:
        return self.catalog.publish_edition(
            {
                "edition_id": "menu_v3",
                "effective_start_ts": 1890000000000,
                "effective_end_ts": 1960000000000,
                "slot_aliases": {},
                "taste_histogram": {"spicy": 0.5, "savory": 0.5},
                "price_scale": {"mean": 3500.0, "std": 1000.0},
                "calorie_scale": {"mean": 720.0, "std": 190.0},
            },
            expected_revision=0,
            activate=True,
        ).edition

    def test_registered_prior_persists_across_service_restart(self) -> None:
        rec = self.registry.register_prior(
            "store_keep", self.edition, [0.1, 0.2, 0.3, 0.4, 0.5], source=SOURCE_MANUAL
        )
        self.assertEqual(rec.schema_digest, self.edition.schema_digest)

        # Simulate a full process restart by rebuilding every service on the same DB file.
        restarted_catalog = MenuSchemaCatalogService(self.db_path)
        restarted_registry = StorePriorRegistryService(self.db_path)
        active = restarted_catalog.get_active_edition()
        fetched = restarted_registry.get_prior("store_keep", active)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.prior_vector, [0.1, 0.2, 0.3, 0.4, 0.5])
        self.assertEqual(fetched.source, SOURCE_MANUAL)

    def test_old_digest_prior_never_serves_new_edition(self) -> None:
        self.registry.register_prior(
            "store_keep", self.edition, [0.1, 0.2, 0.3, 0.4, 0.5], source=SOURCE_MANUAL
        )
        v3 = self._publish_v3()
        self.assertNotEqual(v3.schema_digest, self.edition.schema_digest)

        # Lookup scoped to the new digest must miss: old priors cannot backfill new orders.
        self.assertIsNone(self.registry.get_prior("store_keep", v3))
        # The old prior is still physically present, bound to the old digest only.
        self.assertIsNotNone(self.registry.get_prior("store_keep", self.edition))

    def test_same_store_keeps_distinct_priors_per_digest(self) -> None:
        self.registry.register_prior("store_dual", self.edition, [0.1] * 5)
        v3 = self._publish_v3()
        self.registry.register_prior("store_dual", v3, [0.9] * 5)
        self.assertEqual(
            self.registry.get_prior("store_dual", self.edition).prior_vector, [0.1] * 5
        )
        self.assertEqual(
            self.registry.get_prior("store_dual", v3).prior_vector, [0.9] * 5
        )
        self.assertEqual(self.registry.total_priors(), 2)

    def test_resolve_or_synthesize_persists_deterministic_prior(self) -> None:
        rec = self.registry.resolve_or_synthesize("store_auto", self.edition)
        self.assertEqual(rec.source, SOURCE_SYNTHESIZED)
        # A second call hits the durable record instead of regenerating.
        again = self.registry.resolve_or_synthesize("store_auto", self.edition)
        self.assertEqual(again.updated_at_ms, rec.updated_at_ms)
        self.assertEqual(again.prior_vector, rec.prior_vector)

    def test_prior_vector_normalized_to_five_dimensions(self) -> None:
        short = self.registry.register_prior("store_short", self.edition, [1.0, 2.0])
        self.assertEqual(short.prior_vector, [1.0, 2.0, 0.0, 0.0, 0.0])
        long = self.registry.register_prior("store_long", self.edition, [1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        self.assertEqual(long.prior_vector, [1.0, 2.0, 3.0, 4.0, 5.0])


if __name__ == "__main__":
    unittest.main()
