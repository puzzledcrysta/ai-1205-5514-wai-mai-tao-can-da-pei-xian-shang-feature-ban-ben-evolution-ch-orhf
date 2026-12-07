from __future__ import annotations

from pathlib import Path
from typing import Sequence

from meal_combo_feats.menu_schema_catalog.contracts import MenuSchemaEdition
from meal_combo_feats.rush_timeout_fallback.fallback_router import synthesize_store_prior_vector
from .contracts import StorePriorRecord
from .prior_store import (
    count_store_priors,
    fetch_store_prior,
    list_priors_for_digest,
    upsert_store_prior,
)

SOURCE_MANUAL = "MANUAL_REGISTERED"
SOURCE_SYNTHESIZED = "DETERMINISTIC_STORE_PRIOR"


class StorePriorRegistryService:
    """Durable, schema_digest-bound store prior registry backed by SQLite WAL.

    Priors recorded here outlive process restarts. Lookups are always scoped by
    the active edition's ``schema_digest`` so a prior captured under an old menu
    can never backfill an order placed after a menu version change.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def register_prior(
        self,
        store_id: str,
        edition: MenuSchemaEdition,
        prior_vector: Sequence[float],
        source: str = SOURCE_MANUAL,
    ) -> StorePriorRecord:
        return upsert_store_prior(
            db_path=self.db_path,
            store_id=store_id,
            schema_digest=edition.schema_digest,
            edition_id=edition.edition_id,
            prior_vector=prior_vector,
            source=source,
        )

    def get_prior(self, store_id: str, edition: MenuSchemaEdition) -> StorePriorRecord | None:
        return fetch_store_prior(self.db_path, store_id=store_id, schema_digest=edition.schema_digest)

    def resolve_or_synthesize(
        self,
        store_id: str,
        edition: MenuSchemaEdition,
    ) -> StorePriorRecord:
        """Return the durable prior for (store, digest); lazily persist the deterministic one."""
        existing = self.get_prior(store_id, edition)
        if existing is not None:
            return existing
        synthesized = synthesize_store_prior_vector(store_id, edition)
        return self.register_prior(
            store_id=store_id,
            edition=edition,
            prior_vector=synthesized,
            source=SOURCE_SYNTHESIZED,
        )

    def list_for_edition(self, edition: MenuSchemaEdition) -> list[StorePriorRecord]:
        return list_priors_for_digest(self.db_path, schema_digest=edition.schema_digest)

    def total_priors(self) -> int:
        return count_store_priors(self.db_path)
