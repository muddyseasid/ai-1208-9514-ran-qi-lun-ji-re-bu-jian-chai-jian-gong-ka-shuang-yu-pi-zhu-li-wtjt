"""Contracts for desynchronized frame quarantine and next-step stream resynchronization."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from turbine_taskcard_nlp.turbine_card_sqlite.contracts import QuarantineLogEntry


class QuarantineSource(str, Enum):
    UTF8_BRIDGE = "UTF8_BRIDGE"
    STEP_FSM = "STEP_FSM"
    TORQUE_GUARD = "TORQUE_GUARD"
    MANUAL_VERSION = "MANUAL_VERSION"
    BACKPRESSURE = "BACKPRESSURE"
    LEDGER_CONFLICT = "LEDGER_CONFLICT"


class ResyncAction(str, Enum):
    SKIP_TO_NEXT_STEP = "SKIP_TO_NEXT_STEP"
    KEEP_STREAM_OPEN = "KEEP_STREAM_OPEN"
    FREEZE_STALE_SESSION = "FREEZE_STALE_SESSION"
    DROP_BUFFER_OVERFLOW = "DROP_BUFFER_OVERFLOW"


@dataclass(frozen=True)
class QuarantineOutcome:
    entry: QuarantineLogEntry
    source: QuarantineSource
    resync_action: ResyncAction
    resync_anchor_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry": self.entry.to_dict(),
            "source": self.source.value,
            "resync_action": self.resync_action.value,
            "resync_anchor_hint": self.resync_anchor_hint,
        }


@dataclass(frozen=True)
class ResyncStats:
    session_id: str
    total_quarantined: int
    resync_recoveries: int
    last_reason: str
    by_reason: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "total_quarantined": self.total_quarantined,
            "resync_recoveries": self.resync_recoveries,
            "last_reason": self.last_reason,
            "by_reason": dict(self.by_reason),
        }
