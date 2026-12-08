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
    TorquePhase,
)
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import (
    ManualRevisionRecord,
    StepTimingTag,
    TorqueSpecBand,
)

TORQUE_QUANT = Decimal("0.0001")
PCT_QUANT = Decimal("0.01")

_PRE_TEXT_RE = re.compile(
    r"pre[-\s]?(?:torque|tighten\w*)|initial\s+(?:torque|tighten\w*)|预紧|初紧|预扭",
    re.IGNORECASE,
)
_FINAL_TEXT_RE = re.compile(
    r"final\s+(?:torque|tighten\w*)|re[-\s]?torque\w*|终紧|复紧|最终",
    re.IGNORECASE,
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
    phase: str = TorquePhase.FINAL.value,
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
        phase=phase,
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


def parse_torque_phase(raw_phase: str) -> Optional[TorquePhase]:
    """Map an explicit PHASE label to a tightening phase; None means no label."""
    if not raw_phase or not raw_phase.strip():
        return None
    key = raw_phase.strip().lower().replace(" ", "").replace("-", "").replace("_", "")
    if key in {
        "pre",
        "pretorque",
        "pretighten",
        "pretightening",
        "initial",
        "initialtorque",
        "预紧",
        "初紧",
        "预扭",
    }:
        return TorquePhase.PRE
    if key in {
        "final",
        "finaltorque",
        "retorque",
        "finaltightening",
        "终紧",
        "复紧",
        "最终",
    }:
        return TorquePhase.FINAL
    return TorquePhase.UNKNOWN


def infer_phase_from_text(en_text: str, zh_text: str) -> Optional[TorquePhase]:
    """Infer pre/final tightening from bilingual prose when the card omits PHASE."""
    has_final = bool(_FINAL_TEXT_RE.search(en_text) or _FINAL_TEXT_RE.search(zh_text))
    has_pre = bool(_PRE_TEXT_RE.search(en_text) or _PRE_TEXT_RE.search(zh_text))
    if has_final and not has_pre:
        return TorquePhase.FINAL
    if has_pre and not has_final:
        return TorquePhase.PRE
    return None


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

    def _evaluate_torque_band(
        self,
        *,
        draft: StepFrameDraft,
        primary,
        canonical: CanonicalTorque,
        spec: TorqueSpecBand,
        seq_check: StepSequenceCheck,
    ) -> tuple[Optional[GuardDecision], CanonicalTorque]:
        """Apply phase-aware torque band, tolerance, and witness rules.

        Returns ``(rejection, canonical)``; ``rejection`` is None when the
        reading is acceptable and ``canonical`` carries the resolved phase.
        """
        explicit_phase = parse_torque_phase(getattr(primary, "raw_phase", "") or "")
        if explicit_phase is TorquePhase.UNKNOWN:
            return (
                GuardDecision(
                    accepted=False,
                    verdict=GuardVerdictCode.INVALID_TORQUE_PHASE,
                    timing_tag=seq_check.timing_tag,
                    detail=f"Unrecognised torque phase label {getattr(primary, 'raw_phase', '')!r}",
                    canonical_torque=canonical,
                    sequence_check=seq_check,
                    bilingual_numbers_checked=(),
                ),
                canonical,
            )

        effective_phase = explicit_phase
        if effective_phase is None:
            effective_phase = infer_phase_from_text(draft.en_text, draft.zh_text)

        phase = effective_phase or TorquePhase.UNKNOWN
        legacy_ambiguous = effective_phase is None

        if phase is TorquePhase.PRE:
            # An explicitly identified pre-tightening pass must stay within its
            # own band (if published) and must never exceed the final upper
            # bound, which would mean prior over-torque.
            pre_upper = spec.pre_max_nm if spec.pre_max_nm is not None else spec.max_nm
            pre_lower = spec.pre_min_nm
            if pre_lower is not None and canonical.value_nm < pre_lower:
                return (
                    GuardDecision(
                        accepted=False,
                        verdict=GuardVerdictCode.TORQUE_OUT_OF_SPEC,
                        timing_tag=seq_check.timing_tag,
                        detail=(
                            f"Pre-tightening torque {canonical.value_nm} N·m below "
                            f"pre-tightening lower bound {pre_lower} N·m for {draft.component}"
                        ),
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=(),
                    ),
                    canonical,
                )
            if canonical.value_nm > pre_upper:
                return (
                    GuardDecision(
                        accepted=False,
                        verdict=GuardVerdictCode.TORQUE_OUT_OF_SPEC,
                        timing_tag=seq_check.timing_tag,
                        detail=(
                            f"Pre-tightening torque {canonical.value_nm} N·m exceeds "
                            f"{pre_upper} N·m for {draft.component} (prior over-torque)"
                        ),
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=(),
                    ),
                    canonical,
                )
        elif phase is TorquePhase.UNKNOWN and legacy_ambiguous and spec.allow_legacy_phase_ambiguity:
            # Legacy card: an unlabelled reading below the final lower bound
            # may be a pre-tightening pass, so accept the in-band range but
            # still block anything above the final upper bound (over-torque).
            if canonical.value_nm > spec.max_nm:
                return (
                    GuardDecision(
                        accepted=False,
                        verdict=GuardVerdictCode.TORQUE_OUT_OF_SPEC,
                        timing_tag=seq_check.timing_tag,
                        detail=(
                            f"Component {draft.component} torque {canonical.value_nm} N·m "
                            f"exceeds final upper bound {spec.max_nm} N·m (prior over-torque)"
                        ),
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=(),
                    ),
                    canonical,
                )
        else:
            # FINAL phase, or ambiguous reading that cannot be reinterpreted as
            # pre-tightening: the full final band applies.
            if canonical.value_nm < spec.min_nm or canonical.value_nm > spec.max_nm:
                detail = (
                    f"Component {draft.component} torque {canonical.value_nm} N·m "
                    f"outside [{spec.min_nm}, {spec.max_nm}] N·m"
                )
                verdict = GuardVerdictCode.TORQUE_OUT_OF_SPEC
                if legacy_ambiguous and canonical.value_nm < spec.min_nm:
                    verdict = GuardVerdictCode.TORQUE_PHASE_AMBIGUOUS
                    detail = (
                        f"Legacy card reading {canonical.value_nm} N·m is below final lower bound "
                        f"{spec.min_nm} N·m and cannot be classified as pre- or final tightening"
                    )
                return (
                    GuardDecision(
                        accepted=False,
                        verdict=verdict,
                        timing_tag=seq_check.timing_tag,
                        detail=detail,
                        canonical_torque=canonical,
                        sequence_check=seq_check,
                        bilingual_numbers_checked=(),
                    ),
                    canonical,
                )

        if canonical.tolerance_pct > spec.max_tolerance_pct:
            return (
                GuardDecision(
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
                ),
                canonical,
            )

        requires_hold = spec.require_hold and phase is not TorquePhase.PRE
        if requires_hold and draft.highest_witness != WitnessLevel.HOLD:
            return (
                GuardDecision(
                    accepted=False,
                    verdict=GuardVerdictCode.MISSING_HOLD_WITNESS,
                    timing_tag=seq_check.timing_tag,
                    detail=f"Component {draft.component} requires witness=HOLD checkpoint",
                    canonical_torque=canonical,
                    sequence_check=seq_check,
                    bilingual_numbers_checked=(),
                ),
                canonical,
            )

        if phase is TorquePhase.UNKNOWN:
            # Legacy ambiguity: an in-band reading is treated as the final pass;
            # a below-band reading accepted above remains explicitly ambiguous.
            resolved_phase = (
                TorquePhase.FINAL.value
                if canonical.value_nm >= spec.min_nm
                else TorquePhase.UNKNOWN.value
            )
        else:
            resolved_phase = phase.value
        resolved = CanonicalTorque(
            raw_value=canonical.raw_value,
            raw_unit=canonical.raw_unit,
            value_nm=canonical.value_nm,
            tolerance_pct=canonical.tolerance_pct,
            seq_slot=canonical.seq_slot,
            phase=resolved_phase,
        )
        return None, resolved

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

        # Every component referenced by a card must have a spec entry in the
        # bound manual revision; otherwise none of the torque/间隙 rules below
        # can be applied and the step must not be signed.
        requires_component_lookup = (
            draft.step_kind == StepKind.TORQUE or bool(draft.torque_readings)
        )
        if requires_component_lookup and draft.component not in active_manual.torque_specs:
            return GuardDecision(
                accepted=False,
                verdict=GuardVerdictCode.UNKNOWN_COMPONENT,
                timing_tag=seq_check.timing_tag,
                detail=(
                    f"Component {draft.component!r} has no entry in manual "
                    f"{active_manual.manual_id} v{active_manual.version}"
                ),
                canonical_torque=None,
                sequence_check=seq_check,
                bilingual_numbers_checked=(),
            )

        # 间隙 (CLEARANCE) steps need a WITNESS/HOLD checkpoint before release.
        if draft.step_kind == StepKind.CLEARANCE and draft.highest_witness not in (
            WitnessLevel.WITNESS,
            WitnessLevel.HOLD,
        ):
            return GuardDecision(
                accepted=False,
                verdict=GuardVerdictCode.MISSING_CLEARANCE_WITNESS,
                timing_tag=seq_check.timing_tag,
                detail=(
                    f"CLEARANCE step {draft.step_code} requires witness=WITNESS or HOLD; "
                    f"got {draft.highest_witness.value}"
                ),
                canonical_torque=None,
                sequence_check=seq_check,
                bilingual_numbers_checked=(),
            )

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
                # A previous over-torque pass (or an illegal unit) in this
                # tightening sequence blocks sign-off even when the final
                # reading itself is within band.
                for idx, prior in enumerate(draft.torque_readings[:-1]):
                    try:
                        prior_nm = convert_torque_to_nm(
                            prior.raw_val,
                            prior.raw_unit,
                            prior.raw_tol,
                            prior.seq_slot,
                        ).value_nm
                    except KeyError as exc:
                        return GuardDecision(
                            accepted=False,
                            verdict=GuardVerdictCode.UNSUPPORTED_TORQUE_UNIT,
                            timing_tag=seq_check.timing_tag,
                            detail=f"Prior reading #{idx + 1}: {exc}",
                            canonical_torque=canonical,
                            sequence_check=seq_check,
                            bilingual_numbers_checked=(),
                        )
                    except ValueError as exc:
                        return GuardDecision(
                            accepted=False,
                            verdict=GuardVerdictCode.INVALID_TORQUE_VALUE,
                            timing_tag=seq_check.timing_tag,
                            detail=f"Prior reading #{idx + 1}: {exc}",
                            canonical_torque=canonical,
                            sequence_check=seq_check,
                            bilingual_numbers_checked=(),
                        )
                    if prior_nm > spec.max_nm:
                        return GuardDecision(
                            accepted=False,
                            verdict=GuardVerdictCode.TORQUE_OUT_OF_SPEC,
                            timing_tag=seq_check.timing_tag,
                            detail=(
                                f"Prior tightening pass #{idx + 1} of {draft.component} "
                                f"reached {prior_nm} N·m > {spec.max_nm} N·m (prior over-torque)"
                            ),
                            canonical_torque=canonical,
                            sequence_check=seq_check,
                            bilingual_numbers_checked=(),
                        )

                band_decision, canonical = self._evaluate_torque_band(
                    draft=draft,
                    primary=primary,
                    canonical=canonical,
                    spec=spec,
                    seq_check=seq_check,
                )
                if band_decision is not None:
                    return band_decision

            en_mentions = extract_bilingual_torque_mentions_nm(draft.en_text)
            zh_mentions = extract_bilingual_torque_mentions_nm(draft.zh_text)
            for label, val_nm in en_mentions + zh_mentions:
                checked_nums.append(f"{label}={val_nm}N·m")
                # A pre-tightening pass legitimately cites a lower force than a
                # final-tightening frame; only a final pass must match its text.
                if canonical.phase == TorquePhase.PRE.value:
                    continue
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
