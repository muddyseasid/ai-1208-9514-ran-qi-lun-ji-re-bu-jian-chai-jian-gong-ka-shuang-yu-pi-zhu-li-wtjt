"""Quarantine recorder and byte-stream resynchronization service for malformed steps."""

from __future__ import annotations

import threading
from typing import Optional

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import OffsetSpan, Utf8DecodeFault
from turbine_taskcard_nlp.desync_step_quarantine.contracts import (
    QuarantineOutcome,
    QuarantineSource,
    ResyncAction,
    ResyncStats,
)
from turbine_taskcard_nlp.taskcard_step_fsm.contracts import (
    AnomalyCode,
    FsmAnomaly,
    StepFrameDraft,
)
from turbine_taskcard_nlp.torque_step_guard.contracts import GuardDecision, GuardVerdictCode
from turbine_taskcard_nlp.turbine_card_sqlite.service import TurbineCardSqliteStore

STEP_ANCHOR_BYTES = b"STEP "


def find_next_step_anchor(buffer: bytes | bytearray, start_pos: int = 0) -> int:
    """Locate the earliest line-aligned 'STEP ' anchor at or after start_pos, or -1."""
    length = len(buffer)
    pos = max(0, start_pos)
    while pos < length:
        idx = buffer.find(STEP_ANCHOR_BYTES, pos)
        if idx < 0:
            return -1
        if idx == 0:
            return 0
        prev = buffer[idx - 1]
        if prev in (0x0A, 0x0D):
            return idx
        # Also allow leading spaces/tabs immediately after newline.
        probe = idx - 1
        while probe >= 0 and buffer[probe] in (0x20, 0x09):
            probe -= 1
        if probe < 0 or buffer[probe] in (0x0A, 0x0D):
            return idx
        pos = idx + 1
    return -1


class DesyncStepQuarantineService:
    """Isolates malformed, skipped, stale, or out-of-spec taskcard frames without halting the stream."""

    def __init__(self, store: TurbineCardSqliteStore) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._counts: dict[str, dict[str, int]] = {}
        self._recoveries: dict[str, int] = {}
        self._last_reason: dict[str, str] = {}

    def _record(
        self,
        *,
        session_id: str,
        manual_version: int,
        step_code: str,
        reason_code: str,
        detail: str,
        byte_start: int,
        byte_end: int,
        raw_excerpt: str,
        source: QuarantineSource,
        resync_action: ResyncAction,
        anchor_hint: str,
        metadata: Optional[dict[str, object]] = None,
    ) -> QuarantineOutcome:
        entry = self._store.append_quarantine(
            session_id=session_id,
            manual_version=manual_version,
            step_code=step_code,
            reason_code=reason_code,
            detail=detail,
            byte_start=byte_start,
            byte_end=byte_end,
            raw_excerpt=raw_excerpt,
            metadata=metadata,
        )
        with self._lock:
            bucket = self._counts.setdefault(session_id, {})
            bucket[reason_code] = bucket.get(reason_code, 0) + 1
            self._last_reason[session_id] = reason_code
            if resync_action == ResyncAction.SKIP_TO_NEXT_STEP:
                self._recoveries[session_id] = self._recoveries.get(session_id, 0) + 1
        return QuarantineOutcome(
            entry=entry,
            source=source,
            resync_action=resync_action,
            resync_anchor_hint=anchor_hint,
        )

    def quarantine_utf8_fault(
        self,
        *,
        session_id: str,
        manual_version: int,
        fault: Utf8DecodeFault,
    ) -> QuarantineOutcome:
        return self._record(
            session_id=session_id,
            manual_version=manual_version,
            step_code="",
            reason_code=f"UTF8_{fault.reason.value}",
            detail=fault.detail,
            byte_start=fault.byte_start,
            byte_end=fault.byte_end,
            raw_excerpt=f"0x{fault.raw_hex}",
            source=QuarantineSource.UTF8_BRIDGE,
            resync_action=ResyncAction.KEEP_STREAM_OPEN,
            anchor_hint="Replaced invalid bytes with U+FFFD while preserving offsets",
            metadata={"raw_hex": fault.raw_hex},
        )

    def quarantine_fsm_anomaly(
        self,
        *,
        session_id: str,
        manual_version: int,
        anomaly: FsmAnomaly,
    ) -> QuarantineOutcome:
        action = (
            ResyncAction.FREEZE_STALE_SESSION
            if anomaly.code == AnomalyCode.FSM_STALE_DISCARDED
            else ResyncAction.SKIP_TO_NEXT_STEP
        )
        hint = (
            "Discard uncommitted draft and await manual rebind"
            if action == ResyncAction.FREEZE_STALE_SESSION
            else "Seek next line-aligned STEP MM.NN header"
        )
        return self._record(
            session_id=session_id,
            manual_version=manual_version,
            step_code=anomaly.step_code,
            reason_code=anomaly.code.value,
            detail=anomaly.detail,
            byte_start=anomaly.span.byte_start,
            byte_end=anomaly.span.byte_end,
            raw_excerpt=anomaly.raw_excerpt,
            source=QuarantineSource.STEP_FSM,
            resync_action=action,
            anchor_hint=hint,
            metadata={"fsm_state": anomaly.state.value},
        )

    def quarantine_guard_rejection(
        self,
        *,
        draft: StepFrameDraft,
        decision: GuardDecision,
    ) -> QuarantineOutcome:
        is_stale = decision.verdict == GuardVerdictCode.STALE_MANUAL_VERSION
        action = (
            ResyncAction.FREEZE_STALE_SESSION
            if is_stale
            else ResyncAction.SKIP_TO_NEXT_STEP
        )
        hint = (
            "Rebind session to active manual revision before resuming"
            if is_stale
            else f"Watermark unchanged; ready for step {decision.sequence_check.expected_next[0]:02d}.{decision.sequence_check.expected_next[1]:02d}"
        )
        excerpt = f"STEP {draft.step_code} [{draft.step_kind.value}] [{draft.component}]"
        return self._record(
            session_id=draft.session_id,
            manual_version=draft.manual_version,
            step_code=draft.step_code,
            reason_code=decision.verdict.value,
            detail=decision.detail,
            byte_start=draft.frame_span.byte_start,
            byte_end=draft.frame_span.byte_end,
            raw_excerpt=excerpt,
            source=QuarantineSource.TORQUE_GUARD,
            resync_action=action,
            anchor_hint=hint,
            metadata={"sequence_check": decision.sequence_check.to_dict()},
        )

    def quarantine_stale_partial(
        self,
        *,
        session_id: str,
        old_version: int,
        active_version: int,
        step_code: str,
        span: OffsetSpan,
        raw_excerpt: str,
    ) -> QuarantineOutcome:
        return self._record(
            session_id=session_id,
            manual_version=old_version,
            step_code=step_code,
            reason_code="STALE_MANUAL_VERSION",
            detail=f"Blocked uncommitted residual step from manual v{old_version}; active manual is v{active_version}",
            byte_start=span.byte_start,
            byte_end=span.byte_end,
            raw_excerpt=raw_excerpt,
            source=QuarantineSource.MANUAL_VERSION,
            resync_action=ResyncAction.FREEZE_STALE_SESSION,
            anchor_hint="Rebind session to active manual revision",
            metadata={"old_version": old_version, "active_version": active_version},
        )

    def quarantine_ledger_conflict(
        self,
        *,
        draft: StepFrameDraft,
        reason_code: str,
        detail: str,
    ) -> QuarantineOutcome:
        return self._record(
            session_id=draft.session_id,
            manual_version=draft.manual_version,
            step_code=draft.step_code,
            reason_code=reason_code,
            detail=detail,
            byte_start=draft.frame_span.byte_start,
            byte_end=draft.frame_span.byte_end,
            raw_excerpt=f"STEP {draft.step_code} idem={draft.idempotency_key}",
            source=QuarantineSource.LEDGER_CONFLICT,
            resync_action=ResyncAction.KEEP_STREAM_OPEN,
            anchor_hint="Verify session revision_seq or idempotency key before retry",
            metadata={"idempotency_key": draft.idempotency_key},
        )

    def quarantine_backpressure(
        self,
        *,
        session_id: str,
        manual_version: int,
        buffered_bytes: int,
        limit_bytes: int,
        byte_cursor: int,
    ) -> QuarantineOutcome:
        return self._record(
            session_id=session_id,
            manual_version=manual_version,
            step_code="",
            reason_code="BUFFER_BACKPRESSURE_EVICTED",
            detail=f"Session unread buffer {buffered_bytes} bytes exceeded limit {limit_bytes}",
            byte_start=byte_cursor,
            byte_end=byte_cursor + buffered_bytes,
            raw_excerpt=f"evicted {buffered_bytes} unread bytes",
            source=QuarantineSource.BACKPRESSURE,
            resync_action=ResyncAction.DROP_BUFFER_OVERFLOW,
            anchor_hint="Resync on next line-aligned STEP header",
            metadata={"buffered_bytes": buffered_bytes, "limit_bytes": limit_bytes},
        )

    def session_stats(self, session_id: str) -> ResyncStats:
        with self._lock:
            bucket = dict(self._counts.get(session_id, {}))
            total = sum(bucket.values())
            recoveries = self._recoveries.get(session_id, 0)
            last = self._last_reason.get(session_id, "")
        return ResyncStats(
            session_id=session_id,
            total_quarantined=total,
            resync_recoveries=recoveries,
            last_reason=last,
            by_reason=bucket,
        )
