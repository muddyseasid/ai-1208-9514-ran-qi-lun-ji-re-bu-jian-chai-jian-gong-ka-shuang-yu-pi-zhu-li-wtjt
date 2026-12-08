"""Unit tests for multi-unit overhaul stream mux, chunk invariance, backpressure, and version switch."""

from __future__ import annotations

import random
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from turbine_taskcard_nlp.bilingual_utf8_bridge import UTF8_BOM
from turbine_taskcard_nlp.overhaul_stream_mux import (
    BackpressureAction,
    BackpressureError,
    MuxConfig,
    OverhaulStreamMux,
)
from turbine_taskcard_nlp.turbine_card_sqlite import (
    SessionStatus,
    TorqueSpecBand,
    TurbineCardSqliteStore,
)


def _specs() -> dict[str, TorqueSpecBand]:
    return {
        "ROTOR_TIEBOLT": TorqueSpecBand(
            min_nm=Decimal("1350.0"),
            max_nm=Decimal("1500.0"),
            max_tolerance_pct=Decimal("4.5"),
            require_hold=True,
        ),
        "STAGE1_BUCKET": TorqueSpecBand(
            min_nm=Decimal("180.0"),
            max_nm=Decimal("260.0"),
            max_tolerance_pct=Decimal("4.0"),
            require_hold=True,
        ),
        "NOZZLE_SHROUD": TorqueSpecBand(
            min_nm=Decimal("420.0"),
            max_nm=Decimal("540.0"),
            max_tolerance_pct=Decimal("4.5"),
            require_hold=True,
        ),
    }


def _canonical_session_output(store: TurbineCardSqliteStore, mux: OverhaulStreamMux, sid: str):
    signed = [
        (r.step_code, r.step_kind, r.en_text, r.zh_text, r.torque_nm, r.byte_start, r.byte_end)
        for r in store.list_signed_steps(sid)
    ]
    early = [
        (e.step_code, e.lang, e.text, e.span.byte_start, e.span.byte_end)
        for e in mux.emit_policy.list_early_notes(sid)
    ]
    quar = [
        (q.step_code, q.reason_code, q.byte_start, q.byte_end)
        for q in store.list_quarantine_records(sid)
    ]
    return signed, early, quar, mux.buffer_snapshot(sid).bom_stripped


class TestOverhaulStreamMux(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TurbineCardSqliteStore(Path(self._tmp.name) / "mux.sqlite3")
        self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=1,
            revision_code="REV-1",
            torque_specs=_specs(),
            allowed_majors=(1, 2, 3),
            late_window_steps=2,
            activate=True,
        )
        self.mux = OverhaulStreamMux(store=self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_one_byte_random_chunk_and_whole_stream_exact_equivalence(self) -> None:
        payload = (
            UTF8_BOM
            + (
                "STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=eq-0101]\n"
                "[EN] Inspect Re\u0301sume\u0301 cooling holes ⚠️ with \\[TBC\\] notes.\n"
                "[ZH] 检查透平一级动叶气膜冷却孔 ⚠️ 与热障涂层。\n"
                "<<CHECKPOINT code=TBC-01 witness=QA>>\n"
                "ENDSTEP\n"
                "STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=eq-0102]\n"
                "[EN] Torque tie-bolt M36 to 1,420.5 N·m in star order.\n"
                "[ZH] 按星形顺序复紧拉杆螺栓至 1,420.5 N·m 🔧。\n"
                "<<TORQUE val=1,420.5 unit=N·m tol=3.5% seq=2/12>>\n"
                "<<CHECKPOINT code=TRQ-02 witness=HOLD>>\n"
                "ENDSTEP\n"
                "STEP 01.05 [KIND=TORQUE] [COMP=NOZZLE_SHROUD]\n"
                "[EN] Skipped step 480 N·m should quarantine cleanly.\n"
                "[ZH] 跳步工步 480 N·m 应被隔离。\n"
                "<<TORQUE val=480 unit=N·m tol=3.0%>>\n"
                "<<CHECKPOINT code=SHD-05 witness=HOLD>>\n"
                "ENDSTEP\n"
                "STEP 01.03 [KIND=TORQUE] [COMP=NOZZLE_SHROUD] [IDEM=eq-0103]\n"
                "[EN] Tighten nozzle shroud to 354.03 ft-lb.\n"
                "[ZH] 将静叶环紧固至 480.0 N·m。\n"
                "<<TORQUE val=354.03 unit=ft-lb tol=3.0% seq=3/12>>\n"
                "<<CHECKPOINT code=SHD-03 witness=HOLD>>\n"
                "ENDSTEP\n"
            ).encode("utf-8")
        )

        # 1. Single-byte feeding
        self.mux.open_session(session_id="m-1b", turbine_unit="U1", manual_id="GT9FA-HOT")
        for i in range(len(payload)):
            self.mux.ingest_chunk("m-1b", payload[i : i + 1], eof=(i == len(payload) - 1))

        # 2. Seeded random 1..17 byte feeding
        self.mux.open_session(session_id="m-rnd", turbine_unit="U2", manual_id="GT9FA-HOT")
        rng = random.Random(2026)
        pos = 0
        while pos < len(payload):
            sz = rng.randint(1, 17)
            nxt = min(len(payload), pos + sz)
            self.mux.ingest_chunk("m-rnd", payload[pos:nxt], eof=(nxt == len(payload)))
            pos = nxt

        # 3. Single whole-payload feeding
        self.mux.open_session(session_id="m-all", turbine_unit="U3", manual_id="GT9FA-HOT")
        self.mux.ingest_chunk("m-all", payload, eof=True)

        out_1b = _canonical_session_output(self.store, self.mux, "m-1b")
        out_rnd = _canonical_session_output(self.store, self.mux, "m-rnd")
        out_all = _canonical_session_output(self.store, self.mux, "m-all")
        self.assertEqual(out_1b, out_rnd)
        self.assertEqual(out_1b, out_all)
        self.assertEqual(len(out_1b[0]), 3)
        self.assertEqual(len(out_1b[1]), 2)
        self.assertEqual(len(out_1b[2]), 1)
        self.assertTrue(out_1b[3])

    def test_manual_upgrade_and_rollback_invalidates_stale_partials(self) -> None:
        self.mux.open_session(session_id="u-ver", turbine_unit="GT-9FA-01", manual_id="GT9FA-HOT")
        step1 = (
            "STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=v1-01]\n"
            "[EN] Initial inspection under v1.\n"
            "[ZH] 一版手册初检。\n"
            "ENDSTEP\n"
            "STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=v1-stale-02]\n"
            "[EN] Partial torque step still in flight at 1,420.0 N·m\n"
        ).encode("utf-8")
        self.mux.ingest_chunk("u-ver", step1, eof=False)
        self.assertEqual(self.store.get_session("u-ver").watermark, (1, 1))

        # Upgrade manual to v2 -> invalidates u-ver and discards uncommitted 01.02!
        self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=2,
            revision_code="REV-2",
            torque_specs=_specs(),
            activate=False,
        )
        prop_up = self.mux.propagate_manual_version("GT9FA-HOT", 2)
        self.assertIn("u-ver", prop_up.invalidated_sessions)
        self.assertEqual(len(prop_up.discarded_partials), 1)
        self.assertEqual(prop_up.discarded_partials[0].entry.reason_code, "STALE_MANUAL_VERSION")

        # Remaining bytes from old v1 stream are blocked until explicit rebind.
        rest_v1 = (
            "[ZH] 残余旧版中文批注 1,420.0 N·m\n"
            "<<TORQUE val=1,420.0 unit=N·m tol=3.0%>>\n"
            "<<CHECKPOINT code=TRQ-02 witness=HOLD>>\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        rep = self.mux.ingest_chunk("u-ver", rest_v1, eof=False)
        self.assertEqual(rep.session_status, SessionStatus.STALE_MANUAL)
        self.assertEqual(len(self.store.list_signed_steps("u-ver")), 1)

        # Rebind to v2, then rollback to v1 and confirm rollback also invalidates v2 sessions!
        rebound = self.mux.rebind_session("u-ver")
        self.assertEqual(rebound.bound_manual_version, 2)
        self.assertEqual(rebound.watermark, (1, 1))
        prop_rb = self.mux.propagate_manual_version("GT9FA-HOT", 1)
        self.assertIn("u-ver", prop_rb.invalidated_sessions)
        self.assertEqual(self.store.get_session("u-ver").status, SessionStatus.STALE_MANUAL)

    def test_multi_unit_interleaved_streams_are_strictly_isolated(self) -> None:
        self.mux.open_session(session_id="unit-a", turbine_unit="GT-9FA-A", manual_id="GT9FA-HOT")
        self.mux.open_session(session_id="unit-b", turbine_unit="GT-M701F-B", manual_id="GT9FA-HOT")
        stream_a = (
            "STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=ua-1]\n"
            "[EN] Unit A blade scan.\n"
            "[ZH] 机组A叶片扫查。\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        stream_b = (
            "STEP 01.01 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=ub-1]\n"
            "[EN] Unit B bolt torque 1,410.0 N·m.\n"
            "[ZH] 机组B拉杆力矩 1,410.0 N·m。\n"
            "<<TORQUE val=1,410.0 unit=N·m tol=3.0%>>\n"
            "<<CHECKPOINT code=TRQ-B1 witness=HOLD>>\n"
            "ENDSTEP\n"
        ).encode("utf-8")

        max_len = max(len(stream_a), len(stream_b))
        for idx in range(0, max_len, 5):
            if idx < len(stream_a):
                self.mux.ingest_chunk("unit-a", stream_a[idx : idx + 5], eof=(idx + 5 >= len(stream_a)))
            if idx < len(stream_b):
                self.mux.ingest_chunk("unit-b", stream_b[idx : idx + 5], eof=(idx + 5 >= len(stream_b)))

        cards_a = self.store.list_signed_steps("unit-a")
        cards_b = self.store.list_signed_steps("unit-b")
        self.assertEqual(len(cards_a), 1)
        self.assertEqual(len(cards_b), 1)
        self.assertEqual(cards_a[0].turbine_unit, "GT-9FA-A")
        self.assertEqual(cards_b[0].turbine_unit, "GT-M701F-B")
        self.assertEqual(cards_b[0].torque_nm, "1410.0000")

    def test_bounded_buffer_backpressure_reject_mode(self) -> None:
        mux_small = OverhaulStreamMux(
            store=self.store,
            config=MuxConfig(
                max_session_buffer_bytes=256,
                compact_threshold_bytes=64,
                backpressure_action=BackpressureAction.REJECT_CHUNK,
            ),
        )
        mux_small.open_session(session_id="bp-rej", turbine_unit="GT-BP-1", manual_id="GT9FA-HOT")
        mux_small.enqueue_bytes("bp-rej", b"A" * 200)
        with self.assertRaises(BackpressureError):
            mux_small.enqueue_bytes("bp-rej", b"B" * 100)
        snap = mux_small.buffer_snapshot("bp-rej")
        self.assertEqual(snap.buffered_bytes, 200)
        self.assertEqual(snap.backpressure_events, 1)

    def test_bounded_buffer_backpressure_evict_mode_logs_quarantine(self) -> None:
        mux_evict = OverhaulStreamMux(
            store=self.store,
            config=MuxConfig(
                max_session_buffer_bytes=256,
                compact_threshold_bytes=64,
                backpressure_action=BackpressureAction.EVICT_STALLED_FRAME,
            ),
        )
        mux_evict.open_session(session_id="bp-ev", turbine_unit="GT-BP-2", manual_id="GT9FA-HOT")
        mux_evict.enqueue_bytes("bp-ev", b"X" * 200)
        accepted = mux_evict.enqueue_bytes("bp-ev", b"Y" * 100)
        self.assertEqual(accepted, 100)
        q_recs = self.store.list_quarantine_records("bp-ev")
        self.assertEqual(len(q_recs), 1)
        self.assertEqual(q_recs[0].reason_code, "BUFFER_BACKPRESSURE_EVICTED")

    def test_gb18030_fallback_stream_through_mux_decodes_and_commits(self) -> None:
        self.mux.open_session(
            session_id="gb-sess",
            turbine_unit="GT-LEGACY-1",
            manual_id="GT9FA-HOT",
            allow_gb18030_fallback=True,
        )
        raw = (
            b"STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=gb-01]\n"
            b"[EN] Legacy handheld terminal blade note.\n"
            b"[ZH] " + "老旧终端透平叶片批注".encode("gb18030") + b"\n"
            b"ENDSTEP\n"
        )
        rep = self.mux.ingest_chunk("gb-sess", raw, eof=True)
        self.assertGreaterEqual(len(rep.legacy_notices), 8)
        cards = self.store.list_signed_steps("gb-sess")
        self.assertEqual(len(cards), 1)
        self.assertIn("老旧终端透平叶片批注", cards[0].zh_text)


    def test_pretorque_and_cross_version_concurrency_rules_end_to_end(self) -> None:
        self.mux.open_session(session_id="rules-e2e", turbine_unit="GT-RULES", manual_id="GT9FA-HOT")

        # 1. Pre-tightening pass below final lower bound is compliant and signed.
        pre = (
            "STEP 01.01 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=r-pre-01] [PHASE=PRE]\n"
            "[EN] Pre-tighten tie-bolt to 900.0 N·m.\n"
            "[ZH] 预紧拉杆螺栓至 900.0 N·m。\n"
            "<<TORQUE val=900.0 unit=N·m tol=3.0% phase=PRE>>\n"
            "<<CHECKPOINT code=PRE-01 witness=WITNESS>>\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        rep = self.mux.ingest_chunk("rules-e2e", pre, eof=False)
        signed = self.store.list_signed_steps("rules-e2e")
        self.assertEqual(len(signed), 1)
        self.assertEqual(signed[0].torque_phase, "PRE")

        # 2. Final pass with a prior over-torque reading is rejected.
        prior_over = (
            "STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=r-over-02]\n"
            "[EN] Final tighten to 1,420.0 N·m after a 1,650.0 N·m over-torque pass.\n"
            "[ZH] 先前过扭 1,650.0 N·m 后终紧至 1,420.0 N·m。\n"
            "<<TORQUE val=1,650.0 unit=N·m tol=3.0% phase=PRE>>\n"
            "<<TORQUE val=1,420.0 unit=N·m tol=3.0% phase=FINAL>>\n"
            "<<CHECKPOINT code=TRQ-02 witness=HOLD>>\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        rep = self.mux.ingest_chunk("rules-e2e", prior_over, eof=False)
        self.assertEqual(len(self.store.list_signed_steps("rules-e2e")), 1)
        reasons = [q.reason_code for q in self.store.list_quarantine_records("rules-e2e")]
        self.assertIn("TORQUE_OUT_OF_SPEC", reasons)

        # 3. Unknown component is not signable.
        unknown = (
            "STEP 01.02 [KIND=TORQUE] [COMP=MYSTERY_PART] [IDEM=r-unk-02]\n"
            "[EN] Apply 1,420.0 N·m to undocumented component.\n"
            "[ZH] 对未登记部件施加 1,420.0 N·m。\n"
            "<<TORQUE val=1,420.0 unit=N·m tol=3.0% phase=FINAL>>\n"
            "<<CHECKPOINT code=UNK-02 witness=HOLD>>\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        self.mux.ingest_chunk("rules-e2e", unknown, eof=False)
        reasons = [q.reason_code for q in self.store.list_quarantine_records("rules-e2e")]
        self.assertIn("UNKNOWN_COMPONENT", reasons)

        # 4. CLEARANCE step without witness is not released.
        clearance = (
            "STEP 01.02 [KIND=CLEARANCE] [COMP=ROTOR_TIEBOLT] [IDEM=r-clr-02]\n"
            "[EN] Measure axial clearance 0.20 mm.\n"
            "[ZH] 测量轴向间隙 0.20 mm。\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        self.mux.ingest_chunk("rules-e2e", clearance, eof=False)
        self.assertEqual(len(self.store.list_signed_steps("rules-e2e")), 1)
        reasons = [q.reason_code for q in self.store.list_quarantine_records("rules-e2e")]
        self.assertIn("MISSING_CLEARANCE_WITNESS", reasons)

    def test_signoff_uses_same_manual_version_under_concurrent_upgrade(self) -> None:
        self.mux.open_session(session_id="ver-race", turbine_unit="GT-RACE", manual_id="GT9FA-HOT")
        frame_v1 = (
            "STEP 01.01 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=race-01]\n"
            "[EN] Final tighten tie-bolt to 1,420.0 N·m under manual v1.\n"
            "[ZH] 一版手册下终紧拉杆螺栓至 1,420.0 N·m。\n"
            "<<TORQUE val=1,420.0 unit=N·m tol=3.0% phase=FINAL>>\n"
            "<<CHECKPOINT code=TRQ-01 witness=HOLD>>\n"
        ).encode("utf-8")
        self.mux.ingest_chunk("ver-race", frame_v1, eof=False)
        # A manual upgrade lands in the middle of the frame: the uncommitted
        # 01.01 draft was stamped with v1 and must not be signed against v2.
        self.store.register_manual_revision(
            manual_id="GT9FA-HOT",
            version=2,
            revision_code="REV-2",
            torque_specs=_specs(),
            activate=True,
        )
        tail = "ENDSTEP\n".encode("utf-8")
        rep = self.mux.ingest_chunk("ver-race", tail, eof=True)
        self.assertEqual(rep.session_status, SessionStatus.STALE_MANUAL)
        self.assertEqual(len(self.store.list_signed_steps("ver-race")), 0)

        # Rebind to v2 and re-sign the same step against the new manual only.
        rebound = self.mux.rebind_session("ver-race")
        self.assertEqual(rebound.bound_manual_version, 2)
        reframe = (
            "STEP 01.01 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=race-01-v2]\n"
            "[EN] Final tighten tie-bolt to 1,420.0 N·m under manual v2.\n"
            "[ZH] 二版手册下终紧拉杆螺栓至 1,420.0 N·m。\n"
            "<<TORQUE val=1,420.0 unit=N·m tol=3.0% phase=FINAL>>\n"
            "<<CHECKPOINT code=TRQ-01 witness=HOLD>>\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        self.mux.ingest_chunk("ver-race", reframe, eof=True)
        cards = self.store.list_signed_steps("ver-race")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].manual_version, 2)
        self.assertEqual(cards[0].torque_phase, "FINAL")



if __name__ == "__main__":
    unittest.main()
