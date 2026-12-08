"""Unit tests for the four-state sequential taskcard step FSM."""

from __future__ import annotations

import unittest

from turbine_taskcard_nlp.bilingual_utf8_bridge import BilingualUtf8Bridge
from turbine_taskcard_nlp.step_annotation_lexer import StepAnnotationLexer
from turbine_taskcard_nlp.taskcard_step_fsm import (
    AnomalyCode,
    FsmState,
    StepKind,
    TaskcardStepFsm,
    WitnessLevel,
)


def _feed_text(fsm: TaskcardStepFsm, text: str, *, finish: bool = False):
    bridge = BilingualUtf8Bridge()
    lexer = StepAnnotationLexer()
    dec = bridge.feed(text.encode("utf-8"))
    tokens = lexer.feed_units(dec.units)
    if finish:
        tail = bridge.flush()
        tokens.extend(lexer.feed_units(tail.units))
        tokens.extend(lexer.finish())
    res = fsm.feed_tokens(tokens)
    if finish:
        eof = fsm.finish()
        return res.segments + eof.segments, res.drafts + eof.drafts, res.anomalies + eof.anomalies
    return res.segments, res.drafts, res.anomalies


class TestTaskcardStepFsm(unittest.TestCase):
    def test_four_state_progression_for_torque_step_buffers_without_early_segments(self) -> None:
        fsm = TaskcardStepFsm(session_id="s1", manual_version=1)
        doc = (
            "STEP 01.01 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT]\n"
            "[EN] Tighten stage-1 tie-bolt to 1,420.5 N·m.\n"
            "[ZH] 拧紧一级拉杆螺栓至 1,420.5 N·m。\n"
            "<<TORQUE val=1,420.5 unit=N·m tol=3.0% seq=1/12>>\n"
            "<<CHECKPOINT code=TRQ-01 witness=HOLD>>\n"
            "ENDSTEP\n"
        )
        segments, drafts, anomalies = _feed_text(fsm, doc, finish=True)
        self.assertEqual(segments, ())
        self.assertEqual(anomalies, ())
        self.assertEqual(len(drafts), 1)
        draft = drafts[0]
        self.assertEqual(draft.step_code, "01.01")
        self.assertEqual(draft.step_kind, StepKind.TORQUE)
        self.assertEqual(draft.highest_witness, WitnessLevel.HOLD)
        self.assertTrue(draft.is_complete_bilingual)
        self.assertEqual(fsm.state, FsmState.IDLE)

    def test_note_step_emits_incremental_segments_before_endstep(self) -> None:
        fsm = TaskcardStepFsm(session_id="s-note", manual_version=1)
        seg1, dr1, an1 = _feed_text(
            fsm,
            "STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET]\n[EN] Inspect TBC coating.\n[ZH] 检查热障涂层。\n",
            finish=False,
        )
        self.assertEqual(an1, ())
        self.assertEqual(dr1, ())
        self.assertEqual(len(seg1), 1)
        self.assertEqual(seg1[0].lang, "EN")
        self.assertEqual(fsm.state, FsmState.ZH_ANNOTATION)

        seg2, dr2, an2 = _feed_text(fsm, "ENDSTEP\n", finish=True)
        self.assertEqual(an2, ())
        self.assertEqual(len(seg2), 1)
        self.assertEqual(seg2[0].lang, "ZH")
        self.assertEqual(len(dr2), 1)

    def test_illegal_transition_and_unclosed_resync_to_next_step(self) -> None:
        fsm = TaskcardStepFsm(session_id="s-desync", manual_version=1)
        doc = (
            "STEP 01.01 [KIND=TORQUE]\n"
            "[ZH] Missing EN section should trigger illegal transition.\n"
            "ENDSTEP\n"
            "STEP 01.02 [KIND=NOTE] [COMP=STAGE1_BUCKET]\n"
            "[EN] Recovered clean note after desync.\n"
            "[ZH] 重同步后恢复正常解析。\n"
            "ENDSTEP\n"
        )
        _, drafts, anomalies = _feed_text(fsm, doc, finish=True)
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0].code, AnomalyCode.FSM_ILLEGAL_TRANSITION)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].step_code, "01.02")

    def test_truncated_eof_frame_reports_anomaly_without_emitting_draft(self) -> None:
        fsm = TaskcardStepFsm(session_id="s-eof", manual_version=1)
        doc = (
            "STEP 01.01 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT]\n"
            "[EN] Half-written frame cut off by radio drop"
        )
        _, drafts, anomalies = _feed_text(fsm, doc, finish=True)
        self.assertEqual(drafts, ())
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0].code, AnomalyCode.FSM_TRUNCATED_EOF)
        self.assertEqual(fsm.state, FsmState.IDLE)

    def test_duplicate_section_and_missing_torque_block_rejected(self) -> None:
        fsm = TaskcardStepFsm(session_id="s-dup", manual_version=1)
        doc = (
            "STEP 01.01 [KIND=NOTE]\n[EN] First EN\n[EN] Duplicate EN\nENDSTEP\n"
            "STEP 01.02 [KIND=TORQUE]\n[EN] No torque tag\n[ZH] 缺少力矩块\nENDSTEP\n"
        )
        _, drafts, anomalies = _feed_text(fsm, doc, finish=True)
        self.assertEqual(drafts, ())
        codes = [a.code for a in anomalies]
        self.assertIn(AnomalyCode.FSM_DUPLICATE_SECTION, codes)
        self.assertIn(AnomalyCode.FSM_ILLEGAL_TRANSITION, codes)

    def test_frame_overflow_and_discard_partial_on_manual_switch(self) -> None:
        fsm = TaskcardStepFsm(session_id="s-ovf", manual_version=1, max_frame_chars=80)
        long_doc = (
            "STEP 01.01 [KIND=NOTE]\n[EN] " + ("X" * 120) + "\n[ZH] 超长帧\nENDSTEP\n"
        )
        _, drafts, anomalies = _feed_text(fsm, long_doc, finish=True)
        self.assertEqual(drafts, ())
        self.assertEqual(anomalies[0].code, AnomalyCode.FSM_FRAME_OVERFLOW)

        fsm2 = TaskcardStepFsm(session_id="s-stale", manual_version=1)
        _feed_text(fsm2, "STEP 01.03 [KIND=TORQUE]\n[EN] Uncommitted draft\n", finish=False)
        self.assertTrue(fsm2.has_partial_frame)
        discarded = fsm2.discard_partial("Manual switched to v2")
        self.assertIsNotNone(discarded)
        assert discarded is not None
        self.assertEqual(discarded.code, AnomalyCode.FSM_STALE_DISCARDED)
        self.assertEqual(fsm2.state, FsmState.IDLE)


if __name__ == "__main__":
    unittest.main()
