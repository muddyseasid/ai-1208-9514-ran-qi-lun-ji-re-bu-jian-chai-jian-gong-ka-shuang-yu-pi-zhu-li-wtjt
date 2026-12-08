"""Emission arbitration: early emit for safe notes vs buffered verification for critical torque steps."""

from __future__ import annotations

import threading
from typing import Optional

from turbine_taskcard_nlp.card_emit_policy.contracts import (
    EarlyNoteEmission,
    EmitDisposition,
    PolicyOutcome,
)
from turbine_taskcard_nlp.desync_step_quarantine.service import DesyncStepQuarantineService
from turbine_taskcard_nlp.taskcard_step_fsm.contracts import (
    SegmentReadyEvent,
    StepFrameDraft,
    StepKind,
    WitnessLevel,
)
from turbine_taskcard_nlp.torque_step_guard.service import (
    TorqueStepGuard,
    convert_torque_to_nm,
)
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import (
    IdempotencyConflictError,
    ManualRevisionRecord,
    OptimisticLockError,
    OverhaulSessionRecord,
    SessionStatus,
    StaleManualVersionError,
    StepTimingTag,
)
from turbine_taskcard_nlp.turbine_card_sqlite.service import TurbineCardSqliteStore


class CardEmitPolicyEngine:
    """Arbitrates incremental early note release vs buffered bilingual torque sign-off."""

    def __init__(
        self,
        *,
        store: TurbineCardSqliteStore,
        guard: TorqueStepGuard,
        quarantine: DesyncStepQuarantineService,
    ) -> None:
        self._store = store
        self._guard = guard
        self._quarantine = quarantine
        self._lock = threading.RLock()
        self._early_notes: dict[str, list[EarlyNoteEmission]] = {}

    def requires_buffered_release(self, draft: StepFrameDraft) -> bool:
        if draft.step_kind in (StepKind.TORQUE, StepKind.CLEARANCE):
            return True
        if draft.torque_readings:
            return True
        return draft.highest_witness in (WitnessLevel.HOLD, WitnessLevel.WITNESS)

    def evaluate_early_segment(
        self,
        *,
        segment: SegmentReadyEvent,
        session: OverhaulSessionRecord,
        active_manual: ManualRevisionRecord,
    ) -> Optional[EarlyNoteEmission]:
        if segment.step_kind != StepKind.NOTE:
            return None
        if session.status != SessionStatus.ACTIVE:
            return None
        if (
            session.bound_manual_version != active_manual.version
            or segment.manual_version != active_manual.version
        ):
            return None
        emission = EarlyNoteEmission(
            session_id=segment.session_id,
            manual_version=segment.manual_version,
            step_code=segment.step_code,
            component=segment.component,
            lang=segment.lang,
            text=segment.text,
            span=segment.span,
        )
        with self._lock:
            self._early_notes.setdefault(segment.session_id, []).append(emission)
        return emission

    def list_early_notes(self, session_id: str) -> list[EarlyNoteEmission]:
        with self._lock:
            return list(self._early_notes.get(session_id, ()))

    def _extract_canonical_fields(
        self,
        draft: StepFrameDraft,
    ) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        if not draft.torque_readings:
            return None, None, None, None
        primary = draft.torque_readings[-1]
        try:
            canon = convert_torque_to_nm(
                primary.raw_val,
                primary.raw_unit,
                primary.raw_tol,
                primary.seq_slot,
            )
            return str(canon.value_nm), canon.raw_unit, str(canon.tolerance_pct), canon.phase
        except (KeyError, ValueError):
            return primary.raw_val, primary.raw_unit, primary.raw_tol

    def arbitrate_and_commit(
        self,
        *,
        draft: StepFrameDraft,
        session_id: str,
        expected_revision_seq: Optional[int] = None,
    ) -> PolicyOutcome:
        session = self._store.get_session(session_id)
        active_manual = self._store.get_active_manual(session.manual_id)

        if (
            session.status == SessionStatus.STALE_MANUAL
            or session.bound_manual_version != active_manual.version
            or draft.manual_version != active_manual.version
        ):
            q_out = self._quarantine.quarantine_stale_partial(
                session_id=session_id,
                old_version=draft.manual_version,
                active_version=active_manual.version,
                step_code=draft.step_code,
                span=draft.frame_span,
                raw_excerpt=f"STEP {draft.step_code} [{draft.step_kind.value}]",
            )
            return PolicyOutcome(
                disposition=EmitDisposition.BLOCKED_STALE_MANUAL,
                step_code=draft.step_code,
                signed_record=None,
                quarantine=q_out,
                guard_decision=None,
                deduplicated=False,
                detail=f"Manual revision mismatch: draft v{draft.manual_version} vs active v{active_manual.version}",
            )

        existing = self._store.get_signed_step_by_idempotency_key(
            session_id,
            draft.idempotency_key,
        )
        if existing is not None:
            torque_nm, unit_raw, tol_pct, phase = self._extract_canonical_fields(draft)
            primary_cp = draft.checkpoints[-1] if draft.checkpoints else None
            try:
                receipt = self._store.commit_signed_step(
                    session_id=session_id,
                    expected_manual_version=draft.manual_version,
                    expected_revision_seq=(
                        session.revision_seq
                        if expected_revision_seq is None
                        else expected_revision_seq
                    ),
                    step_code=draft.step_code,
                    step_major=draft.step_major,
                    step_minor=draft.step_minor,
                    step_kind=draft.step_kind.value,
                    component=draft.component,
                    en_text=draft.en_text,
                    zh_text=draft.zh_text,
                    torque_nm=torque_nm,
                    torque_unit_raw=unit_raw,
                    tolerance_pct=tol_pct,
                    torque_phase=phase,
                    checkpoint_code=primary_cp.code if primary_cp else None,
                    witness_level=draft.highest_witness.value,
                    timing_tag=StepTimingTag.REPLAY_DEDUP,
                    idempotency_key=draft.idempotency_key,
                    byte_start=draft.frame_span.byte_start,
                    byte_end=draft.frame_span.byte_end,
                )
            except IdempotencyConflictError as exc:
                q_out = self._quarantine.quarantine_ledger_conflict(
                    draft=draft,
                    reason_code="IDEMPOTENCY_CONFLICT",
                    detail=str(exc),
                )
                return PolicyOutcome(
                    disposition=EmitDisposition.QUARANTINED_REJECTED,
                    step_code=draft.step_code,
                    signed_record=None,
                    quarantine=q_out,
                    guard_decision=None,
                    deduplicated=False,
                    detail=str(exc),
                )
            return PolicyOutcome(
                disposition=EmitDisposition.REPLAY_DEDUPLICATED,
                step_code=draft.step_code,
                signed_record=receipt.record,
                quarantine=None,
                guard_decision=None,
                deduplicated=True,
                detail=f"Idempotent replay returned existing record #{receipt.record.record_id}",
            )

        already_signed = self._store.has_signed_step_code(
            session_id,
            draft.step_code,
            exclude_idempotency_key=draft.idempotency_key,
        )
        decision = self._guard.verify_draft(
            draft=draft,
            active_manual=active_manual,
            watermark=session.watermark,
            already_signed=already_signed,
        )
        if not decision.accepted:
            q_out = self._quarantine.quarantine_guard_rejection(
                draft=draft,
                decision=decision,
            )
            return PolicyOutcome(
                disposition=EmitDisposition.QUARANTINED_REJECTED,
                step_code=draft.step_code,
                signed_record=None,
                quarantine=q_out,
                guard_decision=decision,
                deduplicated=False,
                detail=decision.detail,
            )

        primary_cp = draft.checkpoints[-1] if draft.checkpoints else None
        canonical = decision.canonical_torque
        rev_seq = session.revision_seq if expected_revision_seq is None else expected_revision_seq
        try:
            receipt = self._store.commit_signed_step(
                session_id=session_id,
                expected_manual_version=draft.manual_version,
                expected_revision_seq=rev_seq,
                step_code=draft.step_code,
                step_major=draft.step_major,
                step_minor=draft.step_minor,
                step_kind=draft.step_kind.value,
                component=draft.component,
                en_text=draft.en_text,
                zh_text=draft.zh_text,
                torque_nm=str(canonical.value_nm) if canonical else None,
                torque_unit_raw=canonical.raw_unit if canonical else None,
                tolerance_pct=str(canonical.tolerance_pct) if canonical else None,
                torque_phase=canonical.phase if canonical else None,
                checkpoint_code=primary_cp.code if primary_cp else None,
                witness_level=draft.highest_witness.value,
                timing_tag=decision.timing_tag,
                idempotency_key=draft.idempotency_key,
                byte_start=draft.frame_span.byte_start,
                byte_end=draft.frame_span.byte_end,
            )
        except StaleManualVersionError as exc:
            q_out = self._quarantine.quarantine_stale_partial(
                session_id=session_id,
                old_version=draft.manual_version,
                active_version=active_manual.version,
                step_code=draft.step_code,
                span=draft.frame_span,
                raw_excerpt=f"STEP {draft.step_code}",
            )
            return PolicyOutcome(
                disposition=EmitDisposition.BLOCKED_STALE_MANUAL,
                step_code=draft.step_code,
                signed_record=None,
                quarantine=q_out,
                guard_decision=decision,
                deduplicated=False,
                detail=str(exc),
            )
        except (OptimisticLockError, IdempotencyConflictError) as exc:
            code = (
                "OPTIMISTIC_LOCK_CONFLICT"
                if isinstance(exc, OptimisticLockError)
                else "IDEMPOTENCY_CONFLICT"
            )
            q_out = self._quarantine.quarantine_ledger_conflict(
                draft=draft,
                reason_code=code,
                detail=str(exc),
            )
            return PolicyOutcome(
                disposition=EmitDisposition.QUARANTINED_REJECTED,
                step_code=draft.step_code,
                signed_record=None,
                quarantine=q_out,
                guard_decision=decision,
                deduplicated=False,
                detail=str(exc),
            )

        return PolicyOutcome(
            disposition=(
                EmitDisposition.REPLAY_DEDUPLICATED
                if receipt.deduplicated
                else EmitDisposition.COMMITTED_SIGNED_CARD
            ),
            step_code=draft.step_code,
            signed_record=receipt.record,
            quarantine=None,
            guard_decision=decision,
            deduplicated=receipt.deduplicated,
            detail=(
                "Buffered validation passed and signed step committed"
                if self.requires_buffered_release(draft)
                else "Informational note step committed"
            ),
        )
