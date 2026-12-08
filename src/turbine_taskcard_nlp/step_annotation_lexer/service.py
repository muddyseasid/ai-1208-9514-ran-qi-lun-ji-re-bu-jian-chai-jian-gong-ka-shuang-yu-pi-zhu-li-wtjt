"""Character-by-character incremental lexer for bilingual turbine taskcard streams."""

from __future__ import annotations

from array import array
import re
from typing import Optional, Sequence

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import (
    DecodedCharUnit,
    IndexedDecodedRun,
    OffsetSpan,
)
from turbine_taskcard_nlp.step_annotation_lexer.contracts import (
    LexerConfig,
    LexErrorReason,
    LexToken,
    TokenKind,
)

_STEP_PREFIX_RE = re.compile(r"^\s*STEP\s+(\d{1,2})\.(\d{1,3})(?:\s+(.*))?$")
_ENDSTEP_RE = re.compile(r"^\s*ENDSTEP\s*$")


def _span_of(units: Sequence[DecodedCharUnit]) -> OffsetSpan:
    first = units[0]
    last = units[-1]
    return OffsetSpan(
        byte_start=first.byte_start,
        byte_end=last.byte_end,
        char_start=first.char_offset,
        char_end=last.char_offset + 1,
    )


def _unescape_text(raw: str) -> str:
    out: list[str] = []
    idx = 0
    length = len(raw)
    while idx < length:
        ch = raw[idx]
        if ch == "\\" and idx + 1 < length:
            nxt = raw[idx + 1]
            if nxt in ("\\", '"', "[", "]", "<", ">"):
                out.append(nxt)
                idx += 2
                continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _parse_kv_pairs(body: str) -> tuple[dict[str, str], Optional[LexErrorReason]]:
    attrs: dict[str, str] = {}
    idx = 0
    length = len(body)
    while idx < length:
        while idx < length and body[idx].isspace():
            idx += 1
        if idx >= length:
            break
        key_start = idx
        while idx < length and body[idx] not in ("=", " ", "\t"):
            idx += 1
        key = body[key_start:idx].strip()
        if idx >= length or body[idx] != "=":
            if key:
                attrs[key.upper()] = ""
            continue
        idx += 1  # consume '='
        if idx < length and body[idx] == '"':
            idx += 1
            val_chars: list[str] = []
            closed = False
            while idx < length:
                ch = body[idx]
                if ch == "\\" and idx + 1 < length:
                    val_chars.append(body[idx + 1])
                    idx += 2
                    continue
                if ch == '"':
                    idx += 1
                    closed = True
                    break
                val_chars.append(ch)
                idx += 1
            if not closed:
                return attrs, LexErrorReason.UNCLOSED_QUOTE
            attrs[key.upper()] = "".join(val_chars)
        else:
            val_start = idx
            while idx < length and not body[idx].isspace():
                idx += 1
            attrs[key.upper()] = _unescape_text(body[val_start:idx])
    return attrs, None


class StepAnnotationLexer:
    """Chunk-invariant character-level incremental lexer for bilingual taskcards."""

    def __init__(self, config: Optional[LexerConfig] = None) -> None:
        self._cfg = config or LexerConfig()
        self._cfg.validate()
        self._line_chars: list[str] = []
        self._line_bstarts = array("Q")
        self._line_bends = array("Q")
        self._line_char_start = 0
        self._pending_cr: Optional[tuple[int, int, int]] = None
        self._finished = False

    def reset(self) -> None:
        self._line_chars.clear()
        del self._line_bstarts[:]
        del self._line_bends[:]
        self._line_char_start = 0
        self._pending_cr = None
        self._finished = False

    def feed_units(self, units: Sequence[DecodedCharUnit]) -> list[LexToken]:
        if self._finished:
            raise RuntimeError("Cannot feed units into a finalized StepAnnotationLexer")
        if not units:
            return []
        run = IndexedDecodedRun(
            text="".join(u.char for u in units),
            byte_starts=array("Q", (u.byte_start for u in units)),
            byte_ends=array("Q", (u.byte_end for u in units)),
            char_start=units[0].char_offset,
            faults=(),
            legacy_notices=(),
            bom_stripped=False,
            total_bytes_consumed=units[-1].byte_end,
            total_chars_emitted=units[-1].char_offset + 1,
        )
        return self.feed_indexed_run(run)

    def feed_indexed_run(self, run: IndexedDecodedRun) -> list[LexToken]:
        if self._finished:
            raise RuntimeError("Cannot feed units into a finalized StepAnnotationLexer")
        text = run.text
        if not text:
            return []
        bstarts = run.byte_starts
        bends = run.byte_ends
        c_base = run.char_start
        tokens: list[LexToken] = []
        max_line = self._cfg.max_line_chars
        n = len(text)
        pos = 0

        while pos < n:
            if self._pending_cr is not None:
                cr_bs, cr_be, cr_co = self._pending_cr
                self._pending_cr = None
                if text[pos] == "\n":
                    pos += 1
                    self._flush_line(tokens)
                    continue
                if not self._line_chars:
                    self._line_char_start = cr_co
                self._line_chars.append("\r")
                self._line_bstarts.append(cr_bs)
                self._line_bends.append(cr_be)
                if len(self._line_bstarts) >= max_line:
                    self._emit_line_overflow(tokens)

            nl_pos = text.find("\n", pos)
            cr_pos = text.find("\r", pos)
            if nl_pos < 0 and cr_pos < 0:
                seg_end = n
                delim = ""
            elif cr_pos >= 0 and (nl_pos < 0 or cr_pos < nl_pos):
                seg_end = cr_pos
                delim = "\r"
            else:
                seg_end = nl_pos
                delim = "\n"

            if seg_end > pos:
                chunk_str = text[pos:seg_end]
                if not self._line_chars:
                    self._line_char_start = c_base + pos
                avail = max_line - len(self._line_bstarts)
                if len(chunk_str) < avail:
                    self._line_chars.append(chunk_str)
                    self._line_bstarts.extend(bstarts[pos:seg_end])
                    self._line_bends.extend(bends[pos:seg_end])
                    pos = seg_end
                else:
                    take = pos + avail
                    self._line_chars.append(text[pos:take])
                    self._line_bstarts.extend(bstarts[pos:take])
                    self._line_bends.extend(bends[pos:take])
                    self._emit_line_overflow(tokens)
                    pos = take
                    continue

            if delim == "\n":
                pos += 1
                self._flush_line(tokens)
            elif delim == "\r":
                self._pending_cr = (int(bstarts[pos]), int(bends[pos]), c_base + pos)
                pos += 1

        return tokens

    def _emit_line_overflow(self, out: list[LexToken]) -> None:
        raw_line = "".join(self._line_chars)
        span = OffsetSpan(
            byte_start=int(self._line_bstarts[0]),
            byte_end=int(self._line_bends[-1]),
            char_start=self._line_char_start,
            char_end=self._line_char_start + len(raw_line),
        )
        out.append(
            LexToken(
                kind=TokenKind.LEX_ERROR,
                lexeme=raw_line[:80],
                span=span,
                attrs={"detail": f"Line exceeded {self._cfg.max_line_chars} chars"},
                error_reason=LexErrorReason.LINE_OVERFLOW,
            )
        )
        self._line_chars.clear()
        del self._line_bstarts[:]
        del self._line_bends[:]

    def finish(self) -> list[LexToken]:
        tokens: list[LexToken] = []
        if self._pending_cr is not None:
            cr_bs, cr_be, cr_co = self._pending_cr
            self._pending_cr = None
            if not self._line_chars:
                self._line_char_start = cr_co
            self._line_chars.append("\r")
            self._line_bstarts.append(cr_bs)
            self._line_bends.append(cr_be)
        if self._line_bstarts:
            self._flush_line(tokens, at_eof=True)
        self._finished = True
        return tokens

    def _flush_line(self, out: list[LexToken], *, at_eof: bool = False) -> None:
        if not self._line_bstarts:
            return
        raw_line = "".join(self._line_chars)
        bstarts = self._line_bstarts
        bends = self._line_bends
        c0 = self._line_char_start
        self._lex_logical_line_fast(raw_line, bstarts, bends, c0, out, at_eof=at_eof)
        self._line_chars.clear()
        del self._line_bstarts[:]
        del self._line_bends[:]

    def _span_slice(self, bstarts: array, bends: array, c0: int, start: int, end: int) -> OffsetSpan:
        return OffsetSpan(
            byte_start=int(bstarts[start]),
            byte_end=int(bends[end - 1]),
            char_start=c0 + start,
            char_end=c0 + end,
        )

    def _lex_logical_line_fast(
        self,
        raw_line: str,
        bstarts: array,
        bends: array,
        c0: int,
        out: list[LexToken],
        *,
        at_eof: bool,
    ) -> None:
        if not raw_line.strip():
            return
        n = len(raw_line)
        if _ENDSTEP_RE.match(raw_line):
            out.append(
                LexToken(
                    kind=TokenKind.ENDSTEP,
                    lexeme="ENDSTEP",
                    span=self._span_slice(bstarts, bends, c0, 0, n),
                )
            )
            return

        stripped = raw_line.lstrip(" \t")
        lead_trim = n - len(stripped)
        if stripped.startswith("STEP ") or stripped == "STEP":
            self._lex_step_header_fast(raw_line, bstarts, bends, c0, lead_trim, out)
            return

        self._lex_body_fast(raw_line, bstarts, bends, c0, 0, n, out, at_eof=at_eof)

    def _lex_step_header_fast(
        self,
        raw_line: str,
        bstarts: array,
        bends: array,
        c0: int,
        offset: int,
        out: list[LexToken],
    ) -> None:
        text = raw_line[offset:]
        n = len(raw_line)
        match = _STEP_PREFIX_RE.match(text)
        if not match:
            out.append(
                LexToken(
                    kind=TokenKind.LEX_ERROR,
                    lexeme=text.strip(),
                    span=self._span_slice(bstarts, bends, c0, offset, n),
                    attrs={"detail": "Malformed STEP header; expected STEP MM.NN"},
                    error_reason=LexErrorReason.MALFORMED_STEP_HEADER,
                )
            )
            return

        major = int(match.group(1))
        minor = int(match.group(2))
        step_code = f"{major:02d}.{minor:02d}"
        head_end = offset + match.end(2)
        out.append(
            LexToken(
                kind=TokenKind.STEP_HEADER,
                lexeme=raw_line[offset:head_end],
                span=self._span_slice(bstarts, bends, c0, offset, head_end),
                attrs={"major": str(major), "minor": str(minor), "step_code": step_code},
            )
        )
        if head_end < n:
            self._lex_header_attrs_fast(raw_line, bstarts, bends, c0, head_end, n, out)

    def _lex_header_attrs_fast(
        self,
        raw_line: str,
        bstarts: array,
        bends: array,
        c0: int,
        idx: int,
        length: int,
        out: list[LexToken],
    ) -> None:
        while idx < length:
            while idx < length and raw_line[idx] in (" ", "\t"):
                idx += 1
            if idx >= length:
                break
            if raw_line[idx] != "[":
                self._lex_body_fast(raw_line, bstarts, bends, c0, idx, length, out, at_eof=False)
                return
            attr_start = idx
            depth = 1
            in_quote = False
            escaped = False
            idx += 1
            closed = False
            while idx < length:
                ch = raw_line[idx]
                if escaped:
                    escaped = False
                    idx += 1
                    continue
                if ch == "\\":
                    escaped = True
                    idx += 1
                    continue
                if ch == '"':
                    in_quote = not in_quote
                    idx += 1
                    continue
                if not in_quote:
                    if ch == "[":
                        depth += 1
                        if depth > self._cfg.max_nesting_depth:
                            out.append(
                                LexToken(
                                    kind=TokenKind.LEX_ERROR,
                                    lexeme=raw_line[attr_start : idx + 1],
                                    span=self._span_slice(bstarts, bends, c0, attr_start, idx + 1),
                                    attrs={"detail": f"Bracket depth {depth} > {self._cfg.max_nesting_depth}"},
                                    error_reason=LexErrorReason.NESTING_OVERFLOW,
                                )
                            )
                            return
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            closed = True
                            idx += 1
                            break
                idx += 1

            seg_text = raw_line[attr_start:idx]
            seg_span = self._span_slice(bstarts, bends, c0, attr_start, idx)
            if in_quote:
                out.append(
                    LexToken(
                        kind=TokenKind.LEX_ERROR,
                        lexeme=seg_text,
                        span=seg_span,
                        attrs={"detail": "Unclosed quoted attribute value"},
                        error_reason=LexErrorReason.UNCLOSED_QUOTE,
                    )
                )
                return
            if not closed:
                out.append(
                    LexToken(
                        kind=TokenKind.LEX_ERROR,
                        lexeme=seg_text,
                        span=seg_span,
                        attrs={"detail": "Unclosed attribute bracket"},
                        error_reason=LexErrorReason.UNCLOSED_BRACKET,
                    )
                )
                return

            inner = seg_text[1:-1].strip()
            if inner == "EN":
                out.append(LexToken(kind=TokenKind.LANG_EN, lexeme="[EN]", span=seg_span))
                if idx < length:
                    self._lex_body_fast(raw_line, bstarts, bends, c0, idx, length, out, at_eof=False)
                return
            if inner == "ZH":
                out.append(LexToken(kind=TokenKind.LANG_ZH, lexeme="[ZH]", span=seg_span))
                if idx < length:
                    self._lex_body_fast(raw_line, bstarts, bends, c0, idx, length, out, at_eof=False)
                return

            pairs, err = _parse_kv_pairs(inner)
            if err is not None:
                out.append(
                    LexToken(
                        kind=TokenKind.LEX_ERROR,
                        lexeme=seg_text,
                        span=seg_span,
                        attrs={"detail": f"Attribute syntax error: {err.value}"},
                        error_reason=err,
                    )
                )
                return
            for key, value in pairs.items():
                out.append(
                    LexToken(
                        kind=TokenKind.ATTR_PAIR,
                        lexeme=seg_text,
                        span=seg_span,
                        attrs={"key": key, "value": value},
                    )
                )

    def _lex_body_fast(
        self,
        raw_line: str,
        bstarts: array,
        bends: array,
        c0: int,
        idx: int,
        length: int,
        out: list[LexToken],
        *,
        at_eof: bool,
    ) -> None:
        text_start: Optional[int] = None
        escaped = False

        def flush_text(end_idx: int) -> None:
            nonlocal text_start
            if text_start is None or end_idx <= text_start:
                text_start = None
                return
            raw_txt = raw_line[text_start:end_idx]
            cleaned = _unescape_text(raw_txt).strip()
            if cleaned:
                out.append(
                    LexToken(
                        kind=TokenKind.TEXT_SPAN,
                        lexeme=cleaned,
                        span=self._span_slice(bstarts, bends, c0, text_start, end_idx),
                    )
                )
            text_start = None

        while idx < length:
            ch = raw_line[idx]
            if escaped:
                if text_start is None:
                    text_start = idx - 1
                escaped = False
                idx += 1
                continue
            if ch == "\\":
                if text_start is None:
                    text_start = idx
                escaped = True
                idx += 1
                continue

            if ch == "[":
                if raw_line.startswith("[EN]", idx):
                    flush_text(idx)
                    out.append(
                        LexToken(
                            kind=TokenKind.LANG_EN,
                            lexeme="[EN]",
                            span=self._span_slice(bstarts, bends, c0, idx, idx + 4),
                        )
                    )
                    idx += 4
                    continue
                if raw_line.startswith("[ZH]", idx):
                    flush_text(idx)
                    out.append(
                        LexToken(
                            kind=TokenKind.LANG_ZH,
                            lexeme="[ZH]",
                            span=self._span_slice(bstarts, bends, c0, idx, idx + 4),
                        )
                    )
                    idx += 4
                    continue
                probe = idx
                while probe < length and raw_line[probe] == "[":
                    probe += 1
                if probe - idx > self._cfg.max_nesting_depth:
                    flush_text(idx)
                    out.append(
                        LexToken(
                            kind=TokenKind.LEX_ERROR,
                            lexeme=raw_line[idx:probe],
                            span=self._span_slice(bstarts, bends, c0, idx, probe),
                            attrs={"detail": f"Nested bracket depth {probe - idx} > {self._cfg.max_nesting_depth}"},
                            error_reason=LexErrorReason.NESTING_OVERFLOW,
                        )
                    )
                    return

            if ch == "<" and idx + 1 < length and raw_line[idx + 1] == "<":
                flush_text(idx)
                tag_start = idx
                idx += 2
                depth = 1
                in_quote = False
                tag_escaped = False
                closed = False
                while idx < length:
                    cur = raw_line[idx]
                    if tag_escaped:
                        tag_escaped = False
                        idx += 1
                        continue
                    if cur == "\\":
                        tag_escaped = True
                        idx += 1
                        continue
                    if cur == '"':
                        in_quote = not in_quote
                        idx += 1
                        continue
                    if not in_quote:
                        if cur == "<" and idx + 1 < length and raw_line[idx + 1] == "<":
                            depth += 1
                            idx += 2
                            if depth > self._cfg.max_nesting_depth:
                                out.append(
                                    LexToken(
                                        kind=TokenKind.LEX_ERROR,
                                        lexeme=raw_line[tag_start:idx],
                                        span=self._span_slice(bstarts, bends, c0, tag_start, idx),
                                        attrs={"detail": f"Angle tag depth {depth} > {self._cfg.max_nesting_depth}"},
                                        error_reason=LexErrorReason.NESTING_OVERFLOW,
                                    )
                                )
                                return
                            continue
                        if cur == ">" and idx + 1 < length and raw_line[idx + 1] == ">":
                            depth -= 1
                            idx += 2
                            if depth == 0:
                                closed = True
                                break
                            continue
                    idx += 1

                seg_text = raw_line[tag_start:idx]
                seg_span = self._span_slice(bstarts, bends, c0, tag_start, idx)
                if in_quote:
                    out.append(
                        LexToken(
                            kind=TokenKind.LEX_ERROR,
                            lexeme=seg_text,
                            span=seg_span,
                            attrs={"detail": "Unclosed quote inside structured tag"},
                            error_reason=LexErrorReason.UNCLOSED_QUOTE,
                        )
                    )
                    return
                if not closed:
                    out.append(
                        LexToken(
                            kind=TokenKind.LEX_ERROR,
                            lexeme=seg_text,
                            span=seg_span,
                            attrs={"detail": "Unclosed <<...>> parameter block" + (" at EOF" if at_eof else "")},
                            error_reason=LexErrorReason.UNCLOSED_ANGLE_BLOCK,
                        )
                    )
                    return
                self._emit_angle_tag_span(seg_span, seg_text[2:-2].strip(), out)
                rem_idx = idx
                while rem_idx < length and raw_line[rem_idx] in (" ", "\t"):
                    rem_idx += 1
                if raw_line[rem_idx:].strip() == "ENDSTEP":
                    out.append(
                        LexToken(
                            kind=TokenKind.ENDSTEP,
                            lexeme="ENDSTEP",
                            span=self._span_slice(bstarts, bends, c0, rem_idx, length),
                        )
                    )
                    return
                continue

            if text_start is None:
                text_start = idx
            idx += 1

        flush_text(length)

    def _emit_angle_tag_span(
        self,
        span: OffsetSpan,
        inner: str,
        out: list[LexToken],
    ) -> None:
        parts = inner.split(None, 1)
        if not parts:
            out.append(
                LexToken(
                    kind=TokenKind.LEX_ERROR,
                    lexeme="<<>>",
                    span=span,
                    attrs={"detail": "Empty angle tag"},
                    error_reason=LexErrorReason.UNKNOWN_ANGLE_TAG,
                )
            )
            return
        tag_name = parts[0].upper()
        kv_str = parts[1] if len(parts) > 1 else ""
        attrs, err = _parse_kv_pairs(kv_str)
        if err is not None:
            out.append(
                LexToken(
                    kind=TokenKind.LEX_ERROR,
                    lexeme=f"<<{inner}>>",
                    span=span,
                    attrs={"detail": f"Malformed tag attributes: {err.value}"},
                    error_reason=err,
                )
            )
            return
        if tag_name == "TORQUE":
            out.append(LexToken(kind=TokenKind.TORQUE_TAG, lexeme=f"<<{inner}>>", span=span, attrs=attrs))
        elif tag_name == "CHECKPOINT":
            out.append(LexToken(kind=TokenKind.CHECKPOINT_TAG, lexeme=f"<<{inner}>>", span=span, attrs=attrs))
        else:
            out.append(
                LexToken(
                    kind=TokenKind.LEX_ERROR,
                    lexeme=f"<<{inner}>>",
                    span=span,
                    attrs={"detail": f"Unsupported angle tag {tag_name!r}"},
                    error_reason=LexErrorReason.UNKNOWN_ANGLE_TAG,
                )
            )
