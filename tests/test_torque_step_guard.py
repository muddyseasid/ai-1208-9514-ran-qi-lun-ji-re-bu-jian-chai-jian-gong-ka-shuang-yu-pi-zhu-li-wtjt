"""Unit tests for step continuation, late arrival windows, torque conversion, and manual guard."""

from __future__ import annotations

import unittest
from decimal import Decimal

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import OffsetSpan
from turbine_taskcard_nlp.taskcard_step_fsm import (
    CheckpointTag,
    StepFrameDraft,
    StepKind,
    TorqueReadingRaw,
    WitnessLevel,
)
from turbine_taskcard_nlp.torque_step_guard import (
    GuardVerdictCode,
    TorqueStepGuard,
    convert_torque_to_nm,
)
from turbine_taskcard_nlp.turbine_card_sqlite import (
    ManualRevisionRecord,
    StepTimingTag,
    TorqueSpecBand,
)


def _manual(version: int = 1, late_window: int = 2) -> ManualRevisionRecord:
    return ManualRevisionRecord(
        manual_id="GT9FA-HOT",
        version=version,
        revision_code=f"REV-{version}",
        is_active=True,
        late_window_steps=late_window,
        allowed_majors=(1, 2, 3),
        torque_specs={
            "ROTOR_TIEBOLT": TorqueSpecBand(
                min_nm=Decimal("1350.0"),
                max_nm=Decimal("1500.0"),
                max_tolerance_pct=Decimal("4.5"),
                require_hold=True,
            ),
            "NOZZLE_SHROUD": TorqueSpecBand(
                min_nm=Decimal("420.0"),
                max_nm=Decimal("540.0"),
                max_tolerance_pct=Decimal("5.0"),
                require_hold=False,
            ),
        },
        created_at="2026-12-08T00:00:00Z",
    )


def _draft(
    *,
    major: int = 1,
    minor: int = 1,
    manual_version: int = 1,
    kind: StepKind = StepKind.TORQUE,
    component: str = "ROTOR_TIEBOLT",
    en_text: str = "Tighten tie-bolt to 1,420.5 N·m.",
    zh_text: str = "拧紧拉杆螺栓至 1,420.5 N·m。",
    torque_val: str = "1,420.5",
    torque_unit: str = "N·m",
    torque_tol: str = "3.5%",
    witness: WitnessLevel = WitnessLevel.HOLD,
    phase: str = "FINAL",
) -> StepFrameDraft:
    span = OffsetSpan(0, 120, 0, 100)
    torques = (
        (TorqueReadingRaw(torque_val, torque_unit, torque_tol, "1/12", span, phase),)
        if kind == StepKind.TORQUE
        else ()
    )
    return StepFrameDraft(
        session_id="s-guard",
        manual_version=manual_version,
        step_code=f"{major:02d}.{minor:02d}",
        step_major=major,
        step_minor=minor,
        step_kind=kind,
        component=component,
        idempotency_key=f"idem-{major}-{minor}",
        en_text=en_text,
        zh_text=zh_text,
        en_span=span,
        zh_span=span,
        torque_readings=torques,
        checkpoints=(CheckpointTag("TRQ-01", witness, span),),
        frame_span=span,
        raw_char_count=100,
    )


class TestTorqueStepGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = TorqueStepGuard()
        self.manual = _manual()

    def test_exact_torque_unit_conversions_to_nm(self) -> None:
        nm_from_ftlb = convert_torque_to_nm("1,047.70", "ft-lb", "3.0%")
        self.assertAlmostEqual(float(nm_from_ftlb.value_nm), 1420.4905, places=3)
        nm_from_kgfm = convert_torque_to_nm("145.0", "kgf·m", "2.5%")
        self.assertEqual(nm_from_kgfm.value_nm, Decimal("1421.9643"))
        nm_from_inlb = convert_torque_to_nm("4,248.4", "in-lb", "4.0%")
        self.assertAlmostEqual(float(nm_from_inlb.value_nm), 480.0047, places=3)

    def test_late_window_step_accepted_and_step_gap_rejected(self) -> None:
        # Watermark at 01.03: late arrival 01.02 (lag=1 <= 2) is accepted & tagged LATE_WINDOW.
        late_draft = _draft(major=1, minor=2, kind=StepKind.NOTE, component="NOZZLE_SHROUD")
        late_dec = self.guard.verify_draft(
            draft=late_draft,
            active_manual=self.manual,
            watermark=(1, 3),
            already_signed=False,
        )
        self.assertTrue(late_dec.accepted)
        self.assertEqual(late_dec.timing_tag, StepTimingTag.LATE_WINDOW)
        self.assertEqual(late_dec.sequence_check.late_lag_steps, 1)

        # Too late (01.01 when watermark is 01.05, lag=4 > 2) is rejected.
        too_late = self.guard.verify_draft(
            draft=_draft(major=1, minor=1, kind=StepKind.NOTE, component="NOZZLE_SHROUD"),
            active_manual=self.manual,
            watermark=(1, 5),
            already_signed=False,
        )
        self.assertFalse(too_late.accepted)
        self.assertEqual(too_late.verdict, GuardVerdictCode.STEP_TOO_LATE)

        # Step jump 01.05 after watermark 01.03 is rejected as STEP_SEQUENCE_GAP.
        gap_dec = self.guard.verify_draft(
            draft=_draft(major=1, minor=5),
            active_manual=self.manual,
            watermark=(1, 3),
            already_signed=False,
        )
        self.assertFalse(gap_dec.accepted)
        self.assertEqual(gap_dec.verdict, GuardVerdictCode.STEP_SEQUENCE_GAP)
        self.assertEqual(gap_dec.sequence_check.gap_steps, 1)

    def test_chapter_rollover_and_duplicate_step_rejection(self) -> None:
        rollover = self.guard.verify_draft(
            draft=_draft(major=2, minor=1),
            active_manual=self.manual,
            watermark=(1, 4),
            already_signed=False,
        )
        self.assertTrue(rollover.accepted)
        self.assertEqual(rollover.timing_tag, StepTimingTag.ON_TIME)

        dup = self.guard.verify_draft(
            draft=_draft(major=1, minor=3),
            active_manual=self.manual,
            watermark=(1, 4),
            already_signed=True,
        )
        self.assertFalse(dup.accepted)
        self.assertEqual(dup.verdict, GuardVerdictCode.DUPLICATE_STEP_CODE)

    def test_bilingual_numeric_mismatch_and_unit_equivalence(self) -> None:
        # EN specifies ft-lb equivalent to 480 N·m, ZH specifies 480 N·m -> consistent!
        ok_cross = self.guard.verify_draft(
            draft=_draft(
                major=1,
                minor=1,
                component="NOZZLE_SHROUD",
                en_text="Tighten shroud bolts to 354.03 ft-lb.",
                zh_text="静叶环螺栓力矩 480.0 N·m。",
                torque_val="354.03",
                torque_unit="ft-lb",
                torque_tol="3.0%",
                witness=WitnessLevel.QA,
            ),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertTrue(ok_cross.accepted)

        # ZH mistranslates 1,420.5 as 1,240.5 -> rejected as BILINGUAL_TORQUE_MISMATCH.
        bad_zh = self.guard.verify_draft(
            draft=_draft(
                major=1,
                minor=1,
                en_text="Tighten bolt to 1,420.5 N·m.",
                zh_text="误录为 1,240.5 N·m。",
            ),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(bad_zh.accepted)
        self.assertEqual(bad_zh.verdict, GuardVerdictCode.BILINGUAL_TORQUE_MISMATCH)

    def test_torque_band_tolerance_and_hold_witness_enforcement(self) -> None:
        over_torque = self.guard.verify_draft(
            draft=_draft(
                en_text="Apply 1,620.0 N·m.",
                zh_text="施加 1,620.0 N·m。",
                torque_val="1,620.0",
            ),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertEqual(over_torque.verdict, GuardVerdictCode.TORQUE_OUT_OF_SPEC)

        over_tol = self.guard.verify_draft(
            draft=_draft(torque_tol="7.5%"),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertEqual(over_tol.verdict, GuardVerdictCode.TOLERANCE_OUT_OF_SPEC)

        no_hold = self.guard.verify_draft(
            draft=_draft(witness=WitnessLevel.QA),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertEqual(no_hold.verdict, GuardVerdictCode.MISSING_HOLD_WITNESS)

    def test_stale_manual_version_rejected_before_torque_signoff(self) -> None:
        decision = self.guard.verify_draft(
            draft=_draft(manual_version=1),
            active_manual=_manual(version=2),
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.verdict, GuardVerdictCode.STALE_MANUAL_VERSION)


    def test_pretorque_below_final_lower_bound_still_compliant(self) -> None:
        # Explicit PHASE=PRE reading below final min_nm (1350) is a valid pre-tightening pass.
        pre = self.guard.verify_draft(
            draft=_draft(
                en_text="Pre-tighten tie-bolt to 900.0 N·m.",
                zh_text="预紧拉杆螺栓至 900.0 N·m。",
                torque_val="900.0",
                torque_tol="3.0%",
                witness=WitnessLevel.WITNESS,
                phase="PRE",
            ),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertTrue(pre.accepted, pre.detail)
        self.assertEqual(pre.canonical_torque.phase, "PRE")

        # Legacy card omitting PHASE: prose says pre-tighten, below final min -> accepted.
        legacy_pre = self.guard.verify_draft(
            draft=_draft(
                en_text="Pre-tighten tie-bolt to 900.0 N·m.",
                zh_text="预紧拉杆螺栓至 900.0 N·m。",
                torque_val="900.0",
                torque_tol="3.0%",
                witness=WitnessLevel.WITNESS,
                phase="",
            ),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertTrue(legacy_pre.accepted, legacy_pre.detail)
        self.assertEqual(legacy_pre.canonical_torque.phase, "PRE")

    def test_final_below_lower_bound_rejected_and_ambiguous_flagged(self) -> None:
        final_low = self.guard.verify_draft(
            draft=_draft(
                en_text="Final tighten tie-bolt to 1,200.0 N·m.",
                zh_text="终紧拉杆螺栓至 1,200.0 N·m。",
                torque_val="1,200.0",
                witness=WitnessLevel.HOLD,
                phase="FINAL",
            ),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(final_low.accepted)
        self.assertEqual(final_low.verdict, GuardVerdictCode.TORQUE_OUT_OF_SPEC)

        # Legacy unlabelled reading below min, no pre/final wording, manual forbids ambiguity.
        strict_manual = ManualRevisionRecord(
            manual_id="GT9FA-HOT",
            version=1,
            revision_code="REV-1",
            is_active=True,
            late_window_steps=2,
            allowed_majors=(1, 2, 3),
            torque_specs={
                "ROTOR_TIEBOLT": TorqueSpecBand(
                    min_nm=Decimal("1350.0"),
                    max_nm=Decimal("1500.0"),
                    max_tolerance_pct=Decimal("4.5"),
                    require_hold=True,
                    allow_legacy_phase_ambiguity=False,
                )
            },
            created_at="2026-12-08T00:00:00Z",
        )
        amb = self.guard.verify_draft(
            draft=_draft(torque_val="1,200.0", witness=WitnessLevel.HOLD, phase=""),
            active_manual=strict_manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(amb.accepted)
        self.assertEqual(amb.verdict, GuardVerdictCode.TORQUE_PHASE_AMBIGUOUS)

    def test_prior_over_torque_blocks_final_pass(self) -> None:
        span = OffsetSpan(0, 120, 0, 100)
        draft = _draft(
            en_text="Final tighten tie-bolt to 1,420.0 N·m.",
            zh_text="终紧拉杆螺栓至 1,420.0 N·m。",
            torque_val="1,420.0",
            witness=WitnessLevel.HOLD,
        )
        # Replace torque_readings with a prior over-torque pass followed by an in-band final pass.
        draft = StepFrameDraft(
            session_id=draft.session_id,
            manual_version=draft.manual_version,
            step_code=draft.step_code,
            step_major=draft.step_major,
            step_minor=draft.step_minor,
            step_kind=draft.step_kind,
            component=draft.component,
            idempotency_key=draft.idempotency_key,
            en_text=draft.en_text,
            zh_text=draft.zh_text,
            en_span=draft.en_span,
            zh_span=draft.zh_span,
            torque_readings=(
                TorqueReadingRaw("1,650.0", "N·m", "3.0%", "1/2", span, "PRE"),
                TorqueReadingRaw("1,420.0", "N·m", "3.0%", "2/2", span, "FINAL"),
            ),
            checkpoints=draft.checkpoints,
            frame_span=draft.frame_span,
            raw_char_count=draft.raw_char_count,
        )
        dec = self.guard.verify_draft(
            draft=draft,
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(dec.accepted)
        self.assertEqual(dec.verdict, GuardVerdictCode.TORQUE_OUT_OF_SPEC)
        self.assertIn("prior over-torque", dec.detail)

    def test_prior_illegal_unit_blocks_final_pass(self) -> None:
        span = OffsetSpan(0, 120, 0, 100)
        draft = _draft(
            en_text="Final tighten tie-bolt to 1,420.0 N·m.",
            zh_text="终紧拉杆螺栓至 1,420.0 N·m。",
            torque_val="1,420.0",
            witness=WitnessLevel.HOLD,
        )
        draft = StepFrameDraft(
            session_id=draft.session_id,
            manual_version=draft.manual_version,
            step_code=draft.step_code,
            step_major=draft.step_major,
            step_minor=draft.step_minor,
            step_kind=draft.step_kind,
            component=draft.component,
            idempotency_key=draft.idempotency_key,
            en_text=draft.en_text,
            zh_text=draft.zh_text,
            en_span=draft.en_span,
            zh_span=draft.zh_span,
            torque_readings=(
                TorqueReadingRaw("100.0", "bar", "3.0%", "1/2", span, "PRE"),
                TorqueReadingRaw("1,420.0", "N·m", "3.0%", "2/2", span, "FINAL"),
            ),
            checkpoints=draft.checkpoints,
            frame_span=draft.frame_span,
            raw_char_count=draft.raw_char_count,
        )
        dec = self.guard.verify_draft(
            draft=draft,
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(dec.accepted)
        self.assertEqual(dec.verdict, GuardVerdictCode.UNSUPPORTED_TORQUE_UNIT)

    def test_unknown_component_cannot_be_signed(self) -> None:
        dec = self.guard.verify_draft(
            draft=_draft(component="MYSTERY_PART"),
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(dec.accepted)
        self.assertEqual(dec.verdict, GuardVerdictCode.UNKNOWN_COMPONENT)

    def test_clearance_step_requires_witness_checkpoint(self) -> None:
        span = OffsetSpan(0, 120, 0, 100)
        base = _draft(
            kind=StepKind.CLEARANCE,
            component="ROTOR_TIEBOLT",
            en_text="Measure axial clearance 0.20 mm.",
            zh_text="测量轴向间隙 0.20 mm。",
            witness=WitnessLevel.INFO,
        )
        no_witness = StepFrameDraft(
            session_id=base.session_id,
            manual_version=base.manual_version,
            step_code=base.step_code,
            step_major=base.step_major,
            step_minor=base.step_minor,
            step_kind=StepKind.CLEARANCE,
            component=base.component,
            idempotency_key=base.idempotency_key,
            en_text=base.en_text,
            zh_text=base.zh_text,
            en_span=base.en_span,
            zh_span=base.zh_span,
            torque_readings=(),
            checkpoints=(),
            frame_span=base.frame_span,
            raw_char_count=base.raw_char_count,
        )
        dec = self.guard.verify_draft(
            draft=no_witness,
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertFalse(dec.accepted)
        self.assertEqual(dec.verdict, GuardVerdictCode.MISSING_CLEARANCE_WITNESS)

        with_witness = StepFrameDraft(
            session_id=base.session_id,
            manual_version=base.manual_version,
            step_code=base.step_code,
            step_major=base.step_major,
            step_minor=base.step_minor,
            step_kind=StepKind.CLEARANCE,
            component=base.component,
            idempotency_key=base.idempotency_key,
            en_text=base.en_text,
            zh_text=base.zh_text,
            en_span=base.en_span,
            zh_span=base.zh_span,
            torque_readings=(),
            checkpoints=(CheckpointTag("CLR-01", WitnessLevel.WITNESS, span),),
            frame_span=base.frame_span,
            raw_char_count=base.raw_char_count,
        )
        ok = self.guard.verify_draft(
            draft=with_witness,
            active_manual=self.manual,
            watermark=(0, 0),
            already_signed=False,
        )
        self.assertTrue(ok.accepted, ok.detail)



if __name__ == "__main__":
    unittest.main()
