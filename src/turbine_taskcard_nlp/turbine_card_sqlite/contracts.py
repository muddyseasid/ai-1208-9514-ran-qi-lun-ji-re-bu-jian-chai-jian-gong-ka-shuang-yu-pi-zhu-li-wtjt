"""SQLite WAL ledger contracts for turbine overhaul taskcards."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Optional


class SessionStatus(str, Enum):
    ACTIVE = "ACTIVE"
    STALE_MANUAL = "STALE_MANUAL"
    CLOSED = "CLOSED"


class StepTimingTag(str, Enum):
    ON_TIME = "ON_TIME"
    LATE_WINDOW = "LATE_WINDOW"
    REPLAY_DEDUP = "REPLAY_DEDUP"


class LedgerError(Exception):
    """Base error raised by the persistent taskcard ledger."""


class OptimisticLockError(LedgerError):
    """Raised when a session update collides with a newer revision sequence."""


class StaleManualVersionError(LedgerError):
    """Raised when a session or draft references an inactive manual version."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency key is reused for a different step payload."""


class ManualNotFoundError(LedgerError):
    """Raised when the requested manual identifier or version does not exist."""


class SessionNotFoundError(LedgerError):
    """Raised when the requested overhaul session does not exist."""


@dataclass(frozen=True)
class TorqueSpecBand:
    min_nm: Decimal
    max_nm: Decimal
    max_tolerance_pct: Decimal
    require_hold: bool = False
    # Pre-tightening (预紧) band. When absent, a reading below ``min_nm`` that
    # is positively identified as a pre-tightening pass is still accepted, but
    # it must never exceed ``max_nm`` (which would mean prior over-torque).
    pre_min_nm: Optional[Decimal] = None
    pre_max_nm: Optional[Decimal] = None
    # Legacy workcards often cannot distinguish pre- from final tightening.
    # ``allow_legacy_phase_ambiguity`` lets an unlabelled reading below the
    # final lower bound be treated as a pre-tightening pass instead of being
    # rejected outright; it still must not exceed ``max_nm``.
    allow_legacy_phase_ambiguity: bool = True

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "min_nm": str(self.min_nm),
            "max_nm": str(self.max_nm),
            "max_tolerance_pct": str(self.max_tolerance_pct),
            "require_hold": self.require_hold,
        }
        if self.pre_min_nm is not None:
            payload["pre_min_nm"] = str(self.pre_min_nm)
        if self.pre_max_nm is not None:
            payload["pre_max_nm"] = str(self.pre_max_nm)
        if not self.allow_legacy_phase_ambiguity:
            payload["allow_legacy_phase_ambiguity"] = False
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TorqueSpecBand":
        pre_min = payload.get("pre_min_nm")
        pre_max = payload.get("pre_max_nm")
        return cls(
            min_nm=Decimal(str(payload["min_nm"])),
            max_nm=Decimal(str(payload["max_nm"])),
            max_tolerance_pct=Decimal(str(payload["max_tolerance_pct"])),
            require_hold=bool(payload.get("require_hold", False)),
            pre_min_nm=Decimal(str(pre_min)) if pre_min is not None else None,
            pre_max_nm=Decimal(str(pre_max)) if pre_max is not None else None,
            allow_legacy_phase_ambiguity=bool(payload.get("allow_legacy_phase_ambiguity", True)),
        )


@dataclass(frozen=True)
class ManualRevisionRecord:
    manual_id: str
    version: int
    revision_code: str
    is_active: bool
    late_window_steps: int
    allowed_majors: tuple[int, ...]
    torque_specs: dict[str, TorqueSpecBand]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "manual_id": self.manual_id,
            "version": self.version,
            "revision_code": self.revision_code,
            "is_active": self.is_active,
            "late_window_steps": self.late_window_steps,
            "allowed_majors": list(self.allowed_majors),
            "torque_specs": {k: v.to_dict() for k, v in self.torque_specs.items()},
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class OverhaulSessionRecord:
    session_id: str
    turbine_unit: str
    manual_id: str
    bound_manual_version: int
    last_major: int
    last_minor: int
    revision_seq: int
    bytes_ingested: int
    status: SessionStatus
    updated_at: str

    @property
    def watermark(self) -> tuple[int, int]:
        return (self.last_major, self.last_minor)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turbine_unit": self.turbine_unit,
            "manual_id": self.manual_id,
            "bound_manual_version": self.bound_manual_version,
            "last_major": self.last_major,
            "last_minor": self.last_minor,
            "watermark": f"{self.last_major:02d}.{self.last_minor:02d}",
            "revision_seq": self.revision_seq,
            "bytes_ingested": self.bytes_ingested,
            "status": self.status.value,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class SignedStepRecord:
    record_id: int
    session_id: str
    turbine_unit: str
    manual_id: str
    manual_version: int
    step_code: str
    step_major: int
    step_minor: int
    step_kind: str
    component: str
    en_text: str
    zh_text: str
    torque_nm: Optional[str]
    torque_unit_raw: Optional[str]
    tolerance_pct: Optional[str]
    torque_phase: Optional[str]
    checkpoint_code: Optional[str]
    witness_level: Optional[str]
    timing_tag: StepTimingTag
    idempotency_key: str
    payload_hash: str
    byte_start: int
    byte_end: int
    committed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "session_id": self.session_id,
            "turbine_unit": self.turbine_unit,
            "manual_id": self.manual_id,
            "manual_version": self.manual_version,
            "step_code": self.step_code,
            "step_major": self.step_major,
            "step_minor": self.step_minor,
            "step_kind": self.step_kind,
            "component": self.component,
            "en_text": self.en_text,
            "zh_text": self.zh_text,
            "torque_nm": self.torque_nm,
            "torque_unit_raw": self.torque_unit_raw,
            "tolerance_pct": self.tolerance_pct,
            "torque_phase": self.torque_phase,
            "checkpoint_code": self.checkpoint_code,
            "witness_level": self.witness_level,
            "timing_tag": self.timing_tag.value,
            "idempotency_key": self.idempotency_key,
            "payload_hash": self.payload_hash,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "committed_at": self.committed_at,
        }


@dataclass(frozen=True)
class CommitReceipt:
    record: SignedStepRecord
    deduplicated: bool
    new_revision_seq: int
    watermark_advanced: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record.to_dict(),
            "deduplicated": self.deduplicated,
            "new_revision_seq": self.new_revision_seq,
            "watermark_advanced": self.watermark_advanced,
        }


@dataclass(frozen=True)
class QuarantineLogEntry:
    entry_id: int
    session_id: str
    manual_version: int
    step_code: str
    reason_code: str
    detail: str
    byte_start: int
    byte_end: int
    raw_excerpt: str
    created_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "session_id": self.session_id,
            "manual_version": self.manual_version,
            "step_code": self.step_code,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "raw_excerpt": self.raw_excerpt,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }
