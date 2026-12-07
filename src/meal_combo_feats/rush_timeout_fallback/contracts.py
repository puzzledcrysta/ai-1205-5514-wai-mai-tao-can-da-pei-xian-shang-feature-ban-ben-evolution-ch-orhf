from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BIT_RUSH_TIMEOUT = 1
BIT_PSI_DRIFT = 2
BIT_EMPTY_SEQ = 4
BIT_SCHEMA_BRIDGE = 8

# Provenance of each of the 5 feature slots after the deadline arbitration.
SLOT_SOURCE_LIVE = "LIVE"
SLOT_SOURCE_STORE_PRIOR = "STORE_PRIOR"

# Minimum number of watermark-accepted clicks for a live slot to be considered
# sufficiently supported to survive a rush-timeout arbitration.
MIN_CLICKS_FOR_LIVE_SLOT = 2


@dataclass(frozen=True)
class SlotArbitration:
    """Per-slot verdict produced by the rush-deadline arbiter."""

    slot_index: int
    source: str
    live_value: float
    resolved_value: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_index": self.slot_index,
            "source": self.source,
            "live_value": self.live_value,
            "resolved_value": self.resolved_value,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FallbackDecision:
    request_id: str
    store_id: str
    schema_digest: str
    downgrade_mask: int
    is_degraded: bool
    fallback_tier: str
    resolved_vector: list[float]
    reasons: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    deadline_ms: float = 25.0
    slot_arbitrations: list[SlotArbitration] = field(default_factory=list)
    live_slots_retained: int = 0
    prior_slots_applied: int = 0
    late_click_cutoff: bool = False
    arbitration_deadline_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "store_id": self.store_id,
            "schema_digest": self.schema_digest,
            "downgrade_mask": self.downgrade_mask,
            "is_degraded": self.is_degraded,
            "fallback_tier": self.fallback_tier,
            "resolved_vector": list(self.resolved_vector),
            "reasons": list(self.reasons),
            "elapsed_ms": self.elapsed_ms,
            "deadline_ms": self.deadline_ms,
            "slot_arbitrations": [s.to_dict() for s in self.slot_arbitrations],
            "live_slots_retained": self.live_slots_retained,
            "prior_slots_applied": self.prior_slots_applied,
            "late_click_cutoff": self.late_click_cutoff,
            "arbitration_deadline_ms": self.arbitration_deadline_ms,
        }
