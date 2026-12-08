"""Unit tests for incremental bilingual UTF-8 boundary decoding, BOM, and GB18030 fallback."""

from __future__ import annotations

import random
import unittest

from turbine_taskcard_nlp.bilingual_utf8_bridge import (
    BilingualUtf8Bridge,
    DecodeFaultReason,
    REPLACEMENT_CHAR,
    UTF8_BOM,
)


def _decode_partitioned(payload: bytes, chunk_sizes: list[int], *, allow_gb: bool = False):
    bridge = BilingualUtf8Bridge(allow_gb18030_fallback=allow_gb)
    units = []
    faults = []
    notices = []
    pos = 0
    idx = 0
    while pos < len(payload):
        step = chunk_sizes[idx % len(chunk_sizes)]
        idx += 1
        res = bridge.feed(payload[pos : pos + step])
        units.extend(res.units)
        faults.extend(res.faults)
        notices.extend(res.legacy_notices)
        pos += step
    tail = bridge.flush()
    units.extend(tail.units)
    faults.extend(tail.faults)
    notices.extend(tail.legacy_notices)
    return units, faults, notices, bridge.bom_stripped


class TestBilingualUtf8Bridge(unittest.TestCase):
    def test_bom_split_across_first_chunks_strips_cleanly(self) -> None:
        payload = UTF8_BOM + "STEP 01.01\n[ZH] 燃机叶片".encode("utf-8")
        u_whole, f_whole, _, bom_whole = _decode_partitioned(payload, [len(payload)])
        u_one, f_one, _, bom_one = _decode_partitioned(payload, [1])
        u_two, f_two, _, bom_two = _decode_partitioned(payload, [2, 1, 3])

        self.assertTrue(bom_whole and bom_one and bom_two)
        self.assertEqual(f_whole, [])
        self.assertEqual(u_whole, u_one)
        self.assertEqual(u_whole, u_two)
        # First character starts at byte_start=3 (after BOM) and char_offset=0.
        self.assertEqual(u_one[0].char, "S")
        self.assertEqual(u_one[0].byte_start, 3)
        self.assertEqual(u_one[0].char_offset, 0)

    def test_split_cjk_emoji_combining_offsets_match_whole(self) -> None:
        text = "Re\u0301sume\u0301 透平一级动叶 ⚠️ 🔧 1,420.5 N·m"
        payload = text.encode("utf-8")
        u_whole, f_whole, _, _ = _decode_partitioned(payload, [len(payload)])
        u_byte, f_byte, _, _ = _decode_partitioned(payload, [1])
        rng = random.Random(101)
        rand_sizes = [rng.randint(1, 5) for _ in range(len(payload))]
        u_rand, f_rand, _, _ = _decode_partitioned(payload, rand_sizes)

        self.assertEqual(f_whole, [])
        self.assertEqual(f_byte, [])
        self.assertEqual(f_rand, [])
        self.assertEqual(u_whole, u_byte)
        self.assertEqual(u_whole, u_rand)
        self.assertEqual("".join(u.char for u in u_byte), text)
        # Combining acute accent shares grapheme index with base 'e'.
        self.assertEqual(u_byte[1].char, "e")
        self.assertEqual(u_byte[2].char, "\u0301")
        self.assertEqual(u_byte[1].grapheme_index, u_byte[2].grapheme_index)
        # 4-byte wrench emoji spans exact 4 bytes.
        wrench = next(u for u in u_byte if u.char == "🔧")
        self.assertEqual(wrench.byte_end - wrench.byte_start, 4)

    def test_non_bom_ef_lead_byte_replays_cleanly(self) -> None:
        # Fullwidth left parenthesis '（' is 0xEF 0xBC 0x88, sharing first byte with BOM.
        payload = "（一级动叶）".encode("utf-8")
        u_one, f_one, _, bom_one = _decode_partitioned(payload, [1])
        u_whole, f_whole, _, bom_whole = _decode_partitioned(payload, [len(payload)])

        self.assertFalse(bom_one)
        self.assertFalse(bom_whole)
        self.assertEqual(f_one, [])
        self.assertEqual(u_one, u_whole)
        self.assertEqual("".join(u.char for u in u_one), "（一级动叶）")
        self.assertEqual(u_one[0].byte_start, 0)

    def test_invalid_continuation_overlong_and_surrogate_faults_keep_alignment(self) -> None:
        # 0xE4 0xB8 followed by ASCII 'A', plus UTF-16 surrogate 0xED 0xA0 0x80, plus overlong 0xC0 0xAF.
        payload = b"OK" + b"\xe4\xb8A" + b"\xed\xa0\x80" + b"\xc0\xaf" + "叶".encode("utf-8")
        u_one, f_one, _, _ = _decode_partitioned(payload, [1])
        u_whole, f_whole, _, _ = _decode_partitioned(payload, [len(payload)])

        self.assertEqual(u_one, u_whole)
        self.assertEqual(f_one, f_whole)
        reasons = {f.reason for f in f_one}
        self.assertIn(DecodeFaultReason.INVALID_CONTINUATION, reasons)
        self.assertIn(DecodeFaultReason.SURROGATE_CODEPOINT, reasons)
        self.assertIn(DecodeFaultReason.OVERLONG_ENCODING, reasons)
        # ASCII 'A' after broken 2-byte prefix was NOT swallowed.
        decoded_str = "".join(u.char for u in u_one)
        self.assertIn(REPLACEMENT_CHAR + "A", decoded_str)
        self.assertTrue(decoded_str.endswith("叶"))

    def test_truncated_multibyte_at_eof_emits_fault(self) -> None:
        # Take only first 2 bytes of 3-byte CJK character '叶' (0xE5 0x8F 0xB6).
        partial_cjk = "STEP 01.01 ".encode("utf-8") + "叶".encode("utf-8")[:2]
        u_one, f_one, _, _ = _decode_partitioned(partial_cjk, [1])
        u_whole, f_whole, _, _ = _decode_partitioned(partial_cjk, [len(partial_cjk)])

        self.assertEqual(u_one, u_whole)
        self.assertEqual(f_one, f_whole)
        self.assertEqual(len(f_one), 1)
        self.assertEqual(f_one[0].reason, DecodeFaultReason.TRUNCATED_AT_EOF)
        self.assertEqual(u_one[-1].char, REPLACEMENT_CHAR)

    def test_legacy_gb18030_mixed_bytes_and_invalid_continuation_recovery(self) -> None:
        # Mix UTF-8 ASCII header with GB18030 Chinese technician note + stray invalid byte 0xFF.
        gb_word = "燃气轮机叶片".encode("gb18030")
        payload = b"[ZH] " + gb_word + b" \xff OK"
        u_one, f_one, n_one, _ = _decode_partitioned(payload, [1], allow_gb=True)
        u_whole, f_whole, n_whole, _ = _decode_partitioned(payload, [len(payload)], allow_gb=True)

        self.assertEqual(u_one, u_whole)
        self.assertEqual(f_one, f_whole)
        self.assertEqual(n_one, n_whole)
        decoded = "".join(u.char for u in u_one)
        self.assertIn("燃气轮机叶片", decoded)
        self.assertTrue(decoded.endswith(" OK"))
        self.assertGreaterEqual(len(n_one), 6)
        self.assertEqual(len(f_one), 1)


if __name__ == "__main__":
    unittest.main()
