"""Unit tests for malformed frame quarantine, byte-anchor resynchronization, and telemetry."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from turbine_taskcard_nlp.bilingual_utf8_bridge import (
    DecodeFaultReason,
    OffsetSpan,
    Utf8DecodeFault,
)
from turbine_taskcard_nlp.desync_step_quarantine import (
    DesyncStepQuarantineService,
    QuarantineSource,
    ResyncAction,
    find_next_step_anchor,
)
from turbine_taskcard_nlp.taskcard_step_fsm import (
    AnomalyCode,
    FsmAnomaly,
    FsmState,
    StepFrameDraft,
    StepKind,
)
from turbine_taskcard_nlp.torque_step_guard import (
    GuardDecision,
    GuardVerdictCode,
    StepSequenceCheck,
)
from turbine_taskcard_nlp.turbine_card_sqlite import (
    StepTimingTag,
    TorqueSpecBand,
    TurbineCardSqliteStore,
)


class TestDesyncStepQuarantine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TurbineCardSqliteStore(Path(self._tmp.name) / "q.sqlite3")
        self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=1,
            revision_code="REV-1",
            torque_specs={
                "ROTOR_TIEBOLT": TorqueSpecBand(
                    min_nm=Decimal("1350"),
                    max_nm=Decimal("1500"),
                    max_tolerance_pct=Decimal("5"),
                    require_hold=True,
                )
            },
            activate=True,
        )
        self.store.create_session(
            session_id="s-q",
            turbine_unit="GT-9FA-01",
            manual_id="GT9FA-HOT",
        )
        self.quarantine = DesyncStepQuarantineService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_find_next_step_anchor_ignores_inline_mentions_and_locates_line_start(self) -> None:
        buf = b"garbled \xff\xfe mention STEP 99.99 inline\r\n   STEP 01.02 [KIND=NOTE]\n"
        pos = find_next_step_anchor(buf, 0)
        self.assertGreater(pos, 0)
        self.assertTrue(buf[pos:].startswith(b"STEP 01.02"))
        self.assertEqual(find_next_step_anchor(b"no anchor here at all"), -1)

    def test_quarantine_utf8_fault_keeps_stream_open_and_records_hex(self) -> None:
        fault = Utf8DecodeFault(
            byte_start=14,
            byte_end=16,
            raw_hex="e4b8",
            reason=DecodeFaultReason.INVALID_CONTINUATION,
            detail="Broken CJK continuation",
        )
        outcome = self.quarantine.quarantine_utf8_fault(
            session_id="s-q",
            manual_version=1,
            fault=fault,
        )
        self.assertEqual(outcome.source, QuarantineSource.UTF8_BRIDGE)
        self.assertEqual(outcome.resync_action, ResyncAction.KEEP_STREAM_OPEN)
        self.assertEqual(outcome.entry.raw_excerpt, "0xe4b8")
        self.assertEqual(outcome.entry.byte_start, 14)

    def test_quarantine_fsm_anomaly_distinguishes_resync_and_stale_freeze(self) -> None:
        span = OffsetSpan(10, 45, 10, 45)
        desync_an = FsmAnomaly(
            code=AnomalyCode.FSM_ILLEGAL_TRANSITION,
            state=FsmState.STEP_HEADER,
            step_code="01.02",
            detail="Skipped [EN]",
            span=span,
            raw_excerpt="[ZH] out of order",
        )
        out1 = self.quarantine.quarantine_fsm_anomaly(
            session_id="s-q",
            manual_version=1,
            anomaly=desync_an,
        )
        self.assertEqual(out1.resync_action, ResyncAction.SKIP_TO_NEXT_STEP)

        stale_an = FsmAnomaly(
            code=AnomalyCode.FSM_STALE_DISCARDED,
            state=FsmState.EN_SOURCE,
            step_code="01.03",
            detail="Manual upgraded to v2",
            span=span,
            raw_excerpt="STEP 01.03",
        )
        out2 = self.quarantine.quarantine_fsm_anomaly(
            session_id="s-q",
            manual_version=1,
            anomaly=stale_an,
        )
        self.assertEqual(out2.resync_action, ResyncAction.FREEZE_STALE_SESSION)

    def test_quarantine_guard_rejection_logs_sequence_gap_metadata(self) -> None:
        span = OffsetSpan(50, 180, 50, 160)
        draft = StepFrameDraft(
            session_id="s-q",
            manual_version=1,
            step_code="01.05",
            step_major=1,
            step_minor=5,
            step_kind=StepKind.TORQUE,
            component="ROTOR_TIEBOLT",
            idempotency_key="idem-0105",
            en_text="Tighten bolt",
            zh_text="拧紧螺栓",
            en_span=span,
            zh_span=span,
            torque_readings=(),
            checkpoints=(),
            frame_span=span,
            raw_char_count=110,
        )
        decision = GuardDecision(
            accepted=False,
            verdict=GuardVerdictCode.STEP_SEQUENCE_GAP,
            timing_tag=StepTimingTag.ON_TIME,
            detail="Skipped 01.02..01.04",
            canonical_torque=None,
            sequence_check=StepSequenceCheck(
                expected_next=(1, 2),
                actual=(1, 5),
                timing_tag=StepTimingTag.ON_TIME,
                gap_steps=3,
                late_lag_steps=0,
                valid=False,
                verdict=GuardVerdictCode.STEP_SEQUENCE_GAP,
                detail="Gap 3",
            ),
            bilingual_numbers_checked=(),
        )
        out = self.quarantine.quarantine_guard_rejection(draft=draft, decision=decision)
        self.assertEqual(out.source, QuarantineSource.TORQUE_GUARD)
        self.assertEqual(out.entry.reason_code, "STEP_SEQUENCE_GAP")
        self.assertIn("01.02", out.resync_anchor_hint)

    def test_quarantine_stale_partial_and_backpressure_entries(self) -> None:
        out_stale = self.quarantine.quarantine_stale_partial(
            session_id="s-q",
            old_version=1,
            active_version=2,
            step_code="01.02",
            span=OffsetSpan(100, 150, 90, 130),
            raw_excerpt="STEP 01.02 stale",
        )
        self.assertEqual(out_stale.source, QuarantineSource.MANUAL_VERSION)
        self.assertEqual(out_stale.resync_action, ResyncAction.FREEZE_STALE_SESSION)

        out_bp = self.quarantine.quarantine_backpressure(
            session_id="s-q",
            manual_version=1,
            buffered_bytes=70000,
            limit_bytes=65536,
            byte_cursor=1024,
        )
        self.assertEqual(out_bp.source, QuarantineSource.BACKPRESSURE)
        self.assertEqual(out_bp.resync_action, ResyncAction.DROP_BUFFER_OVERFLOW)

    def test_session_stats_aggregates_counts_and_recoveries(self) -> None:
        span = OffsetSpan(0, 20, 0, 20)
        for idx in range(2):
            self.quarantine.quarantine_fsm_anomaly(
                session_id="s-q",
                manual_version=1,
                anomaly=FsmAnomaly(
                    code=AnomalyCode.FSM_TRUNCATED_EOF,
                    state=FsmState.EN_SOURCE,
                    step_code=f"01.0{idx + 1}",
                    detail="EOF cut",
                    span=span,
                    raw_excerpt="cut",
                ),
            )
        stats = self.quarantine.session_stats("s-q")
        self.assertEqual(stats.total_quarantined, 2)
        self.assertEqual(stats.resync_recoveries, 2)
        self.assertEqual(stats.by_reason["FSM_TRUNCATED_EOF"], 2)
        self.assertEqual(len(self.store.list_quarantine_records("s-q")), 2)


if __name__ == "__main__":
    unittest.main()
