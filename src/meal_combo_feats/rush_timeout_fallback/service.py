from __future__ import annotations

from pathlib import Path
from typing import Sequence

from meal_combo_feats.menu_schema_catalog.contracts import MenuSchemaEdition
from meal_combo_feats.store_prior_registry import (
    SOURCE_MANUAL,
    StorePriorRegistryService,
    StorePriorRecord,
)
from meal_combo_feats.taste_psi_monitor.contracts import TastePsiReport
from .contracts import FallbackDecision
from .fallback_router import evaluate_rush_fallback


class RushTimeoutFallbackService:
    """Routes lunch-rush requests into healthy or explicitly flagged fallback tiers.

    Store priors are resolved through a durable, ``schema_digest``-bound registry
    so they survive service restarts but never cross a menu version boundary.
    """

    def __init__(
        self,
        default_deadline_ms: float = 25.0,
        db_path: str | Path | None = None,
        prior_registry: StorePriorRegistryService | None = None,
    ) -> None:
        self.default_deadline_ms = float(default_deadline_ms)
        self._store_overrides: dict[str, list[float]] = {}
        if prior_registry is not None:
            self.prior_registry = prior_registry
        elif db_path is not None:
            self.prior_registry = StorePriorRegistryService(Path(db_path))
        else:
            self.prior_registry = None

    def register_store_prior(
        self,
        store_id: str,
        prior_vector: Sequence[float],
        edition: MenuSchemaEdition | None = None,
    ) -> StorePriorRecord | None:
        """Register a store prior.

        With an edition, the prior is durably persisted and bound to that
        edition's ``schema_digest``. Without one (legacy in-process mode), the
        override is kept only in memory for the lifetime of this service.
        """
        vec = [float(x) for x in prior_vector[:5]]
        while len(vec) < 5:
            vec.append(0.0)
        if edition is None or self.prior_registry is None:
            self._store_overrides[store_id] = vec
            return None
        return self.prior_registry.register_prior(
            store_id=store_id,
            edition=edition,
            prior_vector=vec,
            source=SOURCE_MANUAL,
        )

    def _resolve_prior_vector(
        self,
        store_id: str,
        edition: MenuSchemaEdition,
    ) -> tuple[list[float] | None, str]:
        """Return (vector, provenance) where vector is None for deterministic synth."""
        if store_id in self._store_overrides:
            return list(self._store_overrides[store_id]), "MEMORY_OVERRIDE"
        if self.prior_registry is not None:
            record = self.prior_registry.get_prior(store_id, edition)
            if record is not None:
                return list(record.prior_vector), f"REGISTRY:{record.source}"
        return None, "DETERMINISTIC_SYNTH"

    def resolve_fallback(
        self,
        request_id: str,
        store_id: str,
        live_vector: Sequence[float],
        seq_len: int,
        elapsed_ms: float,
        psi_report: TastePsiReport,
        edition: MenuSchemaEdition,
        deadline_ms: float | None = None,
        bridged_fields_count: int = 0,
    ) -> FallbackDecision:
        budget = self.default_deadline_ms if deadline_ms is None else float(deadline_ms)
        prior_vec, provenance = self._resolve_prior_vector(store_id, edition)
        decision = evaluate_rush_fallback(
            request_id=request_id,
            store_id=store_id,
            live_vector=live_vector,
            seq_len=seq_len,
            elapsed_ms=elapsed_ms,
            deadline_ms=budget,
            psi_report=psi_report,
            edition=edition,
            bridged_fields_count=bridged_fields_count,
            registered_prior_vector=prior_vec,
        )
        if decision.is_degraded and provenance != "DETERMINISTIC_SYNTH":
            reasons = list(decision.reasons) + [f"STORE_PRIOR_SOURCE({provenance})"]
            if provenance == "MEMORY_OVERRIDE" and decision.fallback_tier.startswith("TIER_3"):
                tier = "TIER_3_REGISTERED_STORE_PRIOR"
            else:
                tier = decision.fallback_tier
            return FallbackDecision(
                request_id=decision.request_id,
                store_id=decision.store_id,
                schema_digest=decision.schema_digest,
                downgrade_mask=decision.downgrade_mask,
                is_degraded=decision.is_degraded,
                fallback_tier=tier,
                resolved_vector=list(decision.resolved_vector),
                reasons=reasons,
                elapsed_ms=decision.elapsed_ms,
                deadline_ms=decision.deadline_ms,
                slot_arbitrations=list(decision.slot_arbitrations),
                live_slots_retained=decision.live_slots_retained,
                prior_slots_applied=decision.prior_slots_applied,
                late_click_cutoff=decision.late_click_cutoff,
                arbitration_deadline_ms=decision.arbitration_deadline_ms,
            )
        return decision
