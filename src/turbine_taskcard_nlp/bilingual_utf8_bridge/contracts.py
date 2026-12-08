"""Contracts for incremental bilingual UTF-8 boundary decoding and offset alignment."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class DecodeFaultReason(str, Enum):
    INVALID_LEAD_BYTE = "INVALID_LEAD_BYTE"
    INVALID_CONTINUATION = "INVALID_CONTINUATION"
    OVERLONG_ENCODING = "OVERLONG_ENCODING"
    SURROGATE_CODEPOINT = "SURROGATE_CODEPOINT"
    OUT_OF_UNICODE_RANGE = "OUT_OF_UNICODE_RANGE"
    TRUNCATED_AT_EOF = "TRUNCATED_AT_EOF"
    LEGACY_FALLBACK_FAILED = "LEGACY_FALLBACK_FAILED"


@dataclass(frozen=True, slots=True)
class OffsetSpan:
    byte_start: int
    byte_end: int
    char_start: int
    char_end: int

    def to_dict(self) -> dict[str, int]:
        return {
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }


@dataclass(frozen=True, slots=True)
class DecodedCharUnit:
    char: str
    byte_start: int
    byte_end: int
    char_offset: int
    grapheme_index: int
    from_legacy: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "char": self.char,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_offset": self.char_offset,
            "grapheme_index": self.grapheme_index,
            "from_legacy": self.from_legacy,
        }


@dataclass(frozen=True)
class Utf8DecodeFault:
    byte_start: int
    byte_end: int
    raw_hex: str
    reason: DecodeFaultReason
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "raw_hex": self.raw_hex,
            "reason": self.reason.value,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class LegacyDecodeNotice:
    encoding: str
    byte_start: int
    byte_end: int
    decoded_char: str
    raw_hex: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "encoding": self.encoding,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "decoded_char": self.decoded_char,
            "raw_hex": self.raw_hex,
        }


@dataclass(frozen=True, slots=True)
class IndexedDecodedRun:
    text: str
    byte_starts: tuple[int, ...] | Any
    byte_ends: tuple[int, ...] | Any
    char_start: int
    faults: tuple[Utf8DecodeFault, ...]
    legacy_notices: tuple[LegacyDecodeNotice, ...]
    bom_stripped: bool
    total_bytes_consumed: int
    total_chars_emitted: int


@dataclass(frozen=True)
class DecodedSlice:
    units: tuple[DecodedCharUnit, ...]
    faults: tuple[Utf8DecodeFault, ...]
    legacy_notices: tuple[LegacyDecodeNotice, ...]
    bom_stripped: bool
    total_bytes_consumed: int
    total_chars_emitted: int

    @property
    def text(self) -> str:
        return "".join(u.char for u in self.units)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "unit_count": len(self.units),
            "faults": [f.to_dict() for f in self.faults],
            "legacy_notices": [n.to_dict() for n in self.legacy_notices],
            "bom_stripped": self.bom_stripped,
            "total_bytes_consumed": self.total_bytes_consumed,
            "total_chars_emitted": self.total_chars_emitted,
        }
