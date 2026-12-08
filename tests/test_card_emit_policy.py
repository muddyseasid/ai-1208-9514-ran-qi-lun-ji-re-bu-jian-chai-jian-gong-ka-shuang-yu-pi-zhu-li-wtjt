"""Unit tests for early-emit vs buffered-validation arbitration and atomic commits."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from turbine_taskcard_nlp.bilingual_utf8_bridge import OffsetSpan
from turbine_taskcard_nlp.card_emit_policy import (
    CardEmitPolicyEngine,
    EmitDisposition,
)
from turbine_taskcard_nlp.desync_step_quarantine import DesyncStepQuarantineService
from turbine_taskcard_nlp.taskcard_step_fsm import (
    CheckpointTag,
    SegmentReadyEvent,
    StepFrameDraft,
    StepKind,
    TorqueReadingRaw,
    WitnessLevel,
)
from turbine_taskcard_nlp.torque_step_guard import TorqueStepGuard
from turbine_taskcard_nlp.turbine_card_sqlite import (
    TorqueSpecBand,
    TurbineCardSqliteStore,
)


def _make_draft(
    *,
    session_id: str = "s-pol",
    manual_version: int = 1,
    major: int = 1,
    minor: int = 1,
    kind: StepKind = StepKind.TORQUE,
    component: str = "ROTOR_TIEBOLT",
    idem: str = "idem-1",
    en_text: str = "Torque tie-bolt to 1,420.0 N·m.",
    zh_text: str = "拧紧拉杆螺栓至 1,420.0 N·m。",
    torque_val: str = "1,420.0",
    witness: WitnessLevel = WitnessLevel.HOLD,
) -> StepFrameDraft:
    span = OffsetSpan(0, 120, 0, 100)
    torques = (TorqueReadingRaw(torque_val, "N·m", "3.0%", "1/12", span),) if kind == StepKind.TORQUE else ()
    return StepFrameDraft(
        session_id=session_id,
        manual_version=manual_version,
        step_code=f"{major:02d}.{minor:02d}",
        step_major=major,
        step_minor=minor,
        step_kind=kind,
        component=component,
        idempotency_key=idem,
        en_text=en_text,
        zh_text=zh_text,
        en_span=span,
        zh_span=span,
        torque_readings=torques,
        checkpoints=(CheckpointTag("TRQ-01", witness, span),),
        frame_span=span,
        raw_char_count=100,
    )


class TestCardEmitPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TurbineCardSqliteStore(Path(self._tmp.name) / "pol.sqlite3")
        self.specs = {
            "ROTOR_TIEBOLT": TorqueSpecBand(
                min_nm=Decimal("1350.0"),
                max_nm=Decimal("1500.0"),
                max_tolerance_pct=Decimal("4.5"),
                require_hold=True,
            ),
            "STAGE1_BUCKET": TorqueSpecBand(
                min_nm=Decimal("180.0"),
                max_nm=Decimal("260.0"),
                max_tolerance_pct=Decimal("4.0"),
                require_hold=True,
            ),
        }
        self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=1,
            revision_code="REV-1",
            torque_specs=self.specs,
            activate=True,
        )
        self.store.create_session(
            session_id="s-pol",
            turbine_unit="GT-9FA-01",
            manual_id="GT9FA-HOT",
        )
        self.guard = TorqueStepGuard()
        self.quarantine = DesyncStepQuarantineService(self.store)
        self.policy = CardEmitPolicyEngine(
            store=self.store,
            guard=self.guard,
            quarantine=self.quarantine,
        )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_safe_note_emits_early_while_torque_segment_stays_buffered(self) -> None:
        session = self.store.get_session("s-pol")
        manual = self.store.get_active_manual("GT9FA-HOT")
        span = OffsetSpan(0, 40, 0, 40)

        note_seg = SegmentReadyEvent(
            session_id="s-pol",
            manual_version=1,
            step_code="01.01",
            step_major=1,
            step_minor=1,
            step_kind=StepKind.NOTE,
            component="STAGE1_BUCKET",
            lang="EN",
            text="Check TBC surface.",
            span=span,
        )
        emitted = self.policy.evaluate_early_segment(
            segment=note_seg, session=session, active_manual=manual
        )
        self.assertIsNotNone(emitted)
        self.assertEqual(len(self.policy.list_early_notes("s-pol")), 1)

        torque_seg = SegmentReadyEvent(
            session_id="s-pol",
            manual_version=1,
            step_code="01.02",
            step_major=1,
            step_minor=2,
            step_kind=StepKind.TORQUE,
            component="ROTOR_TIEBOLT",
            lang="EN",
            text="Torque bolt to 1,420 N·m.",
            span=span,
        )
        blocked = self.policy.evaluate_early_segment(
            segment=torque_seg, session=session, active_manual=manual
        )
        self.assertIsNone(blocked)
        self.assertTrue(self.policy.requires_buffered_release(_make_draft()))

    def test_valid_torque_draft_commits_atomically_after_buffered_validation(self) -> None:
        out = self.policy.arbitrate_and_commit(draft=_make_draft(), session_id="s-pol")
        self.assertEqual(out.disposition, EmitDisposition.COMMITTED_SIGNED_CARD)
        self.assertIsNotNone(out.signed_record)
        assert out.signed_record is not None
        self.assertEqual(out.signed_record.torque_nm, "1420.0000")
        self.assertEqual(self.store.get_session("s-pol").watermark, (1, 1))

    def test_idempotent_retry_deduplicates_and_tampered_retry_quarantines(self) -> None:
        draft = _make_draft(idem="retry-key-01")
        first = self.policy.arbitrate_and_commit(draft=draft, session_id="s-pol")
        self.assertEqual(first.disposition, EmitDisposition.COMMITTED_SIGNED_CARD)

        retry = self.policy.arbitrate_and_commit(draft=draft, session_id="s-pol")
        self.assertEqual(retry.disposition, EmitDisposition.REPLAY_DEDUPLICATED)
        self.assertTrue(retry.deduplicated)
        self.assertEqual(len(self.store.list_signed_steps("s-pol")), 1)

        tampered = _make_draft(
            idem="retry-key-01",
            en_text="Tampered torque 1,460.0 N·m.",
            zh_text="篡改力矩 1,460.0 N·m。",
            torque_val="1,460.0",
        )
        conflict = self.policy.arbitrate_and_commit(draft=tampered, session_id="s-pol")
        self.assertEqual(conflict.disposition, EmitDisposition.QUARANTINED_REJECTED)
        self.assertIsNotNone(conflict.quarantine)
        assert conflict.quarantine is not None
        self.assertEqual(conflict.quarantine.entry.reason_code, "IDEMPOTENCY_CONFLICT")

    def test_invalid_torque_draft_is_quarantined_without_advancing_watermark(self) -> None:
        bad = _make_draft(
            en_text="Overload torque 1,800.0 N·m.",
            zh_text="超限力矩 1,800.0 N·m。",
            torque_val="1,800.0",
        )
        out = self.policy.arbitrate_and_commit(draft=bad, session_id="s-pol")
        self.assertEqual(out.disposition, EmitDisposition.QUARANTINED_REJECTED)
        self.assertEqual(self.store.get_session("s-pol").watermark, (0, 0))
        self.assertEqual(len(self.store.list_quarantine_records("s-pol")), 1)

    def test_manual_upgrade_blocks_old_version_draft_commit(self) -> None:
        self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=2,
            revision_code="REV-2",
            torque_specs=self.specs,
            activate=True,
        )
        out = self.policy.arbitrate_and_commit(
            draft=_make_draft(manual_version=1),
            session_id="s-pol",
        )
        self.assertEqual(out.disposition, EmitDisposition.BLOCKED_STALE_MANUAL)
        self.assertIsNotNone(out.quarantine)
        self.assertEqual(len(self.store.list_signed_steps("s-pol")), 0)

    def test_stale_expected_revision_seq_triggers_optimistic_lock_quarantine(self) -> None:
        self.policy.arbitrate_and_commit(draft=_make_draft(minor=1, idem="k1"), session_id="s-pol")
        stale = self.policy.arbitrate_and_commit(
            draft=_make_draft(minor=2, idem="k2"),
            session_id="s-pol",
            expected_revision_seq=0,
        )
        self.assertEqual(stale.disposition, EmitDisposition.QUARANTINED_REJECTED)
        assert stale.quarantine is not None
        self.assertEqual(stale.quarantine.entry.reason_code, "OPTIMISTIC_LOCK_CONFLICT")


if __name__ == "__main__":
    unittest.main()
