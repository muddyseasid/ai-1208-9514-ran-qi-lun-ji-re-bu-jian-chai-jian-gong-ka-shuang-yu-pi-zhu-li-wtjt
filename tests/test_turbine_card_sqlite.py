"""Unit tests for SQLite WAL ledger, optimistic locking, idempotency, and manual versions."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from turbine_taskcard_nlp.turbine_card_sqlite import (
    IdempotencyConflictError,
    ManualNotFoundError,
    OptimisticLockError,
    SessionStatus,
    StaleManualVersionError,
    StepTimingTag,
    TorqueSpecBand,
    TurbineCardSqliteStore,
)


def _sample_specs() -> dict[str, TorqueSpecBand]:
    return {
        "ROTOR_TIEBOLT": TorqueSpecBand(
            min_nm=Decimal("1350.0"),
            max_nm=Decimal("1500.0"),
            max_tolerance_pct=Decimal("5.0"),
            require_hold=True,
        ),
        "STAGE1_BUCKET": TorqueSpecBand(
            min_nm=Decimal("180.0"),
            max_nm=Decimal("260.0"),
            max_tolerance_pct=Decimal("4.0"),
            require_hold=True,
        ),
    }


class TestTurbineCardSqlite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger.sqlite3"
        self.store = TurbineCardSqliteStore(self.db_path)
        self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=1,
            revision_code="REV-1",
            torque_specs=_sample_specs(),
            allowed_majors=(1, 2, 3),
            late_window_steps=2,
            activate=True,
        )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_wal_journal_mode_and_manual_registration(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        active = self.store.get_active_manual("GT9FA-HOT")
        self.assertEqual(active.version, 1)
        self.assertEqual(active.revision_code, "REV-1")
        self.assertIn("ROTOR_TIEBOLT", active.torque_specs)

    def test_session_creation_binds_active_manual_and_persists_watermark(self) -> None:
        sess = self.store.create_session(
            session_id="s-001",
            turbine_unit="GT-9FA-01",
            manual_id="GT9FA-HOT",
        )
        self.assertEqual(sess.bound_manual_version, 1)
        self.assertEqual(sess.watermark, (0, 0))
        self.assertEqual(sess.status, SessionStatus.ACTIVE)

        receipt = self.store.commit_signed_step(
            session_id="s-001",
            expected_manual_version=1,
            expected_revision_seq=0,
            step_code="01.01",
            step_major=1,
            step_minor=1,
            step_kind="TORQUE",
            component="ROTOR_TIEBOLT",
            en_text="Tighten bolt to 1420 N·m",
            zh_text="拧紧螺栓至 1420 N·m",
            torque_nm="1420.0000",
            torque_unit_raw="N·m",
            tolerance_pct="3.00",
            checkpoint_code="TRQ-01",
            witness_level="HOLD",
            timing_tag=StepTimingTag.ON_TIME,
            idempotency_key="idem-0101",
            byte_start=0,
            byte_end=128,
        )
        self.assertFalse(receipt.deduplicated)
        self.assertTrue(receipt.watermark_advanced)
        self.assertEqual(receipt.new_revision_seq, 1)
        updated = self.store.get_session("s-001")
        self.assertEqual(updated.watermark, (1, 1))
        self.assertEqual(updated.revision_seq, 1)

    def test_optimistic_lock_and_idempotency_prevent_stale_overwrite(self) -> None:
        self.store.create_session(
            session_id="s-lock",
            turbine_unit="GT-9FA-02",
            manual_id="GT9FA-HOT",
        )
        first = self.store.commit_signed_step(
            session_id="s-lock",
            expected_manual_version=1,
            expected_revision_seq=0,
            step_code="01.01",
            step_major=1,
            step_minor=1,
            step_kind="NOTE",
            component="STAGE1_BUCKET",
            en_text="Inspect cooling holes",
            zh_text="检查冷却孔",
            torque_nm=None,
            torque_unit_raw=None,
            tolerance_pct=None,
            checkpoint_code="VIS-01",
            witness_level="QA",
            timing_tag=StepTimingTag.ON_TIME,
            idempotency_key="idem-lock-1",
            byte_start=0,
            byte_end=90,
        )
        # Replaying exact same idempotency_key + payload succeeds idempotently.
        replay = self.store.commit_signed_step(
            session_id="s-lock",
            expected_manual_version=1,
            expected_revision_seq=0,
            step_code="01.01",
            step_major=1,
            step_minor=1,
            step_kind="NOTE",
            component="STAGE1_BUCKET",
            en_text="Inspect cooling holes",
            zh_text="检查冷却孔",
            torque_nm=None,
            torque_unit_raw=None,
            tolerance_pct=None,
            checkpoint_code="VIS-01",
            witness_level="QA",
            timing_tag=StepTimingTag.REPLAY_DEDUP,
            idempotency_key="idem-lock-1",
            byte_start=0,
            byte_end=90,
        )
        self.assertTrue(replay.deduplicated)
        self.assertEqual(replay.record.record_id, first.record.record_id)

        # Reusing idempotency key with altered payload raises conflict.
        with self.assertRaises(IdempotencyConflictError):
            self.store.commit_signed_step(
                session_id="s-lock",
                expected_manual_version=1,
                expected_revision_seq=1,
                step_code="01.01",
                step_major=1,
                step_minor=1,
                step_kind="NOTE",
                component="STAGE1_BUCKET",
                en_text="Tampered cooling hole note",
                zh_text="篡改批注",
                torque_nm=None,
                torque_unit_raw=None,
                tolerance_pct=None,
                checkpoint_code="VIS-01",
                witness_level="QA",
                timing_tag=StepTimingTag.ON_TIME,
                idempotency_key="idem-lock-1",
                byte_start=0,
                byte_end=90,
            )

        # Submitting next step with stale revision_seq=0 raises OptimisticLockError.
        with self.assertRaises(OptimisticLockError):
            self.store.commit_signed_step(
                session_id="s-lock",
                expected_manual_version=1,
                expected_revision_seq=0,
                step_code="01.02",
                step_major=1,
                step_minor=2,
                step_kind="NOTE",
                component="STAGE1_BUCKET",
                en_text="Step 2",
                zh_text="工步2",
                torque_nm=None,
                torque_unit_raw=None,
                tolerance_pct=None,
                checkpoint_code=None,
                witness_level="INFO",
                timing_tag=StepTimingTag.ON_TIME,
                idempotency_key="idem-lock-2",
                byte_start=90,
                byte_end=180,
            )

    def test_manual_upgrade_marks_old_sessions_stale_and_blocks_commit(self) -> None:
        self.store.create_session(
            session_id="s-ver",
            turbine_unit="GT-M701F-01",
            manual_id="GT9FA-HOT",
        )
        _, invalidated = self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=2,
            revision_code="REV-2",
            torque_specs=_sample_specs(),
            activate=True,
        )
        self.assertEqual(invalidated, ["s-ver"])
        stale_sess = self.store.get_session("s-ver")
        self.assertEqual(stale_sess.status, SessionStatus.STALE_MANUAL)

        with self.assertRaises(StaleManualVersionError):
            self.store.commit_signed_step(
                session_id="s-ver",
                expected_manual_version=1,
                expected_revision_seq=0,
                step_code="01.01",
                step_major=1,
                step_minor=1,
                step_kind="NOTE",
                component="STAGE1_BUCKET",
                en_text="Old manual text",
                zh_text="旧版文本",
                torque_nm=None,
                torque_unit_raw=None,
                tolerance_pct=None,
                checkpoint_code=None,
                witness_level="INFO",
                timing_tag=StepTimingTag.ON_TIME,
                idempotency_key="idem-stale-1",
                byte_start=0,
                byte_end=50,
            )

        rebound = self.store.rebind_session_manual("s-ver")
        self.assertEqual(rebound.status, SessionStatus.ACTIVE)
        self.assertEqual(rebound.bound_manual_version, 2)
        self.assertEqual(rebound.revision_seq, 1)

    def test_late_window_commit_preserves_higher_watermark(self) -> None:
        self.store.create_session(
            session_id="s-late",
            turbine_unit="GT-9FA-03",
            manual_id="GT9FA-HOT",
            initial_major=1,
            initial_minor=3,
        )
        receipt = self.store.commit_signed_step(
            session_id="s-late",
            expected_manual_version=1,
            expected_revision_seq=0,
            step_code="01.02",
            step_major=1,
            step_minor=2,
            step_kind="NOTE",
            component="STAGE1_BUCKET",
            en_text="Late shift-handover inspection note",
            zh_text="迟到交接班巡检补录",
            torque_nm=None,
            torque_unit_raw=None,
            tolerance_pct=None,
            checkpoint_code="QA-02",
            witness_level="QA",
            timing_tag=StepTimingTag.LATE_WINDOW,
            idempotency_key="idem-late-0102",
            byte_start=10,
            byte_end=100,
        )
        self.assertFalse(receipt.watermark_advanced)
        self.assertEqual(self.store.get_session("s-late").watermark, (1, 3))
        self.assertTrue(self.store.has_signed_step_code("s-late", "01.02"))

    def test_quarantine_log_and_missing_manual_error(self) -> None:
        entry = self.store.append_quarantine(
            session_id="s-q",
            manual_version=1,
            step_code="01.09",
            reason_code="STEP_SEQUENCE_GAP",
            detail="Skipped 01.02..01.08",
            byte_start=120,
            byte_end=240,
            raw_excerpt="STEP 01.09 [KIND=TORQUE]",
            metadata={"gap": 7},
        )
        self.assertEqual(entry.reason_code, "STEP_SEQUENCE_GAP")
        rows = self.store.list_quarantine_records("s-q")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].metadata["gap"], 7)
        with self.assertRaises(ManualNotFoundError):
            self.store.get_active_manual("NON-EXISTENT-MANUAL")


if __name__ == "__main__":
    unittest.main()
