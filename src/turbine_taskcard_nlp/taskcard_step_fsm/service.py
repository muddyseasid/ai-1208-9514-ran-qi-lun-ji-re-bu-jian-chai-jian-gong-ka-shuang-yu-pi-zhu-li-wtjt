"""Four-state sequential FSM (HEADER -> EN -> ZH -> CHECKPOINT) for taskcard streams."""

from __future__ import annotations

from typing import Optional, Sequence

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import OffsetSpan
from turbine_taskcard_nlp.step_annotation_lexer.contracts import LexToken, TokenKind
from turbine_taskcard_nlp.taskcard_step_fsm.contracts import (
    AnomalyCode,
    CheckpointTag,
    FsmAnomaly,
    FsmFeedResult,
    FsmState,
    SegmentReadyEvent,
    StepFrameDraft,
    StepKind,
    TorqueReadingRaw,
    WitnessLevel,
)


def _merge_spans(first: OffsetSpan, last: OffsetSpan) -> OffsetSpan:
    return OffsetSpan(
        byte_start=min(first.byte_start, last.byte_start),
        byte_end=max(first.byte_end, last.byte_end),
        char_start=min(first.char_start, last.char_start),
        char_end=max(first.char_end, last.char_end),
    )


def _parse_step_kind(raw: str) -> StepKind:
    cleaned = raw.strip().upper()
    for member in StepKind:
        if member.value == cleaned:
            return member
    return StepKind.NOTE


def _parse_witness(raw: str) -> WitnessLevel:
    cleaned = raw.strip().upper()
    for member in WitnessLevel:
        if member.value == cleaned:
            return member
    return WitnessLevel.INFO


class TaskcardStepFsm:
    """Enforces sequential STEP_HEADER -> EN_SOURCE -> ZH_ANNOTATION -> CHECKPOINT_VERIFY transitions."""

    def __init__(
        self,
        *,
        session_id: str,
        manual_version: int,
        max_frame_chars: int = 32768,
    ) -> None:
        self._session_id = session_id
        self._manual_version = manual_version
        self._max_frame_chars = max_frame_chars
        self._state = FsmState.IDLE
        self._step_code = ""
        self._step_major = 0
        self._step_minor = 0
        self._step_kind = StepKind.NOTE
        self._component = "GENERAL"
        self._attrs: dict[str, str] = {}
        self._en_parts: list[str] = []
        self._zh_parts: list[str] = []
        self._en_span: Optional[OffsetSpan] = None
        self._zh_span: Optional[OffsetSpan] = None
        self._torques: list[TorqueReadingRaw] = []
        self._checkpoints: list[CheckpointTag] = []
        self._frame_span: Optional[OffsetSpan] = None
        self._frame_chars = 0
        self._en_emitted = False
        self._zh_emitted = False

    @property
    def state(self) -> FsmState:
        return self._state

    @property
    def manual_version(self) -> int:
        return self._manual_version

    @property
    def has_partial_frame(self) -> bool:
        return self._state in (
            FsmState.STEP_HEADER,
            FsmState.EN_SOURCE,
            FsmState.ZH_ANNOTATION,
            FsmState.CHECKPOINT_VERIFY,
        )

    def bind_manual_version(self, manual_version: int) -> None:
        self._manual_version = manual_version

    def _clear_draft(self) -> None:
        self._step_code = ""
        self._step_major = 0
        self._step_minor = 0
        self._step_kind = StepKind.NOTE
        self._component = "GENERAL"
        self._attrs.clear()
        self._en_parts.clear()
        self._zh_parts.clear()
        self._en_span = None
        self._zh_span = None
        self._torques.clear()
        self._checkpoints.clear()
        self._frame_span = None
        self._frame_chars = 0
        self._en_emitted = False
        self._zh_emitted = False

    def reset_to_idle(self) -> None:
        self._clear_draft()
        self._state = FsmState.IDLE

    def discard_partial(self, detail: str) -> Optional[FsmAnomaly]:
        if not self.has_partial_frame:
            self._state = FsmState.IDLE
            return None
        span = self._frame_span or OffsetSpan(0, 0, 0, 0)
        excerpt = f"STEP {self._step_code} [{self._step_kind.value}]"
        anomaly = FsmAnomaly(
            code=AnomalyCode.FSM_STALE_DISCARDED,
            state=self._state,
            step_code=self._step_code,
            detail=detail,
            span=span,
            raw_excerpt=excerpt,
        )
        self.reset_to_idle()
        return anomaly

    def _begin_step(self, token: LexToken) -> None:
        self._clear_draft()
        self._step_major = int(token.attrs["major"])
        self._step_minor = int(token.attrs["minor"])
        self._step_code = token.attrs["step_code"]
        self._frame_span = token.span
        self._frame_chars = len(token.lexeme)
        self._state = FsmState.STEP_HEADER

    def _touch_span(self, span: OffsetSpan, chars: int) -> bool:
        self._frame_span = span if self._frame_span is None else _merge_spans(self._frame_span, span)
        self._frame_chars += chars
        return self._frame_chars <= self._max_frame_chars

    def _maybe_emit_note_segment(self, lang: str, segments: list[SegmentReadyEvent]) -> None:
        if self._step_kind != StepKind.NOTE:
            return
        if lang == "EN" and not self._en_emitted and self._en_parts and self._en_span is not None:
            self._en_emitted = True
            segments.append(
                SegmentReadyEvent(
                    session_id=self._session_id,
                    manual_version=self._manual_version,
                    step_code=self._step_code,
                    step_major=self._step_major,
                    step_minor=self._step_minor,
                    step_kind=self._step_kind,
                    component=self._component,
                    lang="EN",
                    text="\n".join(self._en_parts),
                    span=self._en_span,
                )
            )
        elif lang == "ZH" and not self._zh_emitted and self._zh_parts and self._zh_span is not None:
            self._zh_emitted = True
            segments.append(
                SegmentReadyEvent(
                    session_id=self._session_id,
                    manual_version=self._manual_version,
                    step_code=self._step_code,
                    step_major=self._step_major,
                    step_minor=self._step_minor,
                    step_kind=self._step_kind,
                    component=self._component,
                    lang="ZH",
                    text="\n".join(self._zh_parts),
                    span=self._zh_span,
                )
            )

    def _enter_desync(
        self,
        code: AnomalyCode,
        detail: str,
        token: LexToken,
        anomalies: list[FsmAnomaly],
    ) -> None:
        span = self._frame_span if self._frame_span is not None else token.span
        span = _merge_spans(span, token.span)
        anomalies.append(
            FsmAnomaly(
                code=code,
                state=self._state,
                step_code=self._step_code,
                detail=detail,
                span=span,
                raw_excerpt=token.lexeme[:160],
            )
        )
        self._clear_draft()
        self._state = FsmState.DESYNC

    def _build_draft(self) -> StepFrameDraft:
        en_text = "\n".join(self._en_parts).strip()
        zh_text = "\n".join(self._zh_parts).strip()
        idem_key = self._attrs.get("IDEM") or (
            f"{self._session_id}:v{self._manual_version}:{self._step_code}:{self._frame_span.byte_start if self._frame_span else 0}"
        )
        return StepFrameDraft(
            session_id=self._session_id,
            manual_version=self._manual_version,
            step_code=self._step_code,
            step_major=self._step_major,
            step_minor=self._step_minor,
            step_kind=self._step_kind,
            component=self._component,
            idempotency_key=idem_key,
            en_text=en_text,
            zh_text=zh_text,
            en_span=self._en_span,
            zh_span=self._zh_span,
            torque_readings=tuple(self._torques),
            checkpoints=tuple(self._checkpoints),
            frame_span=self._frame_span or OffsetSpan(0, 0, 0, 0),
            raw_char_count=self._frame_chars,
            attributes=dict(self._attrs),
        )

    def feed_tokens(self, tokens: Sequence[LexToken]) -> FsmFeedResult:
        segments: list[SegmentReadyEvent] = []
        drafts: list[StepFrameDraft] = []
        anomalies: list[FsmAnomaly] = []

        for token in tokens:
            self._handle_token(token, segments, drafts, anomalies)

        return FsmFeedResult(
            segments=tuple(segments),
            drafts=tuple(drafts),
            anomalies=tuple(anomalies),
            current_state=self._state,
        )

    def _handle_token(
        self,
        token: LexToken,
        segments: list[SegmentReadyEvent],
        drafts: list[StepFrameDraft],
        anomalies: list[FsmAnomaly],
    ) -> None:
        if token.kind == TokenKind.LEX_ERROR:
            reason = token.error_reason.value if token.error_reason else "LEX_ERROR"
            detail = token.attrs.get("detail", reason)
            self._enter_desync(AnomalyCode.FSM_LEX_ERROR, f"{reason}: {detail}", token, anomalies)
            return

        # A new STEP_HEADER always resynchronizes from DESYNC or flags an unclosed prior step.
        if token.kind == TokenKind.STEP_HEADER:
            if self.has_partial_frame:
                anomalies.append(
                    FsmAnomaly(
                        code=AnomalyCode.FSM_ILLEGAL_TRANSITION,
                        state=self._state,
                        step_code=self._step_code,
                        detail=f"Unclosed step {self._step_code} interrupted by STEP {token.attrs['step_code']}",
                        span=self._frame_span or token.span,
                        raw_excerpt=token.lexeme,
                    )
                )
            self._begin_step(token)
            return

        if self._state == FsmState.DESYNC:
            return

        if self._state == FsmState.IDLE:
            self._enter_desync(
                AnomalyCode.FSM_ILLEGAL_TRANSITION,
                f"Unexpected {token.kind.value} before STEP header",
                token,
                anomalies,
            )
            return

        if not self._touch_span(token.span, len(token.lexeme)):
            self._enter_desync(
                AnomalyCode.FSM_FRAME_OVERFLOW,
                f"Step {self._step_code} exceeded max_frame_chars={self._max_frame_chars}",
                token,
                anomalies,
            )
            return

        if self._state == FsmState.STEP_HEADER:
            if token.kind == TokenKind.ATTR_PAIR:
                key = token.attrs["key"].upper()
                val = token.attrs["value"]
                self._attrs[key] = val
                if key == "KIND":
                    self._step_kind = _parse_step_kind(val)
                elif key == "COMP":
                    self._component = val.strip().upper() or "GENERAL"
                return
            if token.kind == TokenKind.LANG_EN:
                self._state = FsmState.EN_SOURCE
                return
            self._enter_desync(
                AnomalyCode.FSM_ILLEGAL_TRANSITION,
                f"Expected [EN] after STEP {self._step_code} header, got {token.kind.value}",
                token,
                anomalies,
            )
            return

        if self._state == FsmState.EN_SOURCE:
            if token.kind == TokenKind.TEXT_SPAN:
                self._en_parts.append(token.lexeme)
                self._en_span = (
                    token.span if self._en_span is None else _merge_spans(self._en_span, token.span)
                )
                return
            if token.kind == TokenKind.LANG_ZH:
                self._maybe_emit_note_segment("EN", segments)
                self._state = FsmState.ZH_ANNOTATION
                return
            if token.kind == TokenKind.LANG_EN:
                self._enter_desync(
                    AnomalyCode.FSM_DUPLICATE_SECTION,
                    f"Duplicate [EN] marker in step {self._step_code}",
                    token,
                    anomalies,
                )
                return
            self._enter_desync(
                AnomalyCode.FSM_MISSING_BILINGUAL,
                f"Step {self._step_code} left [EN] without [ZH] via {token.kind.value}",
                token,
                anomalies,
            )
            return

        if self._state == FsmState.ZH_ANNOTATION:
            if token.kind == TokenKind.TEXT_SPAN:
                self._zh_parts.append(token.lexeme)
                self._zh_span = (
                    token.span if self._zh_span is None else _merge_spans(self._zh_span, token.span)
                )
                return
            if token.kind in (TokenKind.TORQUE_TAG, TokenKind.CHECKPOINT_TAG):
                self._maybe_emit_note_segment("ZH", segments)
                self._state = FsmState.CHECKPOINT_VERIFY
                self._record_structured_tag(token)
                return
            if token.kind == TokenKind.ENDSTEP:
                if self._step_kind == StepKind.TORQUE:
                    self._enter_desync(
                        AnomalyCode.FSM_ILLEGAL_TRANSITION,
                        f"TORQUE step {self._step_code} closed without <<TORQUE>> block",
                        token,
                        anomalies,
                    )
                    return
                self._maybe_emit_note_segment("ZH", segments)
                drafts.append(self._build_draft())
                self.reset_to_idle()
                return
            code = (
                AnomalyCode.FSM_DUPLICATE_SECTION
                if token.kind in (TokenKind.LANG_EN, TokenKind.LANG_ZH)
                else AnomalyCode.FSM_ILLEGAL_TRANSITION
            )
            self._enter_desync(
                code,
                f"Illegal {token.kind.value} inside [ZH] of step {self._step_code}",
                token,
                anomalies,
            )
            return

        if self._state == FsmState.CHECKPOINT_VERIFY:
            if token.kind in (TokenKind.TORQUE_TAG, TokenKind.CHECKPOINT_TAG):
                self._record_structured_tag(token)
                return
            if token.kind == TokenKind.ENDSTEP:
                drafts.append(self._build_draft())
                self.reset_to_idle()
                return
            self._enter_desync(
                AnomalyCode.FSM_ILLEGAL_TRANSITION,
                f"Expected <<TORQUE>>/<<CHECKPOINT>>/ENDSTEP in step {self._step_code}, got {token.kind.value}",
                token,
                anomalies,
            )

    def _record_structured_tag(self, token: LexToken) -> None:
        if token.kind == TokenKind.TORQUE_TAG:
            self._torques.append(
                TorqueReadingRaw(
                    raw_val=token.attrs.get("VAL", ""),
                    raw_unit=token.attrs.get("UNIT", ""),
                    raw_tol=token.attrs.get("TOL", ""),
                    seq_slot=token.attrs.get("SEQ", ""),
                    span=token.span,
                    raw_phase=token.attrs.get("PHASE", "") or self._attrs.get("PHASE", ""),
                )
            )
        elif token.kind == TokenKind.CHECKPOINT_TAG:
            self._checkpoints.append(
                CheckpointTag(
                    code=token.attrs.get("CODE", "UNSPECIFIED"),
                    witness=_parse_witness(token.attrs.get("WITNESS", "INFO")),
                    span=token.span,
                )
            )

    def finish(self) -> FsmFeedResult:
        anomalies: list[FsmAnomaly] = []
        if self.has_partial_frame:
            anomalies.append(
                FsmAnomaly(
                    code=AnomalyCode.FSM_TRUNCATED_EOF,
                    state=self._state,
                    step_code=self._step_code,
                    detail=f"Stream reached EOF while step {self._step_code} was in state {self._state.value}",
                    span=self._frame_span or OffsetSpan(0, 0, 0, 0),
                    raw_excerpt=f"STEP {self._step_code} (incomplete at {self._state.value})",
                )
            )
        self.reset_to_idle()
        return FsmFeedResult(
            segments=(),
            drafts=(),
            anomalies=tuple(anomalies),
            current_state=self._state,
        )
