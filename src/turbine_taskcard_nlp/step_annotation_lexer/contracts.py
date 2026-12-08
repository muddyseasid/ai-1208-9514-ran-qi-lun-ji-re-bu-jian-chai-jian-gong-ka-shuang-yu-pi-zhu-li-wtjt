"""Contracts for incremental bilingual step annotation lexical scanning."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from turbine_taskcard_nlp.bilingual_utf8_bridge.contracts import OffsetSpan


class TokenKind(str, Enum):
    STEP_HEADER = "STEP_HEADER"
    ATTR_PAIR = "ATTR_PAIR"
    LANG_EN = "LANG_EN"
    LANG_ZH = "LANG_ZH"
    TEXT_SPAN = "TEXT_SPAN"
    TORQUE_TAG = "TORQUE_TAG"
    CHECKPOINT_TAG = "CHECKPOINT_TAG"
    ENDSTEP = "ENDSTEP"
    LEX_ERROR = "LEX_ERROR"


class LexErrorReason(str, Enum):
    NESTING_OVERFLOW = "NESTING_OVERFLOW"
    UNCLOSED_QUOTE = "UNCLOSED_QUOTE"
    UNCLOSED_BRACKET = "UNCLOSED_BRACKET"
    UNCLOSED_ANGLE_BLOCK = "UNCLOSED_ANGLE_BLOCK"
    UNKNOWN_ANGLE_TAG = "UNKNOWN_ANGLE_TAG"
    MALFORMED_STEP_HEADER = "MALFORMED_STEP_HEADER"
    LINE_OVERFLOW = "LINE_OVERFLOW"


@dataclass(frozen=True)
class LexerConfig:
    max_line_chars: int = 4096
    max_nesting_depth: int = 4
    max_tag_chars: int = 1024

    def validate(self) -> None:
        if self.max_line_chars < 64:
            raise ValueError("max_line_chars must be >= 64")
        if self.max_nesting_depth < 1:
            raise ValueError("max_nesting_depth must be >= 1")
        if self.max_tag_chars < 32:
            raise ValueError("max_tag_chars must be >= 32")


@dataclass(frozen=True, slots=True)
class LexToken:
    kind: TokenKind
    lexeme: str
    span: OffsetSpan
    attrs: dict[str, str] = field(default_factory=dict)
    error_reason: LexErrorReason | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind.value,
            "lexeme": self.lexeme,
            "span": self.span.to_dict(),
        }
        if self.attrs:
            payload["attrs"] = dict(self.attrs)
        if self.error_reason is not None:
            payload["error_reason"] = self.error_reason.value
        return payload
