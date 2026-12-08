"""Contracts for step-number continuation, torque unit conversion, and manual version checks."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Optional

from turbine_taskcard_nlp.turbine_card_sqlite.contracts import StepTimingTag


class GuardVerdictCode(str, Enum):
    OK = "OK"
    STEP_SEQUENCE_GAP = "STEP_SEQUENCE_GAP"
    STEP_TOO_LATE = "STEP_TOO_LATE"
    DUPLICATE_STEP_CODE = "DUPLICATE_STEP_CODE"
    INVALID_CHAPTER = "INVALID_CHAPTER"
    STALE_MANUAL_VERSION = "STALE_MANUAL_VERSION"
    BILINGUAL_INCOMPLETE = "BILINGUAL_INCOMPLETE"
    BILINGUAL_TORQUE_MISMATCH = "BILINGUAL_TORQUE_MISMATCH"
    MISSING_TORQUE_BLOCK = "MISSING_TORQUE_BLOCK"
    UNSUPPORTED_TORQUE_UNIT = "UNSUPPORTED_TORQUE_UNIT"
    INVALID_TORQUE_VALUE = "INVALID_TORQUE_VALUE"
    TORQUE_OUT_OF_SPEC = "TORQUE_OUT_OF_SPEC"
    TOLERANCE_OUT_OF_SPEC = "TOLERANCE_OUT_OF_SPEC"
    MISSING_HOLD_WITNESS = "MISSING_HOLD_WITNESS"
    # Component has no entry in the bound manual revision -> cannot sign.
    UNKNOWN_COMPONENT = "UNKNOWN_COMPONENT"
    # CLEARANCE / 间隙 measurement lacks a WITNESS or HOLD checkpoint.
    MISSING_CLEARANCE_WITNESS = "MISSING_CLEARANCE_WITNESS"
    # Legacy card force value cannot be classified as pre- or final tightening.
    TORQUE_PHASE_AMBIGUOUS = "TORQUE_PHASE_AMBIGUOUS"
    INVALID_TORQUE_PHASE = "INVALID_TORQUE_PHASE"


class TorquePhase(str, Enum):
    PRE = "PRE"
    FINAL = "FINAL"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class CanonicalTorque:
    raw_value: str
    raw_unit: str
    value_nm: Decimal
    tolerance_pct: Decimal
    seq_slot: str
    phase: str = TorquePhase.FINAL.value

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
            "value_nm": str(self.value_nm),
            "tolerance_pct": str(self.tolerance_pct),
            "seq_slot": self.seq_slot,
            "phase": self.phase,
        }


@dataclass(frozen=True)
class StepSequenceCheck:
    expected_next: tuple[int, int]
    actual: tuple[int, int]
    timing_tag: StepTimingTag
    gap_steps: int
    late_lag_steps: int
    valid: bool
    verdict: GuardVerdictCode
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "expected_next": f"{self.expected_next[0]:02d}.{self.expected_next[1]:02d}",
            "actual": f"{self.actual[0]:02d}.{self.actual[1]:02d}",
            "timing_tag": self.timing_tag.value,
            "gap_steps": self.gap_steps,
            "late_lag_steps": self.late_lag_steps,
            "valid": self.valid,
            "verdict": self.verdict.value,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class GuardDecision:
    accepted: bool
    verdict: GuardVerdictCode
    timing_tag: StepTimingTag
    detail: str
    canonical_torque: Optional[CanonicalTorque]
    sequence_check: StepSequenceCheck
    bilingual_numbers_checked: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "verdict": self.verdict.value,
            "timing_tag": self.timing_tag.value,
            "detail": self.detail,
            "canonical_torque": self.canonical_torque.to_dict() if self.canonical_torque else None,
            "sequence_check": self.sequence_check.to_dict(),
            "bilingual_numbers_checked": list(self.bilingual_numbers_checked),
        }
