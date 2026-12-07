from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from meal_combo_feats.combo_feat_receipt import ComboFeatReceiptService
from meal_combo_feats.combo_seq_encoder import ComboSeqEncoderService
from meal_combo_feats.core import load_meal_defaults
from meal_combo_feats.meal_batch_packer import MealBatchPackerService
from meal_combo_feats.menu_schema_catalog import MenuSchemaCatalogService
from meal_combo_feats.order_watermark_guard import OrderWatermarkGuardService
from meal_combo_feats.rush_timeout_fallback import RushTimeoutFallbackService
from meal_combo_feats.store_prior_registry import StorePriorRegistryService
from meal_combo_feats.taste_psi_monitor import TastePsiMonitorService


class MealComboFeaturePipeline:
    """Top-level orchestrator linking menu schema versioning with lunch-rush feature serving."""

    def __init__(self, db_path: str | Path, config_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.defaults = load_meal_defaults(config_path)
        self.catalog = MenuSchemaCatalogService(self.db_path)
        self.watermark_guard = OrderWatermarkGuardService(
            skew_guard_ms=int(self.defaults.get("skew_guard_ms", 500)),
        )
        self.seq_encoder = ComboSeqEncoderService(
            welford_eps=float(self.defaults.get("welford_eps", 1e-8)),
            max_seq_len=int(self.defaults.get("max_seq_len", 16)),
        )
        self.psi_monitor = TastePsiMonitorService(
            psi_threshold=float(self.defaults.get("psi_alert_threshold", 0.25)),
            psi_epsilon=float(self.defaults.get("psi_epsilon", 1e-6)),
        )
        # Durable store priors survive restarts but are keyed by schema_digest,
        # so an old prior can never backfill a new-edition order.
        self.prior_registry = StorePriorRegistryService(self.db_path)
        self.fallback_router = RushTimeoutFallbackService(
            default_deadline_ms=float(self.defaults.get("rush_deadline_ms", 25.0)),
            db_path=self.db_path,
            prior_registry=self.prior_registry,
        )
        self.batch_packer = MealBatchPackerService(
            max_steps=min(8, int(self.defaults.get("max_seq_len", 16))),
        )
        self.receipts = ComboFeatReceiptService(self.db_path)
        self.catalog.ensure_seeded()

    def propagate_digest(self, schema_digest: str) -> dict[str, bool]:
        """Invalidate downstream caches when menu schema_digest changes."""
        return {
            "combo_seq_encoder": self.seq_encoder.invalidate_on_digest(schema_digest),
            "taste_psi_monitor": self.psi_monitor.invalidate_on_digest(schema_digest),
            "meal_batch_packer": self.batch_packer.invalidate_on_digest(schema_digest),
        }

    def publish_menu_edition(
        self,
        edition_payload: dict[str, Any],
        expected_revision: int | None,
        activate: bool = True,
    ) -> dict[str, Any]:
        result = self.catalog.publish_edition(
            edition_payload=edition_payload,
            expected_revision=expected_revision,
            activate=activate,
        )
        invalidated = self.propagate_digest(result.edition.schema_digest)
        out = result.to_dict()
        out["cache_invalidations"] = invalidated
        return out

    def register_store_prior(self, store_id: str, prior_vector: list[float]) -> dict[str, Any]:
        """Durably bind a store prior to the currently active edition digest."""
        edition = self.catalog.get_active_edition()
        record = self.prior_registry.register_prior(
            store_id=store_id,
            edition=edition,
            prior_vector=prior_vector,
        )
        return record.to_dict()

    def _build_replay_response(self, issuance: Any) -> dict[str, Any]:
        """Reconstruct the response for a retried request solely from its immutable issuance."""
        stored = issuance.to_dict()
        return {
            "request_id": stored["request_id"],
            "edition_id": stored["edition_id"],
            "schema_digest": stored["schema_digest"],
            "idempotent_replay": True,
            "replay_reason": "FEATURE_ALREADY_ISSUED_RETRY_FROZEN",
            "fallback": {
                "request_id": stored["request_id"],
                "store_id": stored["store_id"],
                "schema_digest": stored["schema_digest"],
                "downgrade_mask": stored["downgrade_mask"],
                "is_degraded": bool(stored["downgrade_mask"] & 7),
                "fallback_tier": stored["fallback_tier"],
                "resolved_vector": list(stored["feature_vector"]),
            },
            "packed_batch": {
                "batch_id": stored["batch_id"],
                "edition_id": stored["edition_id"],
                "schema_digest": stored["schema_digest"],
                "rows": [
                    {
                        "request_id": stored["request_id"],
                        "valid_row": True,
                        "downgrade_mask": stored["downgrade_mask"],
                        "feature_vector": list(stored["feature_vector"]),
                    }
                ],
            },
            "receipt": {
                "event_seq": stored["event_seq"],
                "request_id": stored["request_id"],
                "store_id": stored["store_id"],
                "edition_id": stored["edition_id"],
                "schema_digest": stored["schema_digest"],
                "downgrade_mask": stored["downgrade_mask"],
                "fallback_tier": stored["fallback_tier"],
                "feature_vector": list(stored["feature_vector"]),
                "recorded_at_ms": stored["issued_at_ms"],
            },
            "issued_feature": stored,
        }

    def process_request(
        self,
        request_payload: dict[str, Any],
        target_batch_size: int = 1,
    ) -> dict[str, Any]:
        req_id = str(request_payload.get("request_id") or "req_anon")

        # Idempotency guard: once a request has been packed and its receipt
        # issued, any retry returns the frozen issuance verbatim. Late clicks
        # carried by the retry and any menu republish cannot alter it.
        already_issued = self.receipts.get_issuance(req_id)
        if already_issued is not None:
            return self._build_replay_response(already_issued)

        store_id = str(request_payload.get("store_id") or "store_default")
        cutoff_ts = int(request_payload.get("order_cutoff_ts") or 1733371200000)
        elapsed_ms = float(request_payload.get("elapsed_ms") or 5.0)
        deadline_ms = request_payload.get("deadline_ms")
        raw_clicks = list(request_payload.get("clicks") or [])
        target_edition = request_payload.get("target_edition")

        if target_edition:
            edition = self.catalog.get_edition(str(target_edition))
        else:
            edition = self.catalog.get_active_edition()

        bridged_clicks, bridged_count = self.catalog.bridge_clicks(raw_clicks, edition=edition)
        wm_report = self.watermark_guard.filter_request_clicks(
            request_id=req_id,
            raw_clicks=bridged_clicks,
            order_cutoff_ts=cutoff_ts,
        )
        seq_feats = self.seq_encoder.encode_sequence(
            request_id=req_id,
            events=wm_report.accepted_events,
            edition=edition,
            order_cutoff_ts=cutoff_ts,
        )
        psi_report = self.psi_monitor.evaluate_window(
            edition=edition,
            observed_items=bridged_clicks,
        )
        fallback = self.fallback_router.resolve_fallback(
            request_id=req_id,
            store_id=store_id,
            live_vector=seq_feats.summary_vector,
            seq_len=seq_feats.seq_len,
            elapsed_ms=elapsed_ms,
            psi_report=psi_report,
            edition=edition,
            deadline_ms=float(deadline_ms) if deadline_ms is not None else None,
            bridged_fields_count=bridged_count,
        )
        packed = self.batch_packer.pack_batch(
            batch_id=f"batch_{req_id}_{edition.revision}",
            edition=edition,
            sequences=[seq_feats],
            fallbacks=[fallback],
            target_batch_size=target_batch_size,
        )
        receipt, freshly_issued = self.receipts.issue_once(
            edition=edition,
            batch=packed,
            fallback=fallback,
            leakage_dropped=wm_report.leakage_dropped_count,
            psi_score=psi_report.psi_score,
            cache_epoch=self.batch_packer.cache_epoch,
        )
        return {
            "request_id": req_id,
            "edition_id": edition.edition_id,
            "schema_digest": edition.schema_digest,
            "idempotent_replay": not freshly_issued,
            "bridged_fields_count": bridged_count,
            "watermark": wm_report.to_dict(),
            "sequence_features": seq_feats.to_dict(),
            "taste_psi": psi_report.to_dict(),
            "fallback": fallback.to_dict(),
            "packed_batch": packed.to_dict(),
            "receipt": receipt.to_dict(),
        }

    def check_parity(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        req_id = str(request_payload.get("request_id") or "req_parity")
        store_id = str(request_payload.get("store_id") or "store_default")
        cutoff_ts = int(request_payload.get("order_cutoff_ts") or 1733371200000)
        elapsed_ms = float(request_payload.get("elapsed_ms") or 5.0)
        raw_clicks = list(request_payload.get("clicks") or [])
        edition = self.catalog.get_active_edition()
        bridged_clicks, bridged_count = self.catalog.bridge_clicks(raw_clicks, edition=edition)
        wm = self.watermark_guard.filter_request_clicks(req_id, bridged_clicks, cutoff_ts)
        seq = self.seq_encoder.encode_sequence(req_id, wm.accepted_events, edition, cutoff_ts)
        psi = self.psi_monitor.evaluate_window(edition, bridged_clicks)
        fb = self.fallback_router.resolve_fallback(
            req_id, store_id, seq.summary_vector, seq.seq_len, elapsed_ms, psi, edition, bridged_fields_count=bridged_count
        )
        parity = self.batch_packer.check_parity_batch1_vs_batch8(edition, seq, fb)
        return parity.to_dict()


def load_sample_json(filename: str) -> Any:
    root = Path(__file__).resolve().parents[2]
    sample_path = root / "sample_data" / filename
    return json.loads(sample_path.read_text(encoding="utf-8"))


def build_pipeline(db_path: str | Path | None = None) -> MealComboFeaturePipeline:
    target = Path(db_path or os.environ.get("MEAL_DB_PATH") or "./meal_combo.db")
    return MealComboFeaturePipeline(target)


__all__ = [
    "MealComboFeaturePipeline",
    "build_pipeline",
    "load_sample_json",
]
