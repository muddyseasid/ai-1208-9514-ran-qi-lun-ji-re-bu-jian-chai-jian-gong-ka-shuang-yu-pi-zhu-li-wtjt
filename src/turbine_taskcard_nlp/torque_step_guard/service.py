"""Step continuation, exact torque unit conversion, bilingual consistency, and manual checks."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional

from turbine_taskcard_nlp.taskcard_step_fsm.contracts import (
    StepFrameDraft,
    StepKind,
    WitnessLevel,
)
from turbine_taskcard_nlp.torque_step_guard.contracts import (
    CanonicalTorque,
    GuardDecision,
    GuardVerdictCode,
    StepSequenceCheck,
)
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import (
    ManualRevisionRecord,
    StepTimingTag,
)

TORQUE_QUANT = Decimal("0.0001")
PCT_QUANT = Decimal("0.01")

TORQUE_UNIT_FACTORS: dict[str, Decimal] = {
    "n·m": Decimal("1.0000"),
    "nm": Decimal("1.0000"),
    "n-m": Decimal("1.0000"),
    "n*m": Decimal("1.0000"),
    "ft-lb": Decimal("1.3558179483"),
    "ft·lb": Decimal("1.3558179483"),
    "ftlb": Decimal("1.3558179483"),
    "lbf-ft": Decimal("1.3558179483"),
    "lbf·ft": Decimal("1.3558179483"),
    "kgf·m": Decimal("9.8066500000"),
    "kgf-m": Decimal("9.8066500000"),
    "kgfm": Decimal("9.8066500000"),
    "kg-m": Decimal("9.8066500000"),
    "in-lb": Decimal("0.1129848290"),
    "in·lb": Decimal("0.1129848290"),
    "inlb": Decimal("0.1129848290"),
    "lbf-in": Decimal("0.1129848290"),
}

_TEXT_TORQUE_RE = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(N·m|Nm|N-m|ft-lb|ft·lb|lbf-ft|kgf·m|kgf-m|in-lb|in·lb)\b",
    re.IGNORECASE,
)


def normalize_unit_key(raw_unit: str) -> str:
    return raw_unit.strip().lower().replace(" ", "")


def parse_decimal_value(raw: str) -> Decimal:
    cleaned = raw.strip().replace(",", "").replace("±", "").replace("+", "").rstrip("%")
    if not cleaned:
        raise ValueError("Empty numeric value")
    try:
        val = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric literal {raw!r}") from exc
    if not val.is_finite() or val <= Decimal("0"):
        raise ValueError(f"Numeric value must be finite and positive, got {raw!r}")
    return val


def convert_torque_to_nm(
    raw_val: str,
    raw_unit: str,
    raw_tol: str = "5.0%",
    seq_slot: str = "",
) -> CanonicalTorque:
    unit_key = normalize_unit_key(raw_unit)
    factor = TORQUE_UNIT_FACTORS.get(unit_key)
    if factor is None:
        raise KeyError(f"Unsupported torque unit {raw_unit!r}")
    num = parse_decimal_value(raw_val)
    tol_clean = raw_tol.strip() or "5.0%"
    tol = parse_decimal_value(tol_clean).quantize(PCT_QUANT, rounding=ROUND_HALF_UP)
    val_nm = (num * factor).quantize(TORQUE_QUANT, rounding=ROUND_HALF_UP)
    return CanonicalTorque(
        raw_value=raw_val.strip(),
        raw_unit=raw_unit.strip(),
        value_nm=val_nm,
        tolerance_pct=tol,
        seq_slot=seq_slot.strip(),
    )


def extract_bilingual_torque_mentions_nm(text: str) -> list[tuple[str, Decimal]]:
    results: list[tuple[str, Decimal]] = []
    for match in _TEXT_TORQUE_RE.finditer(text):
        val_str, unit_str = match.group(1), match.group(2)
        unit_key = normalize_unit_key(unit_str)
        factor = TORQUE_UNIT_FACTORS.get(unit_key)
        if factor is None:
            continue
        try:
            num = parse_decimal_value(val_str)
        except ValueError:
            continue
        nm = (num * factor).quantize(TORQUE_QUANT, rounding=ROUND_HALF_UP)
        results.append((f"{val_str} {unit_str}", nm))
    return results


class TorqueStepGuard:
    """Validates step sequence continuity, late windows, torque tolerances, and manual versions."""

    def __init__(self, *, bilingual_rel_tolerance: Decimal = Decimal("0.015")) -> None:
        self._bilingual_rel_tol = bilingual_rel_tolerance

    def check_step_continuation(
        self,
        *,
        step_major: int,
        step_minor: int,
        watermark: tuple[int, int],
        manual: ManualRevisionRecord,
        already_signed: bool,
    ) -> StepSequenceCheck:
        wm_major, wm_minor = watermark
        expected = (1, 1) if watermark == (0, 0) else (wm_major, wm_minor + 1)
        actual = (step_major, step_minor)

        if step_major not in manual.allowed_majors or step_minor < 1:
            return StepSequenceCheck(
                expected_next=expected,
                actual=actual,
                timing_tag=StepTimingTag.ON_TIME,
                gap_steps=0,
                late_lag_steps=0,
                valid=False,
                verdict=GuardVerdictCode.INVALID_CHAPTER,
                detail=f"Step {step_major:02d}.{step_minor:02d} outside allowed chapters {manual.allowed_majors}",
            )

        if watermark == (0, 0):
            if step_minor == 1:
                return StepSequenceCheck(
                    expected_next=(step_major, 1),
                    actual=actual,
                    timing_tag=StepTimingTag.ON_TIME,
                    gap_steps=0,
                    late_lag_steps=0,
                    valid=True,
                    verdict=GuardVerdictCode.OK,
                    detail=f"Initial step {step_major:02d}.{step_minor:02d} accepted",
                )
            return StepSequenceCheck(
                expected_next=(step_major, 1),
                actual=actual,
                timing_tag=StepTimingTag.ON_TIME,
                gap_steps=step_minor - 1,
                late_lag_steps=0,
                valid=False,
                verdict=GuardVerdictCode.STEP_SEQUENCE_GAP,
                detail=f"Initial step must start at minor 01, got {step_major:02d}.{step_minor:02d}",
            )

        if step_major == wm_major:
            if step_minor == wm_minor + 1:
                return StepSequenceCheck(
                    expected_next=expected,
                    actual=actual,
                    timing_tag=StepTimingTag.ON_TIME,
                    gap_steps=0,
                    late_lag_steps=0,
                    valid=True,
                    verdict=GuardVerdictCode.OK,
                    detail="Exact sequential continuation",
                )
            if step_minor > wm_minor + 1:
                gap = step_minor - wm_minor - 1
                return StepSequenceCheck(
                    expected_next=expected,
                    actual=actual,
                    timing_tag=StepTimingTag.ON_TIME,
                    gap_steps=gap,
                    late_lag_steps=0,
                    valid=False,
                    verdict=GuardVerdictCode.STEP_SEQUENCE_GAP,
                    detail=f"Skipped {gap} step(s) after {wm_major:02d}.{wm_minor:02d} before {step_major:02d}.{step_minor:02d}",
                )
            # step_minor <= wm_minor: check duplicate or late-arrival window.
            if already_signed:
                return StepSequenceCheck(
                    expected_next=expected,
                    actual=actual,
                    timing_tag=StepTimingTag.ON_TIME,
                    gap_steps=0,
                    late_lag_steps=wm_minor - step_minor,
                    valid=False,
                    verdict=GuardVerdictCode.DUPLICATE_STEP_CODE,
                    detail=f"Step {step_major:02d}.{step_minor:02d} was already signed in this session",
                )
            lag = wm_minor - step_minor
            if 0 < lag <= manual.late_window_steps:
                return StepSequenceCheck(
                    expected_next=expected,
                    actual=actual,
                    timing_tag=StepTimingTag.LATE_WINDOW,
                    gap_steps=0,
                    late_lag_steps=lag,
                    valid=True,
                    verdict=GuardVerdictCode.OK,
                    detail=f"Late step {step_major:02d}.{step_minor:02d} accepted within window (lag={lag})",
                )
            return StepSequenceCheck(
                expected_next=expected,
                actual=actual,
                timing_tag=StepTimingTag.LATE_WINDOW,
                gap_steps=0,
                late_lag_steps=lag,
                valid=False,
                verdict=GuardVerdictCode.STEP_TOO_LATE,
                detail=f"Step {step_major:02d}.{step_minor:02d} lags watermark by {lag} > {manual.late_window_steps}",
            )

        if step_major == wm_major + 1 and step_minor == 1:
            return StepSequenceCheck(
                expected_next=(wm_major + 1, 1),
                actual=actual,
                timing_tag=StepTimingTag.ON_TIME,
                gap_steps=0,
                late_lag_steps=0,
                valid=True,
                verdict=GuardVerdictCode.OK,
                detail=f"Advanced cleanly to chapter {step_major:02d}.01",
            )

        if step_major > wm_major:
            return StepSequenceCheck(
                expected_next=expected,
                actual=actual,
                timing_tag=StepTimingTag.ON_TIME,
                gap_steps=max(1, step_minor),
                late_lag_steps=0,
                valid=False,
                verdict=GuardVerdictCode.STEP_SEQUENCE_GAP,
                detail=f"Chapter jump from {wm_major:02d}.{wm_minor:02d} to {step_major:02d}.{step_minor:02d}",
            )

        return StepSequenceCheck(
            expected_next=expected,
            actual=actual,
            timing_tag=StepTimingTag.LATE_WINDOW,
            gap_steps=0,
            late_lag_steps=manual.late_window_steps + 1,
            valid=False,
            verdict=GuardVerdictCode.STEP_TOO_LATE,
            detail=f"Step {step_major:02d}.{step_minor:02d} belongs to closed earlier chapter",
        )

    def verify_draft(
        self,
        *,
        draft: StepFrameDraft,
        active_manual: ManualRevisionRecord,
        watermark: tuple[int, int],
        already_signed: bool,
    ) -> GuardDecision:
        seq_check = self.check_step_continuation(
            step_major=draft.step_major,
            step_minor=draft.step_minor,
            watermark=watermark,
            manual=active_manual,
            already_signed=already_signed,
        )

        if draft.manual_version != active_manual.version:
            return GuardDecision(
                accepted=False,
                verdict=GuardVerdictCode.STALE_MANUAL_VERSION,
                timing_tag=seq_check.timing_tag,
                detail=f"Draft manual v{draft.manual_version} != active v{active_manual.version}",
                canonical_torque=None,
                sequence_check=seq_check,
                bilingual_numbers_checked=(),
            )

        if not draft.is_complete_bilingual:
            return GuardDecision(
                accepted=False,
                verdict=GuardVerdictCode.BILINGUAL_INCOMPLETE,
                timing_tag=seq_check.timing_tag,
                detail=f"Step {draft.step_code} requires both non-empty [EN] and [ZH] annotations",
                canonical_torque=None,
                sequence_check=seq_check,
                bilingual_numbers_checked=(),
            )

        if not seq_check.valid:
            return GuardDecision(
                accepted=False,
                verdict=seq_check.verdict,
                timing_tag=seq_check.timing_tag,
                detail=seq_check.detail,
                canonical_torque=None,
                sequence_check=seq_check,
                bilingual_numbers_checked=(),
            )

        canonical: Optional[CanonicalTorque] = None
        checked_nums: list[str] = []

        if draft.step_kind == StepKind.TORQUE or draft.torque_readings:
            if not draft.torque_readings:
                return GuardDecision(
                    accepted=False,
                    verdict=GuardVerdictCode.MISSING_TORQUE_BLOCK,
                    timing_tag=seq_check.timing_tag,
                    detail=f"TORQUE step {draft.step_code} missing <<TORQUE ...>> reading",
                    canonical_torque=None,
                    sequence_check=seq_check,
                    bilingual_numbers_checked=(),
                )
            primary = draft.torque_readings[-1]
            try:
                canonical = convert_torque_to_nm(
                    primary.raw_val,
                    primary.raw_unit,
                    primary.raw_tol,
                    primary.seq_slot,
                )
            except KeyError as exc:
                return GuardDecision(
                    accepted=False,
                    verdict=GuardVerdictCode.UNSUPPORTED_TORQUE_UNIT,
                    timing_tag=seq_check.timing_tag,
                    detail=str(exc),
                    canonical_torque=None,
                    sequence_check=seq_check,
                    bilingual_numbers_checked=(),
                )
            except ValueError as exc:
                return GuardDecision(
                    accepted=False,
                    verdict=GuardVerdictCode.INVALID_TORQUE_VALUE,
                    timing_tag=seq_check.timing_tag,
                    detail=str(exc),
                    canonical_torque=None,
                    sequence_check=seq_check,
                    bilingual_numbers_checked=(),
                )

            spec = active_manual.torque_specs.get(draft.component)
            if spec is not None:
                if canonical.value_nm < spec.min_nm or canonical.value_nm > spec.max_nm:
                    return GuardDecision(
                        accepted=False,
                        verdict=GuardVerdictCode.TORQUE_OUT_OF_SPEC,
                        timing_tag=seq_check.timing_tag,
                        detail=(
                            f"Component {draft.component} torque {canonical.value_nm} N·m "
                            f"outside [{spec.min_nm}, {spec.max_nm}] N·m"
                        ),
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=(),
                    )
                if canonical.tolerance_pct > spec.max_tolerance_pct:
                    return GuardDecision(
                        accepted=False,
                        verdict=GuardVerdictCode.TOLERANCE_OUT_OF_SPEC,
                        timing_tag=seq_check.timing_tag,
                        detail=(
                            f"Tolerance {canonical.tolerance_pct}% exceeds "
                            f"manual max {spec.max_tolerance_pct}% for {draft.component}"
                        ),
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=(),
                    )
                if spec.require_hold and draft.highest_witness != WitnessLevel.HOLD:
                    return GuardDecision(
                        accepted=False,
                        verdict=GuardVerdictCode.MISSING_HOLD_WITNESS,
                        timing_tag=seq_check.timing_tag,
                        detail=f"Component {draft.component} requires witness=HOLD checkpoint",
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=(),
                    )

            en_mentions = extract_bilingual_torque_mentions_nm(draft.en_text)
            zh_mentions = extract_bilingual_torque_mentions_nm(draft.zh_text)
            for label, val_nm in en_mentions + zh_mentions:
                checked_nums.append(f"{label}={val_nm}N·m")
                rel_diff = abs(val_nm - canonical.value_nm) / canonical.value_nm
                if rel_diff > self._bilingual_rel_tol:
                    return GuardDecision(
                        accepted=False,
                        verdict=GuardVerdictCode.BILINGUAL_TORQUE_MISMATCH,
                        timing_tag=seq_check.timing_tag,
                        detail=(
                            f"Bilingual text mention {label} ({val_nm} N·m) conflicts "
                            f"with <<TORQUE>> {canonical.value_nm} N·m"
                        ),
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=tuple(checked_nums),
                    )

        return GuardDecision(
            accepted=True,
            verdict=GuardVerdictCode.OK,
            timing_tag=seq_check.timing_tag,
            detail=seq_check.detail,
            canonical_torque=canonical,
            sequence_check=seq_check,
            bilingual_numbers_checked=tuple(checked_nums),
        )
