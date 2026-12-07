from __future__ import annotations

import hashlib
from typing import Sequence

from meal_combo_feats.menu_schema_catalog.contracts import MenuSchemaEdition
from meal_combo_feats.taste_psi_monitor.contracts import TastePsiReport
from .contracts import (
    BIT_EMPTY_SEQ,
    BIT_PSI_DRIFT,
    BIT_RUSH_TIMEOUT,
    BIT_SCHEMA_BRIDGE,
    SLOT_SOURCE_LIVE,
    SLOT_SOURCE_STORE_PRIOR,
    FallbackDecision,
    SlotArbitration,
)

# Per-slot minimum number of watermark-accepted clicks for the live feature to
# be trustworthy. Z-score slots (price/kcal) and the taste-entropy slot need at
# least two observations for a meaningful distribution; simple ratio slots
# (spicy share, drink-pair rate) are well-defined from a single event.
SLOT_MIN_CLICKS: tuple[int, int, int, int, int] = (2, 2, 1, 2, 1)
SLOT_NAMES: tuple[str, str, str, str, str] = (
    "norm_price_z",
    "norm_calorie_z",
    "spicy_ratio",
    "combo_affinity_entropy",
    "drink_pair_rate",
)


def synthesize_store_prior_vector(store_id: str, edition: MenuSchemaEdition) -> list[float]:
    """Build deterministic store-level fallback 5-D feature vector from active edition."""
    seed = f"{edition.schema_digest}:{store_id}".encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    jitter_price = ((digest[0] / 255.0) - 0.5) * 0.25
    jitter_kcal = ((digest[1] / 255.0) - 0.5) * 0.25
    spicy_base = float(edition.taste_histogram.get("spicy", 0.25))
    savory_base = float(edition.taste_histogram.get("savory", 0.35))
    entropy_prior = round(0.85 + 0.35 * savory_base, 6)
    drink_prior = round(0.32 + 0.15 * (digest[2] / 255.0), 6)
    return [
        round(jitter_price, 6),
        round(jitter_kcal, 6),
        round(spicy_base, 6),
        entropy_prior,
        drink_prior,
    ]


def blend_with_prior(
    live_vector: Sequence[float],
    prior_vector: Sequence[float],
    live_weight: float,
) -> list[float]:
    w = max(0.0, min(1.0, float(live_weight)))
    out: list[float] = []
    for lv, pv in zip(live_vector, prior_vector):
        out.append(round(w * float(lv) + (1.0 - w) * float(pv), 8))
    return out


def arbitrate_timeout_slots(
    live_vector: Sequence[float],
    prior_vector: Sequence[float],
    seq_len: int,
) -> tuple[list[float], list[SlotArbitration], int, int]:
    """Decide per slot whether already-computed live features are sufficient.

    A slot keeps its live value only when the accepted click sequence reaches
    the slot-specific support threshold. Every unsupported slot is filled from
    the deterministic store prior instead of silently emitting a weak zero.
    Clicks that arrive after this arbitration cannot change the verdict.
    """
    resolved: list[float] = []
    arbitrations: list[SlotArbitration] = []
    live_retained = 0
    prior_applied = 0
    for idx in range(5):
        live_val = round(float(live_vector[idx]), 8) if idx < len(live_vector) else 0.0
        prior_val = round(float(prior_vector[idx]), 8) if idx < len(prior_vector) else 0.0
        required = SLOT_MIN_CLICKS[idx]
        if seq_len >= required:
            resolved.append(live_val)
            arbitrations.append(
                SlotArbitration(
                    slot_index=idx,
                    source=SLOT_SOURCE_LIVE,
                    live_value=live_val,
                    resolved_value=live_val,
                    reason=f"LIVE_SUPPORTED(seq_len={seq_len}>={required},slot={SLOT_NAMES[idx]})",
                )
            )
            live_retained += 1
        else:
            resolved.append(prior_val)
            arbitrations.append(
                SlotArbitration(
                    slot_index=idx,
                    source=SLOT_SOURCE_STORE_PRIOR,
                    live_value=live_val,
                    resolved_value=prior_val,
                    reason=f"INSUFFICIENT_CLICKS(seq_len={seq_len}<{required},slot={SLOT_NAMES[idx]})",
                )
            )
            prior_applied += 1
    return resolved, arbitrations, live_retained, prior_applied


def evaluate_rush_fallback(
    request_id: str,
    store_id: str,
    live_vector: Sequence[float],
    seq_len: int,
    elapsed_ms: float,
    deadline_ms: float,
    psi_report: TastePsiReport,
    edition: MenuSchemaEdition,
    bridged_fields_count: int = 0,
    registered_prior_vector: Sequence[float] | None = None,
) -> FallbackDecision:
    """Apply lunch-rush latency deadline, PSI drift, and empty-seq fallback with bitmask."""
    mask = 0
    reasons: list[str] = []

    if elapsed_ms > deadline_ms:
        mask |= BIT_RUSH_TIMEOUT
        reasons.append(f"RUSH_TIMEOUT({elapsed_ms:.2f}ms>{deadline_ms:.2f}ms)")

    if psi_report.drift_alert:
        mask |= BIT_PSI_DRIFT
        reasons.append(f"TASTE_PSI_DRIFT({psi_report.psi_score:.4f})")

    if seq_len <= 0:
        mask |= BIT_EMPTY_SEQ
        reasons.append("EMPTY_CLICK_SEQUENCE")

    if bridged_fields_count > 0:
        mask |= BIT_SCHEMA_BRIDGE
        reasons.append(f"LEGACY_OPERATOR_BRIDGED({bridged_fields_count})")

    prior_vec = (
        [float(x) for x in registered_prior_vector[:5]]
        if registered_prior_vector is not None
        else synthesize_store_prior_vector(store_id, edition)
    )
    while len(prior_vec) < 5:
        prior_vec.append(0.0)
    padded_live = list(live_vector[:5])
    while len(padded_live) < 5:
        padded_live.append(0.0)

    slot_arbitrations: list[SlotArbitration] = []
    live_retained = 0
    prior_applied = 0
    late_click_cutoff = False

    if mask & BIT_RUSH_TIMEOUT:
        late_click_cutoff = True
        resolved, slot_arbitrations, live_retained, prior_applied = arbitrate_timeout_slots(
            live_vector=padded_live,
            prior_vector=prior_vec,
            seq_len=seq_len,
        )
        if live_retained >= 5:
            tier = "TIER_3_TIMEOUT_LIVE_RETAINED"
        elif live_retained > 0:
            tier = "TIER_3_TIMEOUT_PARTIAL_LIVE"
            reasons.append(f"PARTIAL_ARBITRATION(live={live_retained},prior={prior_applied})")
        else:
            tier = "TIER_3_TIMEOUT_STORE_PRIOR"
            reasons.append("NO_SLOT_SUPPORTED_FULL_STORE_PRIOR")
    elif mask & BIT_EMPTY_SEQ:
        tier = "TIER_2_COLD_START_STORE_PRIOR"
        resolved = list(prior_vec)
    elif mask & BIT_PSI_DRIFT:
        tier = "TIER_1_DRIFT_DAMPED_BLEND"
        resolved = blend_with_prior(padded_live, prior_vec, live_weight=0.35)
    elif mask & BIT_SCHEMA_BRIDGE:
        tier = "TIER_0_BRIDGED_LIVE"
        resolved = [round(float(v), 8) for v in padded_live]
    else:
        tier = "TIER_0_HEALTHY_LIVE"
        resolved = [round(float(v), 8) for v in padded_live]

    is_degraded = bool(mask & (BIT_RUSH_TIMEOUT | BIT_PSI_DRIFT | BIT_EMPTY_SEQ))
    return FallbackDecision(
        request_id=request_id,
        store_id=store_id,
        schema_digest=edition.schema_digest,
        downgrade_mask=mask,
        is_degraded=is_degraded,
        fallback_tier=tier,
        resolved_vector=resolved,
        reasons=reasons,
        elapsed_ms=float(elapsed_ms),
        deadline_ms=float(deadline_ms),
        slot_arbitrations=slot_arbitrations,
        live_slots_retained=live_retained,
        prior_slots_applied=prior_applied,
        late_click_cutoff=late_click_cutoff,
        arbitration_deadline_ms=float(deadline_ms) if late_click_cutoff else None,
    )
