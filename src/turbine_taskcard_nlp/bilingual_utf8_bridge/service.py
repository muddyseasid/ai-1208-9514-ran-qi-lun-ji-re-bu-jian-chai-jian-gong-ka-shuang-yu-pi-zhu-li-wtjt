"""Byte-level incremental bilingual UTF-8 bridge with BOM handling and offset mapping."""

from __future__ import annotations

from array import array
import unicodedata
from typing import Optional

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import (
    DecodedCharUnit,
    DecodedSlice,
    DecodeFaultReason,
    IndexedDecodedRun,
    LegacyDecodeNotice,
    Utf8DecodeFault,
)

UTF8_BOM = b"\xef\xbb\xbf"
REPLACEMENT_CHAR = "\ufffd"


def _is_extending_mark(ch: str) -> bool:
    code = ord(ch)
    if code < 0x80:
        return False
    if unicodedata.combining(ch) > 0:
        return True
    if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:
        return True
    return code == 0x200D


class BilingualUtf8Bridge:
    """Chunk-invariant byte-by-byte UTF-8 decoder with BOM strip and optional GB18030 fallback."""

    def __init__(self, *, allow_gb18030_fallback: bool = False) -> None:
        self._allow_gb18030 = allow_gb18030_fallback
        self._at_stream_start = True
        self._bom_pending = bytearray()
        self._bom_stripped = False
        self._pending = bytearray()
        self._expected_len = 0
        self._seq_start_byte = 0
        self._legacy_run = bytearray()
        self._legacy_run_start = 0
        self._max_legacy_run = 256
        self._byte_cursor = 0
        self._char_cursor = 0
        self._grapheme_index = -1
        self._prev_was_zwj = False
        self._finished = False

    @property
    def bom_stripped(self) -> bool:
        return self._bom_stripped

    @property
    def byte_cursor(self) -> int:
        return self._byte_cursor

    @property
    def char_cursor(self) -> int:
        return self._char_cursor

    def reset(self) -> None:
        self._at_stream_start = True
        self._bom_pending.clear()
        self._bom_stripped = False
        self._pending.clear()
        self._expected_len = 0
        self._seq_start_byte = 0
        self._legacy_run.clear()
        self._legacy_run_start = 0
        self._byte_cursor = 0
        self._char_cursor = 0
        self._grapheme_index = -1
        self._prev_was_zwj = False
        self._finished = False

    def _emit_char(
        self,
        ch: str,
        byte_start: int,
        byte_end: int,
        units: list[DecodedCharUnit],
        *,
        from_legacy: bool = False,
    ) -> None:
        extending = _is_extending_mark(ch) or self._prev_was_zwj
        if self._grapheme_index < 0 or not extending:
            self._grapheme_index += 1
        unit = DecodedCharUnit(
            char=ch,
            byte_start=byte_start,
            byte_end=byte_end,
            char_offset=self._char_cursor,
            grapheme_index=self._grapheme_index,
            from_legacy=from_legacy,
        )
        units.append(unit)
        self._char_cursor += 1
        self._prev_was_zwj = ord(ch) == 0x200D

    def _emit_fault(
        self,
        raw: bytes,
        byte_start: int,
        reason: DecodeFaultReason,
        detail: str,
        units: list[DecodedCharUnit],
        faults: list[Utf8DecodeFault],
    ) -> None:
        byte_end = byte_start + len(raw)
        faults.append(
            Utf8DecodeFault(
                byte_start=byte_start,
                byte_end=byte_end,
                raw_hex=raw.hex(),
                reason=reason,
                detail=detail,
            )
        )
        self._emit_char(REPLACEMENT_CHAR, byte_start, byte_end, units, from_legacy=False)

    def _try_gb18030_pair(
        self,
        b0: int,
        b1: int,
        byte_start: int,
        units: list[DecodedCharUnit],
        notices: list[LegacyDecodeNotice],
    ) -> bool:
        if not self._allow_gb18030:
            return False
        if not (0x81 <= b0 <= 0xFE and 0x40 <= b1 <= 0xFE and b1 != 0x7F):
            return False
        raw = bytes((b0, b1))
        try:
            decoded = raw.decode("gb18030", errors="strict")
        except UnicodeDecodeError:
            return False
        if len(decoded) != 1:
            return False
        notices.append(
            LegacyDecodeNotice(
                encoding="gb18030",
                byte_start=byte_start,
                byte_end=byte_start + 2,
                decoded_char=decoded,
                raw_hex=raw.hex(),
            )
        )
        self._emit_char(decoded, byte_start, byte_start + 2, units, from_legacy=True)
        return True

    def _validate_second_byte(self, b0: int, b1: int) -> Optional[DecodeFaultReason]:
        if b0 == 0xE0 and b1 < 0xA0:
            return DecodeFaultReason.OVERLONG_ENCODING
        if b0 == 0xED and b1 >= 0xA0:
            return DecodeFaultReason.SURROGATE_CODEPOINT
        if b0 == 0xF0 and b1 < 0x90:
            return DecodeFaultReason.OVERLONG_ENCODING
        if b0 == 0xF4 and b1 >= 0x90:
            return DecodeFaultReason.OUT_OF_UNICODE_RANGE
        if not (0x80 <= b1 <= 0xBF):
            return DecodeFaultReason.INVALID_CONTINUATION
        return None

    def _flush_legacy_run(
        self,
        units: list[DecodedCharUnit],
        faults: list[Utf8DecodeFault],
        notices: list[LegacyDecodeNotice],
    ) -> None:
        if not self._legacy_run:
            return
        raw = bytes(self._legacy_run)
        run_start = self._legacy_run_start
        self._legacy_run.clear()

        # Prefer strict UTF-8 when the entire contiguous non-ASCII run is valid UTF-8.
        try:
            decoded_utf8 = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            decoded_utf8 = None

        if decoded_utf8 is not None:
            cursor = run_start
            for ch in decoded_utf8:
                blen = len(ch.encode("utf-8"))
                self._emit_char(ch, cursor, cursor + blen, units, from_legacy=False)
                cursor += blen
            self._byte_cursor = cursor
            return

        # Otherwise decode deterministically as GB18030 pairs, recovering invalid bytes cleanly.
        idx = 0
        length = len(raw)
        while idx < length:
            b0 = raw[idx]
            abs_pos = run_start + idx
            if idx + 1 < length and self._try_gb18030_pair(
                b0, raw[idx + 1], abs_pos, units, notices
            ):
                idx += 2
                continue
            self._emit_fault(
                bytes((b0,)),
                abs_pos,
                DecodeFaultReason.LEGACY_FALLBACK_FAILED,
                f"Byte 0x{b0:02x} at {abs_pos} invalid in both UTF-8 and GB18030",
                units,
                faults,
            )
            idx += 1
        self._byte_cursor = run_start + length

    def _consume_byte(
        self,
        byte_val: int,
        units: list[DecodedCharUnit],
        faults: list[Utf8DecodeFault],
        notices: list[LegacyDecodeNotice],
    ) -> None:
        if self._allow_gb18030:
            if byte_val >= 0x80:
                if not self._legacy_run:
                    self._legacy_run_start = self._byte_cursor
                self._legacy_run.append(byte_val)
                if len(self._legacy_run) >= self._max_legacy_run:
                    self._flush_legacy_run(units, faults, notices)
                return
            if self._legacy_run:
                self._flush_legacy_run(units, faults, notices)
            start = self._byte_cursor
            self._byte_cursor += 1
            self._emit_char(chr(byte_val), start, start + 1, units, from_legacy=False)
            return

        if self._expected_len > 0:
            idx = len(self._pending)
            reason: Optional[DecodeFaultReason] = None
            if idx == 1:
                reason = self._validate_second_byte(self._pending[0], byte_val)
            elif not (0x80 <= byte_val <= 0xBF):
                reason = DecodeFaultReason.INVALID_CONTINUATION

            if reason is None:
                self._pending.append(byte_val)
                if len(self._pending) == self._expected_len:
                    raw = bytes(self._pending)
                    ch = raw.decode("utf-8", errors="strict")
                    start = self._seq_start_byte
                    end = start + len(raw)
                    self._pending.clear()
                    self._expected_len = 0
                    self._byte_cursor = end
                    self._emit_char(ch, start, end, units, from_legacy=False)
                return

            pending_bytes = bytes(self._pending)
            start = self._seq_start_byte
            self._pending.clear()
            self._expected_len = 0
            self._emit_fault(
                pending_bytes,
                start,
                reason,
                f"Malformed UTF-8 sequence {pending_bytes.hex()} before 0x{byte_val:02x}",
                units,
                faults,
            )
            self._byte_cursor = start + len(pending_bytes)
            self._consume_byte(byte_val, units, faults, notices)
            return

        # Starting a new sequence.
        if byte_val < 0x80:
            start = self._byte_cursor
            self._byte_cursor += 1
            self._emit_char(chr(byte_val), start, start + 1, units, from_legacy=False)
            return

        if 0xC2 <= byte_val <= 0xDF:
            self._seq_start_byte = self._byte_cursor
            self._pending.append(byte_val)
            self._expected_len = 2
            return
        if 0xE0 <= byte_val <= 0xEF:
            self._seq_start_byte = self._byte_cursor
            self._pending.append(byte_val)
            self._expected_len = 3
            return
        if 0xF0 <= byte_val <= 0xF4:
            self._seq_start_byte = self._byte_cursor
            self._pending.append(byte_val)
            self._expected_len = 4
            return

        start = self._byte_cursor
        self._byte_cursor += 1
        if byte_val in (0xC0, 0xC1):
            reason = DecodeFaultReason.OVERLONG_ENCODING
        elif byte_val >= 0xF5:
            reason = DecodeFaultReason.OUT_OF_UNICODE_RANGE
        else:
            reason = DecodeFaultReason.INVALID_LEAD_BYTE
        self._emit_fault(
            bytes((byte_val,)),
            start,
            reason,
            f"Unexpected UTF-8 lead byte 0x{byte_val:02x} at byte {start}",
            units,
            faults,
        )

    def feed(self, chunk: bytes) -> DecodedSlice:
        if self._finished:
            raise RuntimeError("Cannot feed bytes into a finalized BilingualUtf8Bridge")
        units: list[DecodedCharUnit] = []
        faults: list[Utf8DecodeFault] = []
        notices: list[LegacyDecodeNotice] = []
        bom_stripped_now = False
        unit_cls = DecodedCharUnit
        append_unit = units.append
        allow_gb = self._allow_gb18030

        for byte_val in chunk:
            if not self._at_stream_start and not allow_gb and self._expected_len == 0 and byte_val < 0x80:
                start = self._byte_cursor
                self._byte_cursor = start + 1
                if self._grapheme_index < 0 or not self._prev_was_zwj:
                    self._grapheme_index += 1
                append_unit(
                    unit_cls(
                        chr(byte_val),
                        start,
                        start + 1,
                        self._char_cursor,
                        self._grapheme_index,
                        False,
                    )
                )
                self._char_cursor += 1
                self._prev_was_zwj = False
                continue

            if self._at_stream_start:
                expected_bom_byte = UTF8_BOM[len(self._bom_pending)]
                if byte_val == expected_bom_byte:
                    self._bom_pending.append(byte_val)
                    if len(self._bom_pending) == len(UTF8_BOM):
                        self._at_stream_start = False
                        self._bom_pending.clear()
                        self._bom_stripped = True
                        bom_stripped_now = True
                        self._byte_cursor += len(UTF8_BOM)
                    continue
                self._at_stream_start = False
                replay = bytes(self._bom_pending)
                self._bom_pending.clear()
                for rb in replay:
                    self._consume_byte(rb, units, faults, notices)
            self._consume_byte(byte_val, units, faults, notices)

        return DecodedSlice(
            units=tuple(units),
            faults=tuple(faults),
            legacy_notices=tuple(notices),
            bom_stripped=bom_stripped_now,
            total_bytes_consumed=self._byte_cursor,
            total_chars_emitted=self._char_cursor,
        )

    def feed_indexed(self, chunk: bytes) -> IndexedDecodedRun:
        if self._finished:
            raise RuntimeError("Cannot feed bytes into a finalized BilingualUtf8Bridge")
        if (
            chunk
            and not self._at_stream_start
            and not self._allow_gb18030
            and self._expected_len == 0
            and chunk.isascii()
        ):
            n = len(chunk)
            b_start = self._byte_cursor
            c_start = self._char_cursor
            self._byte_cursor = b_start + n
            self._char_cursor = c_start + n
            if self._grapheme_index < 0:
                self._grapheme_index = n - 1
            elif self._prev_was_zwj:
                self._grapheme_index += n - 1
            else:
                self._grapheme_index += n
            self._prev_was_zwj = False
            b_starts = array("Q", range(b_start, b_start + n))
            b_ends = array("Q", range(b_start + 1, b_start + n + 1))
            return IndexedDecodedRun(
                text=chunk.decode("ascii"),
                byte_starts=b_starts,
                byte_ends=b_ends,
                char_start=c_start,
                faults=(),
                legacy_notices=(),
                bom_stripped=False,
                total_bytes_consumed=self._byte_cursor,
                total_chars_emitted=self._char_cursor,
            )
        c_start = self._char_cursor
        dec = self.feed(chunk)
        return IndexedDecodedRun(
            text=dec.text,
            byte_starts=array("Q", (u.byte_start for u in dec.units)),
            byte_ends=array("Q", (u.byte_end for u in dec.units)),
            char_start=c_start,
            faults=dec.faults,
            legacy_notices=dec.legacy_notices,
            bom_stripped=dec.bom_stripped,
            total_bytes_consumed=dec.total_bytes_consumed,
            total_chars_emitted=dec.total_chars_emitted,
        )

    def flush_indexed(self) -> IndexedDecodedRun:
        c_start = self._char_cursor
        dec = self.flush()
        return IndexedDecodedRun(
            text=dec.text,
            byte_starts=array("Q", (u.byte_start for u in dec.units)),
            byte_ends=array("Q", (u.byte_end for u in dec.units)),
            char_start=c_start,
            faults=dec.faults,
            legacy_notices=dec.legacy_notices,
            bom_stripped=False,
            total_bytes_consumed=dec.total_bytes_consumed,
            total_chars_emitted=dec.total_chars_emitted,
        )

    def flush(self) -> DecodedSlice:
        units: list[DecodedCharUnit] = []
        faults: list[Utf8DecodeFault] = []
        notices: list[LegacyDecodeNotice] = []

        if self._at_stream_start and self._bom_pending:
            self._at_stream_start = False
            replay = bytes(self._bom_pending)
            self._bom_pending.clear()
            for rb in replay:
                self._consume_byte(rb, units, faults, notices)
        else:
            self._at_stream_start = False

        if self._legacy_run:
            self._flush_legacy_run(units, faults, notices)

        if self._pending:
            raw = bytes(self._pending)
            start = self._seq_start_byte
            self._pending.clear()
            self._expected_len = 0
            self._emit_fault(
                raw,
                start,
                DecodeFaultReason.TRUNCATED_AT_EOF,
                f"Truncated UTF-8 sequence {raw.hex()} at EOF",
                units,
                faults,
            )
            self._byte_cursor = start + len(raw)

        self._finished = True
        return DecodedSlice(
            units=tuple(units),
            faults=tuple(faults),
            legacy_notices=tuple(notices),
            bom_stripped=False,
            total_bytes_consumed=self._byte_cursor,
            total_chars_emitted=self._char_cursor,
        )
