"""End-to-end tests for CLI subcommands (demo, bench, fuzz) and live ThreadingHTTPServer API."""

from __future__ import annotations

import base64
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout

from turbine_taskcard_nlp.cli import main as cli_main
from turbine_taskcard_nlp.coordinator import TaskcardCoordinator
from turbine_taskcard_nlp.http_api import create_http_server


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestCliAndHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.coord = TaskcardCoordinator(self._tmp.name)
        self.server = create_http_server(self.coord, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)
        self.coord.close()
        self._tmp.cleanup()

    def test_cli_demo_exits_zero_and_emits_valid_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["signed_count"], 4)
        self.assertTrue(data["equivalence_check"]["equal"])

    def test_cli_bench_measures_latency_throughput_and_memory(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["bench", "--items", "120"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["signed_count"], 120)
        self.assertGreater(data["throughput_steps_per_sec"], 0.0)
        self.assertGreater(data["peak_memory_kib"], 0.0)
        self.assertLess(data["elapsed_sec"], 5.0)

    def test_cli_fuzz_verifies_equivalence_and_quarantines(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["fuzz", "--seed", "19", "--iterations", "12"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["equivalence_passed"], 12)
        self.assertGreaterEqual(data["total_quarantined_events"], 12)

    def test_http_healthz_and_routes_catalog(self) -> None:
        st_h, body_h = _http_json(f"{self.base_url}/healthz")
        self.assertEqual(st_h, 200)
        self.assertTrue(body_h["ok"])
        self.assertEqual(body_h["journal_mode"], "wal")

        st_r, body_r = _http_json(f"{self.base_url}/routes")
        self.assertEqual(st_r, 200)
        paths = {r["path"] for r in body_r["routes"]}
        self.assertIn("/api/v1/manuals", paths)
        self.assertIn("/api/v1/sessions/ingest", paths)
        self.assertIn("/api/v1/sessions/cards", paths)

    def test_http_session_streaming_ingest_and_cards_query(self) -> None:
        st_c, body_c = _http_json(
            f"{self.base_url}/api/v1/sessions",
            method="POST",
            payload={"session_id": "http-s1", "turbine_unit": "GT-9FA-HTTP"},
        )
        self.assertEqual(st_c, 201)
        self.assertEqual(body_c["session"]["bound_manual_version"], 1)

        raw_stream = (
            b"\xef\xbb\xbf"
            + (
                "STEP 01.01 [KIND=NOTE] [COMP=STAGE1_BUCKET] [IDEM=hs-01]\n"
                "[EN] Inspect cooling passages.\n"
                "[ZH] 检查透平叶片气膜通道。\n"
                "ENDSTEP\n"
                "STEP 01.02 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT] [IDEM=hs-02]\n"
                "[EN] Apply 1,430.0 N·m to tie-bolt.\n"
                "[ZH] 拉杆螺栓拧紧至 1,430.0 N·m。\n"
                "<<TORQUE val=1,430.0 unit=N·m tol=3.0% seq=2/12>>\n"
                "<<CHECKPOINT code=TRQ-02 witness=HOLD>>\n"
                "ENDSTEP\n"
            ).encode("utf-8")
        )
        mid = len(raw_stream) // 2
        st_i1, _ = _http_json(
            f"{self.base_url}/api/v1/sessions/ingest",
            method="POST",
            payload={
                "session_id": "http-s1",
                "chunk_b64": base64.b64encode(raw_stream[:mid]).decode("ascii"),
                "eof": False,
            },
        )
        self.assertEqual(st_i1, 200)
        st_i2, _ = _http_json(
            f"{self.base_url}/api/v1/sessions/ingest",
            method="POST",
            payload={
                "session_id": "http-s1",
                "chunk_b64": base64.b64encode(raw_stream[mid:]).decode("ascii"),
                "eof": True,
            },
        )
        self.assertEqual(st_i2, 200)

        st_q, cards = _http_json(f"{self.base_url}/api/v1/sessions/cards?session_id=http-s1")
        self.assertEqual(st_q, 200)
        self.assertEqual(len(cards["signed_cards"]), 2)
        self.assertEqual(cards["signed_cards"][1]["torque_nm"], "1430.0000")
        self.assertEqual(len(cards["early_notes"]), 2)

    def test_http_manual_upgrade_propagation_and_session_rebind(self) -> None:
        _http_json(
            f"{self.base_url}/api/v1/sessions",
            method="POST",
            payload={"session_id": "http-ver", "turbine_unit": "GT-M701F-HTTP"},
        )
        _http_json(
            f"{self.base_url}/api/v1/sessions/ingest",
            method="POST",
            payload={
                "session_id": "http-ver",
                "text": "STEP 01.01 [KIND=TORQUE] [COMP=ROTOR_TIEBOLT]\n[EN] Partial v1 frame\n",
                "eof": False,
            },
        )
        st_m, body_m = _http_json(
            f"{self.base_url}/api/v1/manuals",
            method="POST",
            payload={"version": 2, "revision_code": "REV-2026.2", "activate": True},
        )
        self.assertEqual(st_m, 201)
        self.assertIn("http-ver", body_m["propagation"]["invalidated_sessions"])

        st_rb, body_rb = _http_json(
            f"{self.base_url}/api/v1/sessions/rebind",
            method="POST",
            payload={"session_id": "http-ver"},
        )
        self.assertEqual(st_rb, 200)
        self.assertEqual(body_rb["session"]["bound_manual_version"], 2)

        st_list, body_list = _http_json(f"{self.base_url}/api/v1/manuals")
        self.assertEqual(st_list, 200)
        self.assertEqual(len(body_list["manuals"]), 2)


if __name__ == "__main__":
    unittest.main()
