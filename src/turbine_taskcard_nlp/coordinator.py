"""End-to-end coordinator wiring all eight turbine taskcard modules and verification harnesses."""

from __future__ import annotations

import json
import random
import tempfile
import time
import tracemalloc
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from turbine_taskcard_nlp.bilingual_utf8_bridge.service import UTF8_BOM
from turbine_taskcard_nlp.card_emit_policy.contracts import EmitDisposition
from turbine_taskcard_nlp.overhaul_stream_mux.contracts import (
    ChunkIngestReport,
    ManualPropagationReport,
    MuxConfig,
)
from turbine_taskcard_nlp.overhaul_stream_mux.service import OverhaulStreamMux
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import (
    ManualRevisionRecord,
    OverhaulSessionRecord,
    TorqueSpecBand,
)
from turbine_taskcard_nlp.turbine_card_sqlite.service import TurbineCardSqliteStore


def _default_config_dict() -> dict[str, Any]:
    candidate = Path(__file__).resolve().parents[2] / "config" / "defaults.json"
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    return {
        "service": {"host": "0.0.0.0", "port": 8000, "db_filename": "turbine_taskcard.sqlite3"},
        "stream": {
            "max_session_buffer_bytes": 65536,
            "max_frame_chars": 32768,
            "max_line_chars": 4096,
            "max_nesting_depth": 4,
            "compact_threshold_bytes": 4096,
            "allow_gb18030_fallback": False,
        },
        "manual_defaults": {
            "manual_id": "GT9FA-HOT-SECTION",
            "version": 1,
            "revision_code": "REV-2026.1",
            "late_window_steps": 2,
            "allowed_majors": [1, 2, 3, 4, 5],
            "torque_specs": {
                "ROTOR_TIEBOLT": {
                    "min_nm": "1350.0",
                    "max_nm": "1500.0",
                    "max_tolerance_pct": "5.0",
                    "require_hold": True,
                },
                "STAGE1_BUCKET": {
                    "min_nm": "180.0",
                    "max_nm": "260.0",
                    "max_tolerance_pct": "4.0",
                    "require_hold": True,
                },
                "NOZZLE_SHROUD": {
                    "min_nm": "420.0",
                    "max_nm": "540.0",
                    "max_tolerance_pct": "4.5",
                    "require_hold": True,
                },
                "TRANSITION_PIECE": {
                    "min_nm": "280.0",
                    "max_nm": "360.0",
                    "max_tolerance_pct": "5.0",
                    "require_hold": False,
                },
                "COMBUSTOR_LINER": {
                    "min_nm": "95.0",
                    "max_nm": "145.0",
                    "max_tolerance_pct": "6.0",
                    "require_hold": False,
                },
            },
        },
    }


def _canonical_step_view(store: TurbineCardSqliteStore, mux: OverhaulStreamMux, sid: str) -> dict[str, Any]:
    signed = [
        {
            "step_code": r.step_code,
            "step_kind": r.step_kind,
            "component": r.component,
            "en_text": r.en_text,
            "zh_text": r.zh_text,
            "torque_nm": r.torque_nm,
            "tolerance_pct": r.tolerance_pct,
            "torque_phase": r.torque_phase,
            "checkpoint_code": r.checkpoint_code,
            "witness_level": r.witness_level,
            "timing_tag": r.timing_tag.value,
            "byte_start": r.byte_start,
            "byte_end": r.byte_end,
        }
        for r in store.list_signed_steps(sid)
    ]
    early = [
        {
            "step_code": e.step_code,
            "lang": e.lang,
            "text": e.text,
            "span": e.span.to_dict(),
        }
        for e in mux.emit_policy.list_early_notes(sid)
    ]
    quarantines = [
        {
            "step_code": q.step_code,
            "reason_code": q.reason_code,
            "byte_start": q.byte_start,
            "byte_end": q.byte_end,
        }
        for q in store.list_quarantine_records(sid)
    ]
    snap = mux.buffer_snapshot(sid)
    return {
        "signed": signed,
        "early": early,
        "quarantines": quarantines,
        "bom_stripped": snap.bom_stripped,
    }


class TaskcardCoordinator:
    """Orchestrates SQLite WAL persistence, stream muxing, manual versions, and diagnostics."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        mux_config: Optional[MuxConfig] = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._raw_cfg = _default_config_dict()
        db_name = self._raw_cfg["service"]["db_filename"]
        self._store = TurbineCardSqliteStore(self._data_dir / db_name)
        s_cfg = self._raw_cfg["stream"]
        cfg = mux_config or MuxConfig(
            max_session_buffer_bytes=int(s_cfg["max_session_buffer_bytes"]),
            compact_threshold_bytes=int(s_cfg["compact_threshold_bytes"]),
            max_line_chars=int(s_cfg["max_line_chars"]),
            max_frame_chars=int(s_cfg["max_frame_chars"]),
            max_nesting_depth=int(s_cfg["max_nesting_depth"]),
            allow_gb18030_fallback=bool(s_cfg["allow_gb18030_fallback"]),
        )
        self._mux = OverhaulStreamMux(store=self._store, config=cfg)
        self._ensure_default_manual()

    @property
    def store(self) -> TurbineCardSqliteStore:
        return self._store

    @property
    def mux(self) -> OverhaulStreamMux:
        return self._mux

    @property
    def default_manual_id(self) -> str:
        return str(self._raw_cfg["manual_defaults"]["manual_id"])

    def close(self) -> None:
        self._store.close()

    def _ensure_default_manual(self) -> None:
        md = self._raw_cfg["manual_defaults"]
        if self._store.list_manuals(md["manual_id"]):
            return
        specs = {
            comp: TorqueSpecBand.from_dict(band)
            for comp, band in md["torque_specs"].items()
        }
        self._store.register_manual_revision(
            manual_id=md["manual_id"],
            version=int(md["version"]),
            revision_code=str(md["revision_code"]),
            torque_specs=specs,
            allowed_majors=tuple(int(x) for x in md["allowed_majors"]),
            late_window_steps=int(md["late_window_steps"]),
            activate=True,
        )

    def register_manual(
        self,
        *,
        manual_id: str,
        version: int,
        revision_code: str,
        torque_specs: dict[str, TorqueSpecBand],
        allowed_majors: tuple[int, ...] = (1, 2, 3, 4, 5),
        late_window_steps: int = 2,
        activate: bool = True,
    ) -> tuple[ManualRevisionRecord, Optional[ManualPropagationReport]]:
        rec, _ = self._store.register_manual_revision(
            manual_id=manual_id,
            version=version,
            revision_code=revision_code,
            torque_specs=torque_specs,
            allowed_majors=allowed_majors,
            late_window_steps=late_window_steps,
            activate=False,
        )
        prop: Optional[ManualPropagationReport] = None
        if activate:
            prop = self._mux.propagate_manual_version(manual_id, version)
            rec = self._store.get_manual_version(manual_id, version)
        return rec, prop

    def switch_manual_version(self, manual_id: str, version: int) -> ManualPropagationReport:
        return self._mux.propagate_manual_version(manual_id, version)

    def create_session(
        self,
        *,
        session_id: str,
        turbine_unit: str,
        manual_id: Optional[str] = None,
        initial_major: int = 0,
        initial_minor: int = 0,
        allow_gb18030_fallback: Optional[bool] = None,
    ) -> OverhaulSessionRecord:
        return self._mux.open_session(
            session_id=session_id,
            turbine_unit=turbine_unit,
            manual_id=manual_id or self.default_manual_id,
            initial_major=initial_major,
            initial_minor=initial_minor,
            allow_gb18030_fallback=allow_gb18030_fallback,
        )

    def ingest_bytes(self, session_id: str, chunk: bytes, *, eof: bool = False) -> ChunkIngestReport:
        return self._mux.ingest_chunk(session_id, chunk, eof=eof)

    def rebind_session(self, session_id: str) -> OverhaulSessionRecord:
        return self._mux.rebind_session(session_id)

    def session_cards_view(self, session_id: str) -> dict[str, Any]:
        session = self._store.get_session(session_id)
        signed = [r.to_dict() for r in self._store.list_signed_steps(session_id)]
        early = [e.to_dict() for e in self._mux.emit_policy.list_early_notes(session_id)]
        quarantines = [q.to_dict() for q in self._store.list_quarantine_records(session_id)]
        resync = self._mux.quarantine_service.session_stats(session_id).to_dict()
        snapshot = None
        try:
            snapshot = self._mux.buffer_snapshot(session_id).to_dict()
        except Exception:
            snapshot = None
        return {
            "session": session.to_dict(),
            "signed_cards": signed,
            "early_notes": early,
            "quarantine_records": quarantines,
            "resync_stats": resync,
            "buffer_snapshot": snapshot,
        }

    def health_status(self) -> dict[str, Any]:
        manuals = self._store.list_manuals()
        active_manuals = [
            {"manual_id": m.manual_id, "version": m.version, "revision_code": m.revision_code}
            for m in manuals
            if m.is_active
        ]
        sessions = self._store.list_sessions()
        return {
            "ok": True,
            "service": "turbine_taskcard_nlp",
            "journal_mode": self._store.journal_mode(),
            "active_manuals": active_manuals,
            "session_count": len(sessions),
        }

    def run_chunk_equivalence_check(
        self,
        payload: bytes,
        *,
        seed: int = 42,
        allow_gb18030: bool = False,
        manual_id: Optional[str] = None,
    ) -> dict[str, Any]:
        mid = manual_id or self.default_manual_id
        rng = random.Random(seed)
        views: dict[str, dict[str, Any]] = {}
        modes = ("single_byte", "random_chunks", "whole_payload")
        for mode in modes:
            sid = f"eq-{seed}-{mode}-{rng.randint(1000, 999999)}"
            self.create_session(
                session_id=sid,
                turbine_unit=f"GT-EQ-{mode}",
                manual_id=mid,
                allow_gb18030_fallback=allow_gb18030,
            )
            if mode == "single_byte":
                for i in range(len(payload)):
                    self.ingest_bytes(sid, payload[i : i + 1], eof=(i == len(payload) - 1))
                if not payload:
                    self.ingest_bytes(sid, b"", eof=True)
            elif mode == "random_chunks":
                pos = 0
                while pos < len(payload):
                    step = rng.randint(1, 17)
                    nxt = min(len(payload), pos + step)
                    self.ingest_bytes(sid, payload[pos:nxt], eof=(nxt == len(payload)))
                    pos = nxt
                if not payload:
                    self.ingest_bytes(sid, b"", eof=True)
            else:
                self.ingest_bytes(sid, payload, eof=True)
            views[mode] = _canonical_step_view(self._store, self._mux, sid)

        equal = (
            views["single_byte"] == views["random_chunks"]
            and views["single_byte"] == views["whole_payload"]
        )
        return {
            "equal": equal,
            "signed_count": len(views["whole_payload"]["signed"]),
            "early_count": len(views["whole_payload"]["early"]),
            "quarantine_count": len(views["whole_payload"]["quarantines"]),
            "bom_stripped": views["whole_payload"]["bom_stripped"],
        }

    def run_demo_workflow(self) -> dict[str, Any]:
        mid = self.default_manual_id
        sid = "demo-gt9fa-unit1"
        self.create_session(session_id=sid, turbine_unit="GT-9FA-UNIT1", manual_id=mid)

        stream_v1 = (
            UTF8_BOM
            + (
                "STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=demo-0101]\n"
                "[EN] Inspect stage-1 turbine bucket film-cooling holes ⚠️ and TBC surface.\n"
                "[ZH] 检查透平一级动叶气膜冷却孔 ⚠️ 与热障涂层剥落情况。\n"
                "<<CHECKPOINT code=TBC-01 witness=QA>>\n"
                "ENDSTEP\n"
                "STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=demo-0102]\n"
                "[EN] Re-torque rotor tie-bolt M36 to 1,420.5 N·m in star sequence.\n"
                "[ZH] 按星形顺序复紧转子拉杆螺栓至 1,420.5 N·m 🔧。\n"
                "<<TORQUE val=1,420.5 unit=N·m tol=3.5% seq=2/12>>\n"
                "<<CHECKPOINT code=TRQ-02 witness=HOLD>>\n"
                "ENDSTEP\n"
                "STEP 01.04 [KIND=TORQUE] [COMP=NOZZLE_SHROUD] [IDEM=demo-0104-gap]\n"
                "[EN] Skipped step should be quarantined at 480 N·m.\n"
                "[ZH] 跳步工步应被隔离，设定力矩 480 N·m。\n"
                "<<TORQUE val=480 unit=N·m tol=3.0%>>\n"
                "<<CHECKPOINT code=SHD-04 witness=HOLD>>\n"
                "ENDSTEP\n"
                "STEP 01.03 [KIND=TORQUE] [COMP=NOZZLE_SHROUD] [IDEM=demo-0103]\n"
                "[EN] Torque nozzle shroud retainer to 354.03 ft-lb after resync.\n"
                "[ZH] 重同步后将静叶环压板螺栓拧紧至 480.0 N·m。\n"
                "<<TORQUE val=354.03 unit=ft-lb tol=3.5% seq=3/12>>\n"
                "<<CHECKPOINT code=SHD-03 witness=HOLD>>\n"
                "ENDSTEP\n"
            ).encode("utf-8")
        )

        # Feed in irregular 7-byte slices to demonstrate arbitrary-split parsing.
        pos = 0
        while pos < len(stream_v1):
            self.ingest_bytes(sid, stream_v1[pos : pos + 7], eof=False)
            pos += 7

        # Start an incomplete step under v1, then upgrade manual to v2.
        partial_v1 = (
            "STEP 01.04 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=demo-stale-0104]\n"
            "[EN] Partial old-manual step before revision switch.\n"
        ).encode("utf-8")
        self.ingest_bytes(sid, partial_v1, eof=False)

        v1 = self._store.get_active_manual(mid)
        updated_specs = dict(v1.torque_specs)
        updated_specs["ROTOR_TIEBOLT"] = TorqueSpecBand(
            min_nm=Decimal("1380.0"),
            max_nm=Decimal("1480.0"),
            max_tolerance_pct=Decimal("4.0"),
            require_hold=True,
        )
        _, prop = self.register_manual(
            manual_id=mid,
            version=2,
            revision_code="REV-2026.2",
            torque_specs=updated_specs,
            allowed_majors=v1.allowed_majors,
            late_window_steps=v1.late_window_steps,
            activate=True,
        )

        # Rebind to v2 and continue seamlessly from watermark 01.03 to 01.04.
        self.rebind_session(sid)
        step_v2 = (
            "STEP 01.04 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=demo-v2-0104]\n"
            "[EN] Apply revised v2 tie-bolt torque 1,440.0 N·m and verify witness.\n"
            "[ZH] 按新版二级手册复紧拉杆螺栓至 1,440.0 N·m 并签认见证点。\n"
            "<<TORQUE val=1,440.0 unit=N·m tol=2.5% seq=4/12>>\n"
            "<<CHECKPOINT code=TRQ-04 witness=HOLD>>\n"
            "ENDSTEP\n"
        ).encode("utf-8")
        self.ingest_bytes(sid, step_v2, eof=True)

        view = self.session_cards_view(sid)
        eq = self.run_chunk_equivalence_check(stream_v1, seed=7)
        return {
            "ok": eq["equal"] and len(view["signed_cards"]) == 4,
            "session": view["session"],
            "signed_count": len(view["signed_cards"]),
            "early_note_count": len(view["early_notes"]),
            "quarantine_count": len(view["quarantine_records"]),
            "manual_propagation": prop.to_dict() if prop else None,
            "equivalence_check": eq,
            "signed_steps": [
                {
                    "step_code": c["step_code"],
                    "manual_version": c["manual_version"],
                    "torque_nm": c["torque_nm"],
                    "timing_tag": c["timing_tag"],
                }
                for c in view["signed_cards"]
            ],
        }

    def run_benchmark(self, *, items: int = 600, seed: int = 17) -> dict[str, Any]:
        items = max(10, int(items))
        rng = random.Random(seed)
        sid = f"bench-{items}-{seed}"
        self.create_session(session_id=sid, turbine_unit="GT-BENCH-01", manual_id=self.default_manual_id)

        step_payloads: list[bytes] = []
        for idx in range(1, items + 1):
            major = ((idx - 1) // 200) + 1
            minor = ((idx - 1) % 200) + 1
            if idx % 3 == 1:
                block = (
                    f"STEP {major:02d}.{minor:02d} [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=b-{idx}]\n"
                    f"[EN] Visual boroscope scan #{idx} on first-stage bucket trailing edge.\n"
                    f"[ZH] 第 {idx} 号透平一级动叶尾缘内窥镜目视检查正常。\n"
                    f"<<CHECKPOINT code=VIS-{idx:04d} witness=QA>>\n"
                    "ENDSTEP\n"
                ).encode("utf-8")
            else:
                nm_val = 1380 + (idx % 90)
                block = (
                    f"STEP {major:02d}.{minor:02d} [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=b-{idx}]\n"
                    f"[EN] Tighten rotor tie-bolt #{idx} to {nm_val:,}.0 N·m in balanced order.\n"
                    f"[ZH] 按对称顺序拧紧第 {idx} 号转子拉杆螺栓至 {nm_val:,}.0 N·m。\n"
                    f"<<TORQUE val={nm_val:,}.0 unit=N·m tol=3.0% seq={idx}/{items}>>\n"
                    f"<<CHECKPOINT code=TRQ-{idx:04d} witness=HOLD>>\n"
                    "ENDSTEP\n"
                ).encode("utf-8")
            step_payloads.append(block)

        total_bytes = sum(len(b) for b in step_payloads)
        latencies_ms: list[float] = []

        tracemalloc.start()
        t_start = time.perf_counter()
        for i, blk in enumerate(step_payloads):
            t0 = time.perf_counter()
            # Split each step across 2-3 uneven chunks to benchmark incremental parsing.
            split_a = rng.randint(1, max(1, len(blk) // 3))
            split_b = rng.randint(split_a, max(split_a, (2 * len(blk)) // 3))
            self.ingest_bytes(sid, blk[:split_a], eof=False)
            self.ingest_bytes(sid, blk[split_a:split_b], eof=False)
            self.ingest_bytes(sid, blk[split_b:], eof=(i == len(step_payloads) - 1))
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        elapsed_sec = time.perf_counter() - t_start
        current_mem, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        latencies_ms.sort()
        p50_ms = latencies_ms[len(latencies_ms) // 2]
        p95_idx = min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.95))
        p95_ms = latencies_ms[p95_idx]
        signed_count = len(self._store.list_signed_steps(sid))
        quarantine_count = len(self._store.list_quarantine_records(sid))
        snap = self._mux.buffer_snapshot(sid)

        return {
            "ok": signed_count == items and quarantine_count == 0,
            "items": items,
            "signed_count": signed_count,
            "quarantine_count": quarantine_count,
            "total_bytes": total_bytes,
            "elapsed_sec": round(elapsed_sec, 4),
            "throughput_steps_per_sec": round(items / max(elapsed_sec, 1e-6), 2),
            "throughput_kib_per_sec": round((total_bytes / 1024.0) / max(elapsed_sec, 1e-6), 2),
            "p50_latency_ms": round(p50_ms, 4),
            "p95_latency_ms": round(p95_ms, 4),
            "max_latency_ms": round(latencies_ms[-1], 4),
            "peak_memory_kib": round(peak_mem / 1024.0, 2),
            "current_memory_kib": round(current_mem / 1024.0, 2),
            "peak_session_buffer_bytes": snap.peak_buffer_bytes,
        }

    def run_fuzz_suite(self, *, seed: int = 42, iterations: int = 40) -> dict[str, Any]:
        rng = random.Random(seed)
        iterations = max(5, int(iterations))
        equiv_passed = 0
        total_signed = 0
        total_quarantined = 0
        adversarial_cases = 0

        for it in range(iterations):
            chunks: list[bytes] = []
            if it % 2 == 0:
                chunks.append(UTF8_BOM)
            # Valid step 01.01 with emoji & combining mark.
            chunks.append(
                (
                    f"STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=fz-{it}-01]\n"
                    f"[EN] Re\u0301sume\u0301 bucket scan #{it} ⚠️ with escaped \\[tag\\].\n"
                    f"[ZH] 续接第 {it} 次叶片热障涂层检查 🔧。\n"
                    f"<<CHECKPOINT code=FZ-{it:03d} witness=QA>>\n"
                    "ENDSTEP\n"
                ).encode("utf-8")
            )
            # Inject an adversarial fault in the middle of the stream.
            fault_kind = it % 5
            adversarial_cases += 1
            if fault_kind == 0:
                # Invalid UTF-8 continuation bytes inside a broken unclosed block.
                chunks.append(b"STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT]\n[EN] Bad bytes \xff\xfe\xe4\xb8X\n")
            elif fault_kind == 1:
                # Excessive bracket nesting overflow.
                chunks.append(
                    "STEP 01.02 [[[[[[OVERFLOW]]]]]]\n[EN] Should resync.\n[ZH] 应被隔离。\nENDSTEP\n".encode(
                        "utf-8"
                    )
                )
            elif fault_kind == 2:
                # Unclosed <<TORQUE block.
                chunks.append(
                    "STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT]\n"
                    "[EN] Unclosed torque block 1,410 N·m\n"
                    "[ZH] 未闭合力矩块 1,410 N·m\n"
                    "<<TORQUE val=1,410 unit=N·m tol=3.0%\n"
                    "ENDSTEP\n".encode("utf-8")
                )
            elif fault_kind == 3:
                # Out-of-spec torque value + bilingual mismatch.
                chunks.append(
                    "STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT]\n"
                    "[EN] Over-torqued 2,200 N·m bolt.\n"
                    "[ZH] 超限力矩 1,410 N·m。\n"
                    "<<TORQUE val=2,200 unit=N·m tol=3.0%>>\n"
                    "<<CHECKPOINT code=BAD-02 witness=HOLD>>\n"
                    "ENDSTEP\n".encode("utf-8")
                )
            else:
                # Step jump 01.05 skipping 01.02..01.04.
                chunks.append(
                    "STEP 01.05 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT]\n"
                    "[EN] Jumped step 1,420 N·m.\n"
                    "[ZH] 跳步工步 1,420 N·m。\n"
                    "<<TORQUE val=1,420 unit=N·m tol=3.0%>>\n"
                    "<<CHECKPOINT code=JMP-05 witness=HOLD>>\n"
                    "ENDSTEP\n".encode("utf-8")
                )

            # Valid recovery step 01.02 after resynchronization!
            torque_nm = 1380 + (it % 80)
            chunks.append(
                (
                    f"STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=fz-{it}-02-ok]\n"
                    f"[EN] Recovered bolt torque {torque_nm:,}.0 N·m after fault isolation.\n"
                    f"[ZH] 故障隔离重同步后拉杆力矩 {torque_nm:,}.0 N·m 达标。\n"
                    f"<<TORQUE val={torque_nm:,}.0 unit=N·m tol=3.0% seq=2/12>>\n"
                    f"<<CHECKPOINT code=REC-{it:03d} witness=HOLD>>\n"
                    "ENDSTEP\n"
                ).encode("utf-8")
            )
            if it % 4 == 0:
                # Trailing truncated EOF step.
                chunks.append(b"STEP 01.03 [KIND=NOTE] [COMP=STAGE1_BUCKET]\n[EN] Truncated at EOF")

            payload = b"".join(chunks)
            res = self.run_chunk_equivalence_check(payload, seed=rng.randint(1, 100000))
            if res["equal"] and res["signed_count"] == 2 and res["quarantine_count"] >= 1:
                equiv_passed += 1
            total_signed += res["signed_count"]
            total_quarantined += res["quarantine_count"]

        return {
            "ok": equiv_passed == iterations,
            "seed": seed,
            "iterations": iterations,
            "equivalence_passed": equiv_passed,
            "adversarial_cases_tested": adversarial_cases,
            "total_signed_recovered": total_signed,
            "total_quarantined_events": total_quarantined,
        }


def run_ephemeral_coordinator(action: str, **kwargs: Any) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="turbine_taskcard_") as tmp:
        coord = TaskcardCoordinator(tmp)
        try:
            if action == "demo":
                return coord.run_demo_workflow()
            if action == "bench":
                return coord.run_benchmark(items=int(kwargs.get("items", 600)))
            if action == "fuzz":
                return coord.run_fuzz_suite(
                    seed=int(kwargs.get("seed", 42)),
                    iterations=int(kwargs.get("iterations", 40)),
                )
            raise ValueError(f"Unsupported action: {action}")
        finally:
            coord.close()
