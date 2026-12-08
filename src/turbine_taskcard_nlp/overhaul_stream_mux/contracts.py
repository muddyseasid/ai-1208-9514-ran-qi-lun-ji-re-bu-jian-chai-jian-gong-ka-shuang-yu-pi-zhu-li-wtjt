"""Contracts for multi-unit overhaul stream multiplexing, bounded buffering, and backpressure."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import (
    LegacyDecodeNotice,
    Utf8DecodeFault,
)
from turbine_taskcard_nlp.card_emit_policy.contracts import (
    EarlyNoteEmission,
    PolicyOutcome,
)
from turbine_taskcard_nlp.desync_step_quarantine.contracts import QuarantineOutcome
from turbine_taskcard_nlp.taskcard_step_fsm.contracts import FsmState
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import SessionStatus


class BackpressureAction(str, Enum):
    REJECT_CHUNK = "REJECT_CHUNK"
    EVICT_STALLED_FRAME = "EVICT_STALLED_FRAME"


class BackpressureError(Exception):
    """Raised when a turbine stream session exceeds its bounded unread byte quota."""

    def __init__(
        self,
        session_id: str,
        buffered_bytes: int,
        incoming_bytes: int,
        limit_bytes: int,
    ) -> None:
        super().__init__(
            f"Session {session_id} backpressure limit exceeded: "
            f"{buffered_bytes} + {incoming_bytes} > {limit_bytes} bytes"
        )
        self.session_id = session_id
        self.buffered_bytes = buffered_bytes
        self.incoming_bytes = incoming_bytes
        self.limit_bytes = limit_bytes


@dataclass(frozen=True)
class MuxConfig:
    max_session_buffer_bytes: int = 65536
    compact_threshold_bytes: int = 4096
    max_line_chars: int = 4096
    max_frame_chars: int = 32768
    max_nesting_depth: int = 4
    allow_gb18030_fallback: bool = False
    backpressure_action: BackpressureAction = BackpressureAction.REJECT_CHUNK

    def validate(self) -> None:
        if self.max_session_buffer_bytes < 128:
            raise ValueError("max_session_buffer_bytes must be >= 128")
        if self.compact_threshold_bytes < 64:
            raise ValueError("compact_threshold_bytes must be >= 64")


@dataclass(frozen=True)
class SessionBufferSnapshot:
    session_id: str
    turbine_unit: str
    manual_id: str
    bound_manual_version: int
    buffered_bytes: int
    total_bytes_ingested: int
    peak_buffer_bytes: int
    fsm_state: FsmState
    bom_stripped: bool
    backpressure_events: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turbine_unit": self.turbine_unit,
            "manual_id": self.manual_id,
            "bound_manual_version": self.bound_manual_version,
            "buffered_bytes": self.buffered_bytes,
            "total_bytes_ingested": self.total_bytes_ingested,
            "peak_buffer_bytes": self.peak_buffer_bytes,
            "fsm_state": self.fsm_state.value,
            "bom_stripped": self.bom_stripped,
            "backpressure_events": self.backpressure_events,
        }


@dataclass(frozen=True)
class ChunkIngestReport:
    session_id: str
    bytes_accepted: int
    early_notes: tuple[EarlyNoteEmission, ...]
    outcomes: tuple[PolicyOutcome, ...]
    quarantines: tuple[QuarantineOutcome, ...]
    utf8_faults: tuple[Utf8DecodeFault, ...]
    legacy_notices: tuple[LegacyDecodeNotice, ...]
    bom_stripped: bool
    fsm_state: FsmState
    session_status: SessionStatus
    watermark: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "bytes_accepted": self.bytes_accepted,
            "early_notes": [e.to_dict() for e in self.early_notes],
            "outcomes": [o.to_dict() for o in self.outcomes],
            "quarantines": [q.to_dict() for q in self.quarantines],
            "utf8_faults": [f.to_dict() for f in self.utf8_faults],
            "legacy_notices": [n.to_dict() for n in self.legacy_notices],
            "bom_stripped": self.bom_stripped,
            "fsm_state": self.fsm_state.value,
            "session_status": self.session_status.value,
            "watermark": self.watermark,
        }


@dataclass(frozen=True)
class ManualPropagationReport:
    manual_id: str
    new_version: int
    invalidated_sessions: tuple[str, ...]
    discarded_partials: tuple[QuarantineOutcome, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "manual_id": self.manual_id,
            "new_version": self.new_version,
            "invalidated_sessions": list(self.invalidated_sessions),
            "discarded_partials": [d.to_dict() for d in self.discarded_partials],
        }
