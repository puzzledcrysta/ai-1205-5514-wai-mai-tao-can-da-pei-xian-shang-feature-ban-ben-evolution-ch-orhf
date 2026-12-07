from __future__ import annotations

from pathlib import Path
from typing import Any

from meal_combo_feats.meal_batch_packer.contracts import PackedMealBatch
from meal_combo_feats.menu_schema_catalog.contracts import MenuSchemaEdition
from meal_combo_feats.rush_timeout_fallback.contracts import FallbackDecision
from .contracts import ComboReceiptRecord, IssuedFeatureRecord, ReceiptSummaryStats
from .receipt_journal import (
    compute_receipt_stats,
    export_receipts_atomic,
    lookup_issued_feature,
    persist_combo_receipt,
    query_receipt_rows,
)


class ComboFeatReceiptService:
    """Records and summarizes meal combo feature issuance receipts.

    Issuance is idempotent per ``request_id``: a retry never overwrites the
    feature vector, tier or receipt committed by the first successful pack.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def record_issuance(
        self,
        edition: MenuSchemaEdition,
        batch: PackedMealBatch,
        fallback: FallbackDecision,
        leakage_dropped: int,
        psi_score: float,
        cache_epoch: int,
    ) -> ComboReceiptRecord:
        record, _ = persist_combo_receipt(
            db_path=self.db_path,
            edition=edition,
            batch=batch,
            fallback=fallback,
            leakage_dropped=leakage_dropped,
            psi_score=psi_score,
            cache_epoch=cache_epoch,
        )
        return record

    def issue_once(
        self,
        edition: MenuSchemaEdition,
        batch: PackedMealBatch,
        fallback: FallbackDecision,
        leakage_dropped: int,
        psi_score: float,
        cache_epoch: int,
    ) -> tuple[ComboReceiptRecord, bool]:
        """Persist if new; return (receipt, freshly_issued). False marks a retry."""
        return persist_combo_receipt(
            db_path=self.db_path,
            edition=edition,
            batch=batch,
            fallback=fallback,
            leakage_dropped=leakage_dropped,
            psi_score=psi_score,
            cache_epoch=cache_epoch,
        )

    def get_issuance(self, request_id: str) -> IssuedFeatureRecord | None:
        return lookup_issued_feature(self.db_path, request_id=request_id)

    def list_receipts(self, limit: int = 50) -> list[ComboReceiptRecord]:
        return query_receipt_rows(self.db_path, limit=limit)

    def summarize(self, limit: int = 200) -> ReceiptSummaryStats:
        records = self.list_receipts(limit=limit)
        return compute_receipt_stats(records)

    def export_snapshot(self, output_path: str | Path, limit: int = 100) -> dict[str, Any]:
        return export_receipts_atomic(self.db_path, output_path=output_path, limit=limit)
