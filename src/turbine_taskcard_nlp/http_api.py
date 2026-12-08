"""Standard-library ThreadingHTTPServer exposing taskcard streaming and manual APIs."""

from __future__ import annotations

import base64
import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from turbine_taskcard_nlp.coordinator import TaskcardCoordinator
from turbine_taskcard_nlp.overhaul_stream_mux.contracts import BackpressureError
from turbine_taskcard_nlp.turbine_card_sqlite.contracts import (
    LedgerError,
    ManualNotFoundError,
    OptimisticLockError,
    SessionNotFoundError,
    TorqueSpecBand,
)

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service and SQLite WAL health check"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP routes"},
    {"method": "GET", "path": "/api/v1/manuals", "summary": "List overhaul manual revisions"},
    {"method": "POST", "path": "/api/v1/manuals", "summary": "Register or activate manual revision"},
    {"method": "GET", "path": "/api/v1/sessions", "summary": "List turbine overhaul sessions"},
    {"method": "POST", "path": "/api/v1/sessions", "summary": "Open a new turbine taskcard session"},
    {"method": "POST", "path": "/api/v1/sessions/ingest", "summary": "Ingest UTF-8/base64 stream chunk"},
    {"method": "GET", "path": "/api/v1/sessions/cards", "summary": "Query signed cards, early notes, and quarantines"},
    {"method": "POST", "path": "/api/v1/sessions/rebind", "summary": "Rebind stale session to active manual"},
]


class TaskcardHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        coordinator: TaskcardCoordinator,
    ) -> None:
        self.coordinator = coordinator
        super().__init__(server_address, TaskcardRequestHandler)


class TaskcardRequestHandler(BaseHTTPRequestHandler):
    server: TaskcardHttpServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("Request body exceeds 2 MiB limit")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)
        coord = self.server.coordinator

        try:
            if route == "/healthz":
                self._send_json(HTTPStatus.OK, coord.health_status())
                return
            if route == "/routes":
                self._send_json(HTTPStatus.OK, {"ok": True, "routes": ROUTE_CATALOG})
                return
            if route == "/api/v1/manuals":
                manual_id = qs.get("manual_id", [None])[0]
                manuals = [m.to_dict() for m in coord.store.list_manuals(manual_id)]
                self._send_json(HTTPStatus.OK, {"ok": True, "manuals": manuals})
                return
            if route == "/api/v1/sessions":
                sessions = [s.to_dict() for s in coord.store.list_sessions()]
                self._send_json(HTTPStatus.OK, {"ok": True, "sessions": sessions})
                return
            if route == "/api/v1/sessions/cards":
                sid = qs.get("session_id", [""])[0]
                if not sid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "session_id query parameter is required"})
                    return
                view = coord.session_cards_view(sid)
                self._send_json(HTTPStatus.OK, {"ok": True, **view})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route {route}"})
        except (SessionNotFoundError, ManualNotFoundError) as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        coord = self.server.coordinator

        try:
            body = self._read_json_body()
            if route == "/api/v1/manuals":
                manual_id = str(body.get("manual_id") or coord.default_manual_id)
                version = int(body["version"])
                if body.get("activate_existing"):
                    prop = coord.switch_manual_version(manual_id, version)
                    rec = coord.store.get_manual_version(manual_id, version)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "manual": rec.to_dict(), "propagation": prop.to_dict()},
                    )
                    return
                revision_code = str(body.get("revision_code") or f"REV-{version}")
                raw_specs = body.get("torque_specs")
                if raw_specs:
                    specs = {k.upper(): TorqueSpecBand.from_dict(v) for k, v in raw_specs.items()}
                else:
                    specs = coord.store.get_active_manual(manual_id).torque_specs
                majors = tuple(int(x) for x in body.get("allowed_majors", [1, 2, 3, 4, 5]))
                late_win = int(body.get("late_window_steps", 2))
                activate = bool(body.get("activate", True))
                rec, prop = coord.register_manual(
                    manual_id=manual_id,
                    version=version,
                    revision_code=revision_code,
                    torque_specs=specs,
                    allowed_majors=majors,
                    late_window_steps=late_win,
                    activate=activate,
                )
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "ok": True,
                        "manual": rec.to_dict(),
                        "propagation": prop.to_dict() if prop else None,
                    },
                )
                return

            if route == "/api/v1/sessions":
                sid = str(body["session_id"])
                unit = str(body.get("turbine_unit") or "GT-9FA-UNIT1")
                mid = str(body.get("manual_id") or coord.default_manual_id)
                init_maj = int(body.get("initial_major", 0))
                init_min = int(body.get("initial_minor", 0))
                allow_gb = body.get("allow_gb18030_fallback")
                session = coord.create_session(
                    session_id=sid,
                    turbine_unit=unit,
                    manual_id=mid,
                    initial_major=init_maj,
                    initial_minor=init_min,
                    allow_gb18030_fallback=None if allow_gb is None else bool(allow_gb),
                )
                self._send_json(HTTPStatus.CREATED, {"ok": True, "session": session.to_dict()})
                return

            if route == "/api/v1/sessions/ingest":
                sid = str(body["session_id"])
                if "chunk_b64" in body and body["chunk_b64"] is not None:
                    raw_chunk = base64.b64decode(str(body["chunk_b64"]))
                else:
                    raw_chunk = str(body.get("text", "")).encode("utf-8")
                eof = bool(body.get("eof", False))
                rep = coord.ingest_bytes(sid, raw_chunk, eof=eof)
                self._send_json(HTTPStatus.OK, {"ok": True, "ingest": rep.to_dict()})
                return

            if route == "/api/v1/sessions/rebind":
                sid = str(body["session_id"])
                updated = coord.rebind_session(sid)
                self._send_json(HTTPStatus.OK, {"ok": True, "session": updated.to_dict()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route {route}"})
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except (SessionNotFoundError, ManualNotFoundError) as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except OptimisticLockError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
        except BackpressureError as exc:
            self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": str(exc)})
        except LedgerError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})


def create_http_server(
    coordinator: TaskcardCoordinator,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> TaskcardHttpServer:
    return TaskcardHttpServer((host, port), coordinator)
