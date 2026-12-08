"""SQLite WAL persistence engine for overhaul manuals, sessions, and signed steps."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from turbine_taskcard_nlp.turbine_card_sqlite.contracts import (
    CommitReceipt,
    IdempotencyConflictError,
    ManualNotFoundError,
    ManualRevisionRecord,
    OptimisticLockError,
    OverhaulSessionRecord,
    QuarantineLogEntry,
    SessionNotFoundError,
    SessionStatus,
    SignedStepRecord,
    StaleManualVersionError,
    StepTimingTag,
    TorqueSpecBand,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_step_payload_hash(
    *,
    session_id: str,
    manual_version: int,
    step_code: str,
    step_kind: str,
    component: str,
    en_text: str,
    zh_text: str,
    torque_nm: Optional[str],
    tolerance_pct: Optional[str],
    checkpoint_code: Optional[str],
    torque_phase: Optional[str] = None,
) -> str:
    canonical = json.dumps(
        {
            "session_id": session_id,
            "manual_version": manual_version,
            "step_code": step_code,
            "step_kind": step_kind,
            "component": component,
            "en_text": en_text,
            "zh_text": zh_text,
            "torque_nm": torque_nm,
            "tolerance_pct": tolerance_pct,
            "checkpoint_code": checkpoint_code,
            "torque_phase": torque_phase,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class TurbineCardSqliteStore:
    """Thread-safe SQLite WAL ledger with optimistic locking and idempotency checks."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._active_manual_cache: dict[str, ManualRevisionRecord] = {}
        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._initialize_pragmas_and_schema()

    def _initialize_pragmas_and_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS manual_revisions (
                    manual_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    revision_code TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    late_window_steps INTEGER NOT NULL DEFAULT 2,
                    allowed_majors_json TEXT NOT NULL,
                    torque_specs_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (manual_id, version)
                );

                CREATE TABLE IF NOT EXISTS overhaul_sessions (
                    session_id TEXT PRIMARY KEY,
                    turbine_unit TEXT NOT NULL,
                    manual_id TEXT NOT NULL,
                    bound_manual_version INTEGER NOT NULL,
                    last_major INTEGER NOT NULL DEFAULT 0,
                    last_minor INTEGER NOT NULL DEFAULT 0,
                    revision_seq INTEGER NOT NULL DEFAULT 0,
                    bytes_ingested INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS signed_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    turbine_unit TEXT NOT NULL,
                    manual_id TEXT NOT NULL,
                    manual_version INTEGER NOT NULL,
                    step_code TEXT NOT NULL,
                    step_major INTEGER NOT NULL,
                    step_minor INTEGER NOT NULL,
                    step_kind TEXT NOT NULL,
                    component TEXT NOT NULL,
                    en_text TEXT NOT NULL,
                    zh_text TEXT NOT NULL,
                    torque_nm TEXT,
                    torque_unit_raw TEXT,
                    tolerance_pct TEXT,
                    torque_phase TEXT,
                    checkpoint_code TEXT,
                    witness_level TEXT,
                    timing_tag TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    byte_start INTEGER NOT NULL,
                    byte_end INTEGER NOT NULL,
                    committed_at TEXT NOT NULL,
                    UNIQUE (session_id, idempotency_key),
                    FOREIGN KEY (session_id) REFERENCES overhaul_sessions(session_id)
                );

                CREATE INDEX IF NOT EXISTS idx_signed_steps_session_code
                    ON signed_steps(session_id, step_code);

                CREATE TABLE IF NOT EXISTS quarantine_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    manual_version INTEGER NOT NULL,
                    step_code TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    byte_start INTEGER NOT NULL,
                    byte_end INTEGER NOT NULL,
                    raw_excerpt TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_quarantine_session
                    ON quarantine_records(session_id, id);
                """
            )
            # Migrate ledgers created before torque phase tracking existed.
            cols = {
                str(r[1])
                for r in self._conn.execute("PRAGMA table_info(signed_steps)").fetchall()
            }
            if "torque_phase" not in cols:
                self._conn.execute("ALTER TABLE signed_steps ADD COLUMN torque_phase TEXT")

    @property
    def db_path(self) -> Path:
        return self._db_path

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_manual(self, row: sqlite3.Row) -> ManualRevisionRecord:
        raw_specs = json.loads(row["torque_specs_json"])
        specs = {comp: TorqueSpecBand.from_dict(cfg) for comp, cfg in raw_specs.items()}
        majors = tuple(int(m) for m in json.loads(row["allowed_majors_json"]))
        return ManualRevisionRecord(
            manual_id=row["manual_id"],
            version=int(row["version"]),
            revision_code=row["revision_code"],
            is_active=bool(row["is_active"]),
            late_window_steps=int(row["late_window_steps"]),
            allowed_majors=majors,
            torque_specs=specs,
            created_at=row["created_at"],
        )

    def _row_to_session(self, row: sqlite3.Row) -> OverhaulSessionRecord:
        return OverhaulSessionRecord(
            session_id=row["session_id"],
            turbine_unit=row["turbine_unit"],
            manual_id=row["manual_id"],
            bound_manual_version=int(row["bound_manual_version"]),
            last_major=int(row["last_major"]),
            last_minor=int(row["last_minor"]),
            revision_seq=int(row["revision_seq"]),
            bytes_ingested=int(row["bytes_ingested"]),
            status=SessionStatus(row["status"]),
            updated_at=row["updated_at"],
        )

    def _row_to_signed(self, row: sqlite3.Row) -> SignedStepRecord:
        return SignedStepRecord(
            record_id=int(row["id"]),
            session_id=row["session_id"],
            turbine_unit=row["turbine_unit"],
            manual_id=row["manual_id"],
            manual_version=int(row["manual_version"]),
            step_code=row["step_code"],
            step_major=int(row["step_major"]),
            step_minor=int(row["step_minor"]),
            step_kind=row["step_kind"],
            component=row["component"],
            en_text=row["en_text"],
            zh_text=row["zh_text"],
            torque_nm=row["torque_nm"],
            torque_unit_raw=row["torque_unit_raw"],
            tolerance_pct=row["tolerance_pct"],
            torque_phase=row["torque_phase"],
            checkpoint_code=row["checkpoint_code"],
            witness_level=row["witness_level"],
            timing_tag=StepTimingTag(row["timing_tag"]),
            idempotency_key=row["idempotency_key"],
            payload_hash=row["payload_hash"],
            byte_start=int(row["byte_start"]),
            byte_end=int(row["byte_end"]),
            committed_at=row["committed_at"],
        )

    def _row_to_quarantine(self, row: sqlite3.Row) -> QuarantineLogEntry:
        return QuarantineLogEntry(
            entry_id=int(row["id"]),
            session_id=row["session_id"],
            manual_version=int(row["manual_version"]),
            step_code=row["step_code"],
            reason_code=row["reason_code"],
            detail=row["detail"],
            byte_start=int(row["byte_start"]),
            byte_end=int(row["byte_end"]),
            raw_excerpt=row["raw_excerpt"],
            created_at=row["created_at"],
            metadata=json.loads(row["metadata_json"] or "{}"),
        )

    def register_manual_revision(
        self,
        *,
        manual_id: str,
        version: int,
        revision_code: str,
        torque_specs: dict[str, TorqueSpecBand],
        allowed_majors: tuple[int, ...] = (1, 2, 3, 4, 5),
        late_window_steps: int = 2,
        activate: bool = True,
    ) -> tuple[ManualRevisionRecord, list[str]]:
        now = _utc_now()
        specs_json = json.dumps({k: v.to_dict() for k, v in torque_specs.items()}, sort_keys=True)
        majors_json = json.dumps(list(allowed_majors))
        invalidated: list[str] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if activate:
                    self._conn.execute(
                        "UPDATE manual_revisions SET is_active = 0 WHERE manual_id = ?",
                        (manual_id,),
                    )
                self._conn.execute(
                    """
                    INSERT INTO manual_revisions (
                        manual_id, version, revision_code, is_active,
                        late_window_steps, allowed_majors_json, torque_specs_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(manual_id, version) DO UPDATE SET
                        revision_code = excluded.revision_code,
                        is_active = excluded.is_active,
                        late_window_steps = excluded.late_window_steps,
                        allowed_majors_json = excluded.allowed_majors_json,
                        torque_specs_json = excluded.torque_specs_json
                    """,
                    (
                        manual_id,
                        int(version),
                        revision_code,
                        1 if activate else 0,
                        int(late_window_steps),
                        majors_json,
                        specs_json,
                        now,
                    ),
                )
                if activate:
                    rows = self._conn.execute(
                        """
                        SELECT session_id FROM overhaul_sessions
                        WHERE manual_id = ? AND status = ? AND bound_manual_version != ?
                        """,
                        (manual_id, SessionStatus.ACTIVE.value, int(version)),
                    ).fetchall()
                    invalidated = [str(r["session_id"]) for r in rows]
                    if invalidated:
                        self._conn.execute(
                            """
                            UPDATE overhaul_sessions
                            SET status = ?, updated_at = ?
                            WHERE manual_id = ? AND status = ? AND bound_manual_version != ?
                            """,
                            (
                                SessionStatus.STALE_MANUAL.value,
                                now,
                                manual_id,
                                SessionStatus.ACTIVE.value,
                                int(version),
                            ),
                        )
                row = self._conn.execute(
                    "SELECT * FROM manual_revisions WHERE manual_id = ? AND version = ?",
                    (manual_id, int(version)),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            rec = self._row_to_manual(row)
            if activate:
                self._active_manual_cache[manual_id] = rec
            else:
                self._active_manual_cache.pop(manual_id, None)
        return rec, invalidated

    def activate_manual_version(
        self,
        manual_id: str,
        version: int,
    ) -> tuple[ManualRevisionRecord, list[str]]:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                target = self._conn.execute(
                    "SELECT * FROM manual_revisions WHERE manual_id = ? AND version = ?",
                    (manual_id, int(version)),
                ).fetchone()
                if target is None:
                    raise ManualNotFoundError(f"Manual {manual_id} v{version} not found")
                self._conn.execute(
                    "UPDATE manual_revisions SET is_active = 0 WHERE manual_id = ?",
                    (manual_id,),
                )
                self._conn.execute(
                    "UPDATE manual_revisions SET is_active = 1 WHERE manual_id = ? AND version = ?",
                    (manual_id, int(version)),
                )
                rows = self._conn.execute(
                    """
                    SELECT session_id FROM overhaul_sessions
                    WHERE manual_id = ? AND status != ? AND bound_manual_version != ?
                    """,
                    (manual_id, SessionStatus.CLOSED.value, int(version)),
                ).fetchall()
                invalidated = [str(r["session_id"]) for r in rows]
                self._conn.execute(
                    """
                    UPDATE overhaul_sessions
                    SET status = ?, updated_at = ?
                    WHERE manual_id = ? AND status != ? AND bound_manual_version != ?
                    """,
                    (
                        SessionStatus.STALE_MANUAL.value,
                        now,
                        manual_id,
                        SessionStatus.CLOSED.value,
                        int(version),
                    ),
                )
                updated = self._conn.execute(
                    "SELECT * FROM manual_revisions WHERE manual_id = ? AND version = ?",
                    (manual_id, int(version)),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            rec = self._row_to_manual(updated)
            self._active_manual_cache[manual_id] = rec
        return rec, invalidated

    def get_active_manual(self, manual_id: str) -> ManualRevisionRecord:
        with self._lock:
            cached = self._active_manual_cache.get(manual_id)
            if cached is not None:
                return cached
            row = self._conn.execute(
                "SELECT * FROM manual_revisions WHERE manual_id = ? AND is_active = 1",
                (manual_id,),
            ).fetchone()
            if row is None:
                raise ManualNotFoundError(f"No active manual revision for {manual_id}")
            rec = self._row_to_manual(row)
            self._active_manual_cache[manual_id] = rec
            return rec

    def get_manual_version(self, manual_id: str, version: int) -> ManualRevisionRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM manual_revisions WHERE manual_id = ? AND version = ?",
                (manual_id, int(version)),
            ).fetchone()
        if row is None:
            raise ManualNotFoundError(f"Manual {manual_id} v{version} not found")
        return self._row_to_manual(row)

    def list_manuals(self, manual_id: Optional[str] = None) -> list[ManualRevisionRecord]:
        with self._lock:
            if manual_id:
                rows = self._conn.execute(
                    "SELECT * FROM manual_revisions WHERE manual_id = ? ORDER BY version ASC",
                    (manual_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM manual_revisions ORDER BY manual_id ASC, version ASC"
                ).fetchall()
        return [self._row_to_manual(r) for r in rows]

    def create_session(
        self,
        *,
        session_id: str,
        turbine_unit: str,
        manual_id: str,
        initial_major: int = 0,
        initial_minor: int = 0,
    ) -> OverhaulSessionRecord:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                active = self._conn.execute(
                    "SELECT version FROM manual_revisions WHERE manual_id = ? AND is_active = 1",
                    (manual_id,),
                ).fetchone()
                if active is None:
                    raise ManualNotFoundError(f"Cannot bind session to missing manual {manual_id}")
                self._conn.execute(
                    """
                    INSERT INTO overhaul_sessions (
                        session_id, turbine_unit, manual_id, bound_manual_version,
                        last_major, last_minor, revision_seq, bytes_ingested, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (
                        session_id,
                        turbine_unit,
                        manual_id,
                        int(active["version"]),
                        int(initial_major),
                        int(initial_minor),
                        SessionStatus.ACTIVE.value,
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM overhaul_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self._row_to_session(row)

    def get_session(self, session_id: str) -> OverhaulSessionRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM overhaul_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            raise SessionNotFoundError(f"Session {session_id} not found")
        return self._row_to_session(row)

    def list_sessions(self) -> list[OverhaulSessionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM overhaul_sessions ORDER BY updated_at DESC, session_id ASC"
            ).fetchall()
        return [self._row_to_session(r) for r in rows]

    def rebind_session_manual(
        self,
        session_id: str,
        expected_revision_seq: Optional[int] = None,
    ) -> OverhaulSessionRecord:
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                srow = self._conn.execute(
                    "SELECT * FROM overhaul_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if srow is None:
                    raise SessionNotFoundError(f"Session {session_id} not found")
                cur_seq = int(srow["revision_seq"])
                if expected_revision_seq is not None and cur_seq != expected_revision_seq:
                    raise OptimisticLockError(
                        f"Session {session_id} revision_seq={cur_seq} != expected {expected_revision_seq}"
                    )
                active = self._conn.execute(
                    "SELECT version FROM manual_revisions WHERE manual_id = ? AND is_active = 1",
                    (srow["manual_id"],),
                ).fetchone()
                if active is None:
                    raise ManualNotFoundError(f"No active manual for {srow['manual_id']}")
                cur = self._conn.execute(
                    """
                    UPDATE overhaul_sessions
                    SET bound_manual_version = ?, status = ?, revision_seq = revision_seq + 1, updated_at = ?
                    WHERE session_id = ? AND revision_seq = ?
                    """,
                    (
                        int(active["version"]),
                        SessionStatus.ACTIVE.value,
                        now,
                        session_id,
                        cur_seq,
                    ),
                )
                if cur.rowcount == 0:
                    raise OptimisticLockError(f"Concurrent update on session {session_id}")
                updated = self._conn.execute(
                    "SELECT * FROM overhaul_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self._row_to_session(updated)

    def record_bytes_checkpoint(self, session_id: str, bytes_ingested: int) -> None:
        now = _utc_now()
        with self._lock:
            self._conn.execute(
                "UPDATE overhaul_sessions SET bytes_ingested = ?, updated_at = ? WHERE session_id = ?",
                (int(bytes_ingested), now, session_id),
            )

    def get_signed_step_by_idempotency_key(
        self,
        session_id: str,
        idempotency_key: str,
    ) -> Optional[SignedStepRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM signed_steps WHERE session_id = ? AND idempotency_key = ? LIMIT 1",
                (session_id, idempotency_key),
            ).fetchone()
        return self._row_to_signed(row) if row is not None else None

    def has_signed_step_code(
        self,
        session_id: str,
        step_code: str,
        *,
        exclude_idempotency_key: Optional[str] = None,
    ) -> bool:
        with self._lock:
            if exclude_idempotency_key:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM signed_steps
                    WHERE session_id = ? AND step_code = ? AND idempotency_key != ?
                    LIMIT 1
                    """,
                    (session_id, step_code, exclude_idempotency_key),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT 1 FROM signed_steps WHERE session_id = ? AND step_code = ? LIMIT 1",
                    (session_id, step_code),
                ).fetchone()
        return row is not None

    def commit_signed_step(
        self,
        *,
        session_id: str,
        expected_manual_version: int,
        expected_revision_seq: int,
        step_code: str,
        step_major: int,
        step_minor: int,
        step_kind: str,
        component: str,
        en_text: str,
        zh_text: str,
        torque_nm: Optional[str],
        torque_unit_raw: Optional[str],
        tolerance_pct: Optional[str],
        torque_phase: Optional[str] = None,
        checkpoint_code: Optional[str] = None,
        witness_level: Optional[str] = None,
        timing_tag: StepTimingTag,
        idempotency_key: str,
        byte_start: int,
        byte_end: int,
    ) -> CommitReceipt:
        now = _utc_now()
        payload_hash = compute_step_payload_hash(
            session_id=session_id,
            manual_version=expected_manual_version,
            step_code=step_code,
            step_kind=step_kind,
            component=component,
            en_text=en_text,
            zh_text=zh_text,
            torque_nm=torque_nm,
            tolerance_pct=tolerance_pct,
            checkpoint_code=checkpoint_code,
            torque_phase=torque_phase,
        )
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM signed_steps WHERE session_id = ? AND idempotency_key = ?",
                    (session_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    if existing["payload_hash"] != payload_hash:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key!r} payload digest mismatch"
                        )
                    srow = self._conn.execute(
                        "SELECT revision_seq FROM overhaul_sessions WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    rev = int(srow["revision_seq"]) if srow else expected_revision_seq
                    self._conn.execute("COMMIT")
                    return CommitReceipt(
                        record=self._row_to_signed(existing),
                        deduplicated=True,
                        new_revision_seq=rev,
                        watermark_advanced=False,
                    )

                srow = self._conn.execute(
                    "SELECT * FROM overhaul_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if srow is None:
                    raise SessionNotFoundError(f"Session {session_id} not found")
                active = self._conn.execute(
                    "SELECT version FROM manual_revisions WHERE manual_id = ? AND is_active = 1",
                    (srow["manual_id"],),
                ).fetchone()
                if active is None:
                    raise ManualNotFoundError(f"No active manual for {srow['manual_id']}")
                active_ver = int(active["version"])
                if (
                    srow["status"] == SessionStatus.STALE_MANUAL.value
                    or int(srow["bound_manual_version"]) != active_ver
                    or int(expected_manual_version) != active_ver
                ):
                    raise StaleManualVersionError(
                        f"Session {session_id} bound v{srow['bound_manual_version']} / "
                        f"draft v{expected_manual_version} != active v{active_ver}"
                    )
                cur_seq = int(srow["revision_seq"])
                if cur_seq != int(expected_revision_seq):
                    raise OptimisticLockError(
                        f"Stale revision_seq {expected_revision_seq} for session {session_id}; current is {cur_seq}"
                    )

                old_wm = (int(srow["last_major"]), int(srow["last_minor"]))
                cand_wm = (int(step_major), int(step_minor))
                new_major, new_minor = max(old_wm, cand_wm)
                wm_advanced = (new_major, new_minor) > old_wm

                upd = self._conn.execute(
                    """
                    UPDATE overhaul_sessions
                    SET last_major = ?, last_minor = ?, revision_seq = revision_seq + 1, updated_at = ?
                    WHERE session_id = ? AND revision_seq = ?
                    """,
                    (new_major, new_minor, now, session_id, cur_seq),
                )
                if upd.rowcount == 0:
                    raise OptimisticLockError(f"Optimistic lock race on session {session_id}")

                ins = self._conn.execute(
                    """
                    INSERT INTO signed_steps (
                        session_id, turbine_unit, manual_id, manual_version,
                        step_code, step_major, step_minor, step_kind, component,
                        en_text, zh_text, torque_nm, torque_unit_raw, tolerance_pct,
                        torque_phase, checkpoint_code, witness_level, timing_tag,
                        idempotency_key, payload_hash, byte_start, byte_end, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        srow["turbine_unit"],
                        srow["manual_id"],
                        active_ver,
                        step_code,
                        int(step_major),
                        int(step_minor),
                        step_kind,
                        component,
                        en_text,
                        zh_text,
                        torque_nm,
                        torque_unit_raw,
                        tolerance_pct,
                        torque_phase,
                        checkpoint_code,
                        witness_level,
                        timing_tag.value,
                        idempotency_key,
                        payload_hash,
                        int(byte_start),
                        int(byte_end),
                        now,
                    ),
                )
                rec_row = self._conn.execute(
                    "SELECT * FROM signed_steps WHERE id = ?",
                    (ins.lastrowid,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return CommitReceipt(
            record=self._row_to_signed(rec_row),
            deduplicated=False,
            new_revision_seq=cur_seq + 1,
            watermark_advanced=wm_advanced,
        )

    def append_quarantine(
        self,
        *,
        session_id: str,
        manual_version: int,
        step_code: str,
        reason_code: str,
        detail: str,
        byte_start: int,
        byte_end: int,
        raw_excerpt: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> QuarantineLogEntry:
        now = _utc_now()
        excerpt = raw_excerpt[:240]
        meta_json = json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO quarantine_records (
                        session_id, manual_version, step_code, reason_code, detail,
                        byte_start, byte_end, raw_excerpt, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        int(manual_version),
                        step_code,
                        reason_code,
                        detail,
                        int(byte_start),
                        int(byte_end),
                        excerpt,
                        meta_json,
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM quarantine_records WHERE id = ?",
                    (cur.lastrowid,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self._row_to_quarantine(row)

    def list_signed_steps(self, session_id: str) -> list[SignedStepRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM signed_steps WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        return [self._row_to_signed(r) for r in rows]

    def list_quarantine_records(self, session_id: str) -> list[QuarantineLogEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM quarantine_records WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        return [self._row_to_quarantine(r) for r in rows]
