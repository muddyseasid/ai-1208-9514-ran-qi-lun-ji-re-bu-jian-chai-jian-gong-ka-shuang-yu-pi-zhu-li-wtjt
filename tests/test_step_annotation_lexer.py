"""Unit tests for incremental character-level step annotation lexer."""

from __future__ import annotations

import unittest

from turbine_taskcard_nlp.bilingual_utf8_bridge import BilingualUtf8Bridge
from turbine_taskcard_nlp.step_annotation_lexer import (
    LexErrorReason,
    LexerConfig,
    StepAnnotationLexer,
    TokenKind,
)


def _lex_with_chunk_size(text: str, chunk_size: int, *, config: LexerConfig | None = None):
    raw = text.encode("utf-8")
    bridge = BilingualUtf8Bridge()
    lexer = StepAnnotationLexer(config=config)
    tokens = []
    for pos in range(0, len(raw), chunk_size):
        dec = bridge.feed(raw[pos : pos + chunk_size])
        tokens.extend(lexer.feed_units(dec.units))
    tail = bridge.flush()
    tokens.extend(lexer.feed_units(tail.units))
    tokens.extend(lexer.finish())
    return tokens


class TestStepAnnotationLexer(unittest.TestCase):
    def test_full_step_tokenization_chunk_invariant(self) -> None:
        doc = (
            'STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [SPEC="M36 \\"hot\\" bolt"]\r\n'
            "[EN] Tighten nut to 1,420.5 N·m (see \\[Fig 2\\]).\r\n"
            "[ZH] 按顺序拧紧螺母至 1,420.5 N·m。\r\n"
            "<<TORQUE val=1,420.5 unit=N·m tol=3.5% seq=2/12>>\r\n"
            "<<CHECKPOINT code=TRQ-02 witness=HOLD>>\r\n"
            "ENDSTEP\r\n"
        )
        t_whole = _lex_with_chunk_size(doc, len(doc.encode("utf-8")))
        t_byte = _lex_with_chunk_size(doc, 1)
        t_three = _lex_with_chunk_size(doc, 3)

        self.assertEqual(t_whole, t_byte)
        self.assertEqual(t_whole, t_three)
        kinds = [t.kind for t in t_byte]
        self.assertEqual(
            kinds,
            [
                TokenKind.STEP_HEADER,
                TokenKind.ATTR_PAIR,
                TokenKind.ATTR_PAIR,
                TokenKind.ATTR_PAIR,
                TokenKind.LANG_EN,
                TokenKind.TEXT_SPAN,
                TokenKind.LANG_ZH,
                TokenKind.TEXT_SPAN,
                TokenKind.TORQUE_TAG,
                TokenKind.CHECKPOINT_TAG,
                TokenKind.ENDSTEP,
            ],
        )
        spec_attr = t_byte[3]
        self.assertEqual(spec_attr.attrs["KEY" if "KEY" in spec_attr.attrs else "key"], "SPEC")
        self.assertEqual(spec_attr.attrs["value"], 'M36 "hot" bolt')
        self.assertIn("[Fig 2]", t_byte[5].lexeme)

    def test_escaped_tags_in_bilingual_text_do_not_trigger_directives(self) -> None:
        doc = (
            "STEP 01.01 [KIND=NOTE]\n"
            "[EN] Verify literal \\[ZH\\] and \\<\\<TORQUE\\>\\> text safely.\n"
            "[ZH] 确认原文转义标记不会误触发标签。\n"
            "ENDSTEP\n"
        )
        tokens = _lex_with_chunk_size(doc, 1)
        kinds = [t.kind for t in tokens]
        self.assertEqual(
            kinds,
            [
                TokenKind.STEP_HEADER,
                TokenKind.ATTR_PAIR,
                TokenKind.LANG_EN,
                TokenKind.TEXT_SPAN,
                TokenKind.LANG_ZH,
                TokenKind.TEXT_SPAN,
                TokenKind.ENDSTEP,
            ],
        )
        self.assertIn("[ZH]", tokens[3].lexeme)
        self.assertIn("<<TORQUE>>", tokens[3].lexeme)

    def test_nesting_overflow_and_unclosed_angle_tag(self) -> None:
        doc = (
            "STEP 01.01 [[[[[TOO_DEEP]]]]]\n"
            "<<TORQUE val=1400 unit=N·m tol=3.0%\n"
            "STEP 01.02 [KIND=NOTE]\n"
            "ENDSTEP\n"
        )
        tokens = _lex_with_chunk_size(doc, 1, config=LexerConfig(max_nesting_depth=4))
        errors = [t for t in tokens if t.kind == TokenKind.LEX_ERROR]
        reasons = [e.error_reason for e in errors]
        self.assertIn(LexErrorReason.NESTING_OVERFLOW, reasons)
        self.assertIn(LexErrorReason.UNCLOSED_ANGLE_BLOCK, reasons)
        # Lexer still cleanly recognizes subsequent STEP 01.02.
        headers = [t for t in tokens if t.kind == TokenKind.STEP_HEADER]
        self.assertEqual([h.attrs["step_code"] for h in headers], ["01.01", "01.02"])

    def test_unclosed_quote_and_unknown_angle_tag(self) -> None:
        doc = (
            'STEP 01.01 [SPEC="unterminated]\n'
            "<<UNKNOWN foo=bar>>\n"
        )
        tokens = _lex_with_chunk_size(doc, 2)
        reasons = [t.error_reason for t in tokens if t.kind == TokenKind.LEX_ERROR]
        self.assertIn(LexErrorReason.UNCLOSED_QUOTE, reasons)
        self.assertIn(LexErrorReason.UNKNOWN_ANGLE_TAG, reasons)

    def test_malformed_step_header_and_line_overflow(self) -> None:
        doc = "STEP INVALID_CODE\n" + ("A" * 100) + "\n"
        tokens = _lex_with_chunk_size(doc, 5, config=LexerConfig(max_line_chars=64))
        reasons = [t.error_reason for t in tokens if t.kind == TokenKind.LEX_ERROR]
        self.assertIn(LexErrorReason.MALFORMED_STEP_HEADER, reasons)
        self.assertIn(LexErrorReason.LINE_OVERFLOW, reasons)

    def test_single_line_inline_step_with_trailing_endstep(self) -> None:
        doc = "STEP 02.01 [KIND=TORQUE] [EN] Bolt A [ZH] 螺栓A <<TORQUE val=210 unit=N·m tol=2.0%>> ENDSTEP"
        t_one = _lex_with_chunk_size(doc, 1)
        t_all = _lex_with_chunk_size(doc, len(doc.encode("utf-8")))
        self.assertEqual(t_one, t_all)
        self.assertEqual(t_one[0].attrs["step_code"], "02.01")
        self.assertEqual(t_one[-1].kind, TokenKind.ENDSTEP)
        self.assertTrue(any(t.kind == TokenKind.TORQUE_TAG for t in t_one))


if __name__ == "__main__":
    unittest.main()
