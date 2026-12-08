"""Contracts for early-emit vs buffered-validation arbitration and step sign-off."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import OffsetSpan
from turbine_taskcard_nlp.desync_step_quarantine.contracts import QuarantineOutcome
from turbine_taskcard_nlp.torque_step_guard.contracts import GuardDecision
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import SignedStepRecord


class EmitDisposition(str, Enum):
    EARLY_NOTE_EMITTED = "EARLY_NOTE_EMITTED"
    BUFFERED_PENDING = "BUFFERED_PENDING"
    COMMITTED_SIGNED_CARD = "COMMITTED_SIGNED_CARD"
    REPLAY_DEDUPLICATED = "REPLAY_DEDUPLICATED"
    QUARANTINED_REJECTED = "QUARANTINED_REJECTED"
    BLOCKED_STALE_MANUAL = "BLOCKED_STALE_MANUAL"


@dataclass(frozen=True)
class EarlyNoteEmission:
    session_id: str
    manual_version: int
    step_code: str
    component: str
    lang: str
    text: str
    span: OffsetSpan
    disposition: EmitDisposition = EmitDisposition.EARLY_NOTE_EMITTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "manual_version": self.manual_version,
            "step_code": self.step_code,
            "component": self.component,
            "lang": self.lang,
            "text": self.text,
            "span": self.span.to_dict(),
            "disposition": self.disposition.value,
        }


@dataclass(frozen=True)
class PolicyOutcome:
    disposition: EmitDisposition
    step_code: str
    signed_record: Optional[SignedStepRecord]
    quarantine: Optional[QuarantineOutcome]
    guard_decision: Optional[GuardDecision]
    deduplicated: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "disposition": self.disposition.value,
            "step_code": self.step_code,
            "signed_record": self.signed_record.to_dict() if self.signed_record else None,
            "quarantine": self.quarantine.to_dict() if self.quarantine else None,
            "guard_decision": self.guard_decision.to_dict() if self.guard_decision else None,
            "deduplicated": self.deduplicated,
            "detail": self.detail,
        }
