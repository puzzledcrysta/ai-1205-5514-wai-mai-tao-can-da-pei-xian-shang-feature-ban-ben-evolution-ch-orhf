from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StorePriorRecord:
    """A store-level fallback prior bound to one concrete menu schema_digest.

    The composite identity is ``(store_id, schema_digest)``: priors survive a
    service restart because they live in SQLite WAL, but a prior recorded under
    an old digest is never offered to an order running on a new edition.
    """

    store_id: str
    schema_digest: str
    edition_id: str
    prior_vector: list[float]
    source: str
    created_at_ms: int
    updated_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "store_id": self.store_id,
            "schema_digest": self.schema_digest,
            "edition_id": self.edition_id,
            "prior_vector": list(self.prior_vector),
            "source": self.source,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }
