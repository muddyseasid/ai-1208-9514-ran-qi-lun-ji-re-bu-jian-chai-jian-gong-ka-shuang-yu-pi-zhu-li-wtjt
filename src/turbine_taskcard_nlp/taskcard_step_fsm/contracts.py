"""Contracts for the four-state sequential taskcard step state machine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import OffsetSpan


class FsmState(str, Enum):
    IDLE = "IDLE"
    STEP_HEADER = "STEP_HEADER"
    EN_SOURCE = "EN_SOURCE"
    ZH_ANNOTATION = "ZH_ANNOTATION"
    CHECKPOINT_VERIFY = "CHECKPOINT_VERIFY"
    DESYNC = "DESYNC"


class StepKind(str, Enum):
    NOTE = "NOTE"
    TORQUE = "TORQUE"
    CLEARANCE = "CLEARANCE"
    INSPECTION = "INSPECTION"


class WitnessLevel(str, Enum):
    INFO = "INFO"
    QA = "QA"
    WITNESS = "WITNESS"
    HOLD = "HOLD"


class AnomalyCode(str, Enum):
    FSM_ILLEGAL_TRANSITION = "FSM_ILLEGAL_TRANSITION"
    FSM_TRUNCATED_EOF = "FSM_TRUNCATED_EOF"
    FSM_FRAME_OVERFLOW = "FSM_FRAME_OVERFLOW"
    FSM_MISSING_BILINGUAL = "FSM_MISSING_BILINGUAL"
    FSM_LEX_ERROR = "FSM_LEX_ERROR"
    FSM_DUPLICATE_SECTION = "FSM_DUPLICATE_SECTION"
    FSM_STALE_DISCARDED = "FSM_STALE_DISCARDED"


@dataclass(frozen=True)
class TorqueReadingRaw:
    raw_val: str
    raw_unit: str
    raw_tol: str
    seq_slot: str
    span: OffsetSpan
    raw_phase: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_val": self.raw_val,
            "raw_unit": self.raw_unit,
            "raw_tol": self.raw_tol,
            "seq_slot": self.seq_slot,
            "raw_phase": self.raw_phase,
            "span": self.span.to_dict(),
        }


@dataclass(frozen=True)
class CheckpointTag:
    code: str
    witness: WitnessLevel
    span: OffsetSpan

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "witness": self.witness.value,
            "span": self.span.to_dict(),
        }


@dataclass(frozen=True)
class SegmentReadyEvent:
    session_id: str
    manual_version: int
    step_code: str
    step_major: int
    step_minor: int
    step_kind: StepKind
    component: str
    lang: str
    text: str
    span: OffsetSpan

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "manual_version": self.manual_version,
            "step_code": self.step_code,
            "step_major": self.step_major,
            "step_minor": self.step_minor,
            "step_kind": self.step_kind.value,
            "component": self.component,
            "lang": self.lang,
            "text": self.text,
            "span": self.span.to_dict(),
        }


@dataclass(frozen=True)
class StepFrameDraft:
    session_id: str
    manual_version: int
    step_code: str
    step_major: int
    step_minor: int
    step_kind: StepKind
    component: str
    idempotency_key: str
    en_text: str
    zh_text: str
    en_span: Optional[OffsetSpan]
    zh_span: Optional[OffsetSpan]
    torque_readings: tuple[TorqueReadingRaw, ...]
    checkpoints: tuple[CheckpointTag, ...]
    frame_span: OffsetSpan
    raw_char_count: int
    attributes: dict[str, str] = field(default_factory=dict)

    @property
    def is_complete_bilingual(self) -> bool:
        return bool(self.en_text.strip()) and bool(self.zh_text.strip())

    @property
    def highest_witness(self) -> WitnessLevel:
        order = {
            WitnessLevel.INFO: 0,
            WitnessLevel.QA: 1,
            WitnessLevel.WITNESS: 2,
            WitnessLevel.HOLD: 3,
        }
        best = WitnessLevel.INFO
        for cp in self.checkpoints:
            if order[cp.witness] > order[best]:
                best = cp.witness
        return best

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "manual_version": self.manual_version,
            "step_code": self.step_code,
            "step_major": self.step_major,
            "step_minor": self.step_minor,
            "step_kind": self.step_kind.value,
            "component": self.component,
            "idempotency_key": self.idempotency_key,
            "en_text": self.en_text,
            "zh_text": self.zh_text,
            "torque_readings": [t.to_dict() for t in self.torque_readings],
            "checkpoints": [c.to_dict() for c in self.checkpoints],
            "frame_span": self.frame_span.to_dict(),
            "raw_char_count": self.raw_char_count,
            "is_complete_bilingual": self.is_complete_bilingual,
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class FsmAnomaly:
    code: AnomalyCode
    state: FsmState
    step_code: str
    detail: str
    span: OffsetSpan
    raw_excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "state": self.state.value,
            "step_code": self.step_code,
            "detail": self.detail,
            "span": self.span.to_dict(),
            "raw_excerpt": self.raw_excerpt,
        }


@dataclass(frozen=True)
class FsmFeedResult:
    segments: tuple[SegmentReadyEvent, ...]
    drafts: tuple[StepFrameDraft, ...]
    anomalies: tuple[FsmAnomaly, ...]
    current_state: FsmState
