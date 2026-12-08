"""Multi-unit overhaul stream multiplexer with bounded buffers and version propagation."""

from __future__ import annotations

import threading
from typing import Optional

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import (
    LegacyDecodeNotice,
    OffsetSpan,
    Utf8DecodeFault,
)
from turbine_taskcard_nlp.bilingual_utf8_bridge.service import BilingualUtf8Bridge
from turbine_taskcard_nlp.card_emit_policy.contracts import (
    EarlyNoteEmission,
    PolicyOutcome,
)
from turbine_taskcard_nlp.card_emit_policy.service import CardEmitPolicyEngine
from turbine_taskcard_nlp.desync_step_quarantine.contracts import QuarantineOutcome
from turbine_taskcard_nlp.desync_step_quarantine.service import DesyncStepQuarantineService
from turbine_taskcard_nlp.overhaul_stream_mux.contracts import (
    BackpressureAction,
    BackpressureError,
    ChunkIngestReport,
    ManualPropagationReport,
    MuxConfig,
    SessionBufferSnapshot,
)
from turbine_taskcard_nlp.step_annotation_lexer.contracts import LexerConfig
from turbine_taskcard_nlp.step_annotation_lexer.service import StepAnnotationLexer
from turbine_taskcard_nlp.taskcard_step_fsm.contracts import FsmState
from turbine_taskcard_nlp.taskcard_step_fsm.service import TaskcardStepFsm
from turbine_taskcard_nlp.torque_step_guard.service import TorqueStepGuard
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import (
    OverhaulSessionRecord,
    SessionNotFoundError,
    SessionStatus,
)
from turbine_taskcard_nlp.turbine_card_sqlite.service import TurbineCardSqliteStore


class _BoundedByteRing:
    """Amortized O(1) bounded bytearray queue with pointer compaction."""

    def __init__(self, *, max_bytes: int, compact_threshold: int) -> None:
        self._buf = bytearray()
        self._read_pos = 0
        self._max_bytes = max_bytes
        self._compact_threshold = compact_threshold
        self._peak_bytes = 0
        self._total_enqueued = 0

    @property
    def unread_bytes(self) -> int:
        return len(self._buf) - self._read_pos

    @property
    def peak_bytes(self) -> int:
        return self._peak_bytes

    @property
    def total_enqueued(self) -> int:
        return self._total_enqueued

    def push(self, data: bytes, *, session_id: str) -> int:
        if not data:
            return 0
        incoming = len(data)
        if self.unread_bytes + incoming > self._max_bytes:
            raise BackpressureError(
                session_id=session_id,
                buffered_bytes=self.unread_bytes,
                incoming_bytes=incoming,
                limit_bytes=self._max_bytes,
            )
        self._buf.extend(data)
        self._total_enqueued += incoming
        if self.unread_bytes > self._peak_bytes:
            self._peak_bytes = self.unread_bytes
        return incoming

    def pop(self, max_bytes: Optional[int] = None) -> bytes:
        avail = self.unread_bytes
        if avail <= 0:
            return b""
        take = avail if max_bytes is None else min(avail, max(0, max_bytes))
        end = self._read_pos + take
        out = bytes(self._buf[self._read_pos : end])
        self._read_pos = end
        if self._read_pos >= len(self._buf):
            self._buf.clear()
            self._read_pos = 0
        elif self._read_pos >= self._compact_threshold:
            del self._buf[: self._read_pos]
            self._read_pos = 0
        return out

    def clear(self) -> int:
        dropped = self.unread_bytes
        self._buf.clear()
        self._read_pos = 0
        return dropped


class _UnitStreamSlot:
    """Isolated parser pipeline state bound to a single turbine overhaul session."""

    def __init__(
        self,
        *,
        session: OverhaulSessionRecord,
        cfg: MuxConfig,
        allow_gb18030_fallback: bool,
    ) -> None:
        self.session_id = session.session_id
        self.turbine_unit = session.turbine_unit
        self.manual_id = session.manual_id
        self.bound_manual_version = session.bound_manual_version
        self.ring = _BoundedByteRing(
            max_bytes=cfg.max_session_buffer_bytes,
            compact_threshold=cfg.compact_threshold_bytes,
        )
        self.bridge = BilingualUtf8Bridge(allow_gb18030_fallback=allow_gb18030_fallback)
        self.lexer = StepAnnotationLexer(
            LexerConfig(
                max_line_chars=cfg.max_line_chars,
                max_nesting_depth=cfg.max_nesting_depth,
            )
        )
        self.fsm = TaskcardStepFsm(
            session_id=session.session_id,
            manual_version=session.bound_manual_version,
            max_frame_chars=cfg.max_frame_chars,
        )
        self.backpressure_events = 0
        self.last_checkpoint_bytes = 0

    def reset_parser_for_version(self, new_version: int) -> None:
        self.bound_manual_version = new_version
        self.ring.clear()
        self.bridge.reset()
        self.lexer.reset()
        self.fsm.reset_to_idle()
        self.fsm.bind_manual_version(new_version)
        self.last_checkpoint_bytes = 0


class OverhaulStreamMux:
    """Manages isolated turbine unit sessions, bounded buffers, backpressure, and version switches."""

    def __init__(
        self,
        *,
        store: TurbineCardSqliteStore,
        config: Optional[MuxConfig] = None,
        guard: Optional[TorqueStepGuard] = None,
        quarantine: Optional[DesyncStepQuarantineService] = None,
        emit_policy: Optional[CardEmitPolicyEngine] = None,
    ) -> None:
        self._cfg = config or MuxConfig()
        self._cfg.validate()
        self._store = store
        self._guard = guard or TorqueStepGuard()
        self._quarantine = quarantine or DesyncStepQuarantineService(store)
        self._emit_policy = emit_policy or CardEmitPolicyEngine(
            store=store,
            guard=self._guard,
            quarantine=self._quarantine,
        )
        self._lock = threading.RLock()
        self._slots: dict[str, _UnitStreamSlot] = {}

    @property
    def emit_policy(self) -> CardEmitPolicyEngine:
        return self._emit_policy

    @property
    def quarantine_service(self) -> DesyncStepQuarantineService:
        return self._quarantine

    def open_session(
        self,
        *,
        session_id: str,
        turbine_unit: str,
        manual_id: str,
        initial_major: int = 0,
        initial_minor: int = 0,
        allow_gb18030_fallback: Optional[bool] = None,
    ) -> OverhaulSessionRecord:
        session = self._store.create_session(
            session_id=session_id,
            turbine_unit=turbine_unit,
            manual_id=manual_id,
            initial_major=initial_major,
            initial_minor=initial_minor,
        )
        use_gb = (
            self._cfg.allow_gb18030_fallback
            if allow_gb18030_fallback is None
            else allow_gb18030_fallback
        )
        with self._lock:
            self._slots[session_id] = _UnitStreamSlot(
                session=session,
                cfg=self._cfg,
                allow_gb18030_fallback=use_gb,
            )
        return session

    def _get_or_restore_slot(self, session_id: str) -> _UnitStreamSlot:
        with self._lock:
            slot = self._slots.get(session_id)
            if slot is not None:
                return slot
            session = self._store.get_session(session_id)
            slot = _UnitStreamSlot(
                session=session,
                cfg=self._cfg,
                allow_gb18030_fallback=self._cfg.allow_gb18030_fallback,
            )
            self._slots[session_id] = slot
            return slot

    def enqueue_bytes(self, session_id: str, chunk: bytes) -> int:
        with self._lock:
            slot = self._get_or_restore_slot(session_id)
            try:
                return slot.ring.push(chunk, session_id=session_id)
            except BackpressureError:
                slot.backpressure_events += 1
                if self._cfg.backpressure_action == BackpressureAction.EVICT_STALLED_FRAME:
                    dropped = slot.ring.clear()
                    slot.fsm.reset_to_idle()
                    slot.lexer.reset()
                    self._quarantine.quarantine_backpressure(
                        session_id=session_id,
                        manual_version=slot.bound_manual_version,
                        buffered_bytes=dropped + len(chunk),
                        limit_bytes=self._cfg.max_session_buffer_bytes,
                        byte_cursor=slot.bridge.byte_cursor,
                    )
                    if len(chunk) <= self._cfg.max_session_buffer_bytes:
                        return slot.ring.push(chunk, session_id=session_id)
                    return 0
                raise

    def drain_session(
        self,
        session_id: str,
        *,
        max_bytes: Optional[int] = None,
        eof: bool = False,
    ) -> ChunkIngestReport:
        with self._lock:
            slot = self._get_or_restore_slot(session_id)
            session = self._store.get_session(session_id)
            active_manual = self._store.get_active_manual(session.manual_id)

            early_notes: list[EarlyNoteEmission] = []
            outcomes: list[PolicyOutcome] = []
            quarantines: list[QuarantineOutcome] = []
            utf8_faults: list[Utf8DecodeFault] = []
            legacy_notices: list[LegacyDecodeNotice] = []
            bom_stripped = False

            if (
                session.status == SessionStatus.STALE_MANUAL
                or session.bound_manual_version != active_manual.version
            ):
                dropped = slot.ring.clear()
                anomaly = slot.fsm.discard_partial(
                    f"Discarded stale frame from v{slot.bound_manual_version}; active manual is v{active_manual.version}"
                )
                if anomaly is not None:
                    quarantines.append(
                        self._quarantine.quarantine_stale_partial(
                            session_id=session_id,
                            old_version=slot.bound_manual_version,
                            active_version=active_manual.version,
                            step_code=anomaly.step_code,
                            span=anomaly.span,
                            raw_excerpt=anomaly.raw_excerpt,
                        )
                    )
                elif dropped > 0:
                    quarantines.append(
                        self._quarantine.quarantine_stale_partial(
                            session_id=session_id,
                            old_version=slot.bound_manual_version,
                            active_version=active_manual.version,
                            step_code="",
                            span=OffsetSpan(slot.bridge.byte_cursor, slot.bridge.byte_cursor + dropped, 0, 0),
                            raw_excerpt=f"blocked {dropped} stale-manual bytes",
                        )
                    )
                return ChunkIngestReport(
                    session_id=session_id,
                    bytes_accepted=0,
                    early_notes=(),
                    outcomes=(),
                    quarantines=tuple(quarantines),
                    utf8_faults=(),
                    legacy_notices=(),
                    bom_stripped=False,
                    fsm_state=slot.fsm.state,
                    session_status=SessionStatus.STALE_MANUAL,
                    watermark=f"{session.last_major:02d}.{session.last_minor:02d}",
                )

            data = slot.ring.pop(max_bytes=max_bytes)
            if data:
                dec = slot.bridge.feed_indexed(data)
                bom_stripped = bom_stripped or dec.bom_stripped
                utf8_faults.extend(dec.faults)
                legacy_notices.extend(dec.legacy_notices)
                for fault in dec.faults:
                    quarantines.append(
                        self._quarantine.quarantine_utf8_fault(
                            session_id=session_id,
                            manual_version=slot.bound_manual_version,
                            fault=fault,
                        )
                    )
                tokens = slot.lexer.feed_indexed_run(dec)
                self._apply_tokens(slot, tokens, early_notes, outcomes, quarantines)

            if eof:
                tail = slot.bridge.flush_indexed()
                utf8_faults.extend(tail.faults)
                legacy_notices.extend(tail.legacy_notices)
                for fault in tail.faults:
                    quarantines.append(
                        self._quarantine.quarantine_utf8_fault(
                            session_id=session_id,
                            manual_version=slot.bound_manual_version,
                            fault=fault,
                        )
                    )
                tail_tokens = slot.lexer.feed_indexed_run(tail) + slot.lexer.finish()
                self._apply_tokens(slot, tail_tokens, early_notes, outcomes, quarantines)
                eof_res = slot.fsm.finish()
                for anomaly in eof_res.anomalies:
                    quarantines.append(
                        self._quarantine.quarantine_fsm_anomaly(
                            session_id=session_id,
                            manual_version=slot.bound_manual_version,
                            anomaly=anomaly,
                        )
                    )

            if eof or (slot.bridge.byte_cursor - slot.last_checkpoint_bytes) >= 16384:
                self._store.record_bytes_checkpoint(session_id, slot.bridge.byte_cursor)
                slot.last_checkpoint_bytes = slot.bridge.byte_cursor
            latest = self._store.get_session(session_id) if (outcomes or eof) else session
            return ChunkIngestReport(
                session_id=session_id,
                bytes_accepted=len(data),
                early_notes=tuple(early_notes),
                outcomes=tuple(outcomes),
                quarantines=tuple(quarantines),
                utf8_faults=tuple(utf8_faults),
                legacy_notices=tuple(legacy_notices),
                bom_stripped=bom_stripped,
                fsm_state=slot.fsm.state,
                session_status=latest.status,
                watermark=f"{latest.last_major:02d}.{latest.last_minor:02d}",
            )

    def _apply_tokens(
        self,
        slot: _UnitStreamSlot,
        tokens: list,
        early_notes: list[EarlyNoteEmission],
        outcomes: list[PolicyOutcome],
        quarantines: list[QuarantineOutcome],
    ) -> None:
        if not tokens:
            return
        fsm_res = slot.fsm.feed_tokens(tokens)
        session = self._store.get_session(slot.session_id)
        active_manual = self._store.get_active_manual(session.manual_id)
        for seg in fsm_res.segments:
            emitted = self._emit_policy.evaluate_early_segment(
                segment=seg,
                session=session,
                active_manual=active_manual,
            )
            if emitted is not None:
                early_notes.append(emitted)
        for anomaly in fsm_res.anomalies:
            quarantines.append(
                self._quarantine.quarantine_fsm_anomaly(
                    session_id=slot.session_id,
                    manual_version=slot.bound_manual_version,
                    anomaly=anomaly,
                )
            )
        for draft in fsm_res.drafts:
            outcome = self._emit_policy.arbitrate_and_commit(
                draft=draft,
                session_id=slot.session_id,
            )
            outcomes.append(outcome)
            if outcome.quarantine is not None:
                quarantines.append(outcome.quarantine)

    def ingest_chunk(
        self,
        session_id: str,
        chunk: bytes,
        *,
        eof: bool = False,
    ) -> ChunkIngestReport:
        window = min(self._cfg.max_session_buffer_bytes, 16384)
        early_notes: list[EarlyNoteEmission] = []
        outcomes: list[PolicyOutcome] = []
        quarantines: list[QuarantineOutcome] = []
        utf8_faults: list[Utf8DecodeFault] = []
        legacy_notices: list[LegacyDecodeNotice] = []
        bom_stripped = False
        total_accepted = 0

        if not chunk:
            return self.drain_session(session_id, eof=eof)

        offset = 0
        length = len(chunk)
        last_report: Optional[ChunkIngestReport] = None
        while offset < length:
            part = chunk[offset : offset + window]
            offset += len(part)
            is_last = offset >= length
            self.enqueue_bytes(session_id, part)
            rep = self.drain_session(session_id, eof=(eof and is_last))
            total_accepted += rep.bytes_accepted
            early_notes.extend(rep.early_notes)
            outcomes.extend(rep.outcomes)
            quarantines.extend(rep.quarantines)
            utf8_faults.extend(rep.utf8_faults)
            legacy_notices.extend(rep.legacy_notices)
            bom_stripped = bom_stripped or rep.bom_stripped
            last_report = rep
            if rep.session_status == SessionStatus.STALE_MANUAL:
                break

        assert last_report is not None
        return ChunkIngestReport(
            session_id=session_id,
            bytes_accepted=total_accepted,
            early_notes=tuple(early_notes),
            outcomes=tuple(outcomes),
            quarantines=tuple(quarantines),
            utf8_faults=tuple(utf8_faults),
            legacy_notices=tuple(legacy_notices),
            bom_stripped=bom_stripped,
            fsm_state=last_report.fsm_state,
            session_status=last_report.session_status,
            watermark=last_report.watermark,
        )

    def propagate_manual_version(
        self,
        manual_id: str,
        new_version: int,
    ) -> ManualPropagationReport:
        _, invalidated = self._store.activate_manual_version(manual_id, new_version)
        discarded: list[QuarantineOutcome] = []
        with self._lock:
            for sid, slot in self._slots.items():
                if slot.manual_id != manual_id or slot.bound_manual_version == new_version:
                    continue
                slot.ring.clear()
                anomaly = slot.fsm.discard_partial(
                    f"Manual {manual_id} switched from v{slot.bound_manual_version} to v{new_version}"
                )
                slot.lexer.reset()
                if anomaly is not None:
                    discarded.append(
                        self._quarantine.quarantine_stale_partial(
                            session_id=sid,
                            old_version=slot.bound_manual_version,
                            active_version=new_version,
                            step_code=anomaly.step_code,
                            span=anomaly.span,
                            raw_excerpt=anomaly.raw_excerpt,
                        )
                    )
        return ManualPropagationReport(
            manual_id=manual_id,
            new_version=new_version,
            invalidated_sessions=tuple(invalidated),
            discarded_partials=tuple(discarded),
        )

    def rebind_session(self, session_id: str) -> OverhaulSessionRecord:
        updated = self._store.rebind_session_manual(session_id)
        with self._lock:
            slot = self._slots.get(session_id)
            if slot is not None:
                slot.reset_parser_for_version(updated.bound_manual_version)
        return updated

    def buffer_snapshot(self, session_id: str) -> SessionBufferSnapshot:
        with self._lock:
            slot = self._slots.get(session_id)
            if slot is None:
                raise SessionNotFoundError(f"No live mux slot for session {session_id}")
            return SessionBufferSnapshot(
                session_id=slot.session_id,
                turbine_unit=slot.turbine_unit,
                manual_id=slot.manual_id,
                bound_manual_version=slot.bound_manual_version,
                buffered_bytes=slot.ring.unread_bytes,
                total_bytes_ingested=slot.ring.total_enqueued,
                peak_buffer_bytes=slot.ring.peak_bytes,
                fsm_state=slot.fsm.state,
                bom_stripped=slot.bridge.bom_stripped,
                backpressure_events=slot.backpressure_events,
            )
