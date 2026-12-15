"""Durable SQLite WAL workflow store for crash-safe intent/receipt tracking (R03/C06/§9)."""
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid
from .errors import PreconditionError


def _digest_obj(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


class WorkflowStore:
    """Host-independent SQLite journal with WAL + synchronous=FULL and CAS stage locking."""

    def __init__(self, db_path):
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        journal_mode = self._conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(journal_mode).lower() != "wal":
            raise PreconditionError(
                "durable_journal_unavailable",
                "Filesystem does not support SQLite WAL journaling required for durable resume.",
                {"journal_mode": journal_mode, "db_path": str(self.db_path)},
            )
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _init_schema(self):
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                product TEXT NOT NULL,
                inputs_json TEXT NOT NULL,
                inputs_digest TEXT NOT NULL,
                spec_digest TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS stages (
                run_id TEXT NOT NULL,
                stage_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                active_attempt_id TEXT,
                completed_attempt_id TEXT,
                owner TEXT,
                lease_expires_at REAL,
                preconditions_json TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (run_id, stage_id),
                FOREIGN KEY (run_id) REFERENCES runs(run_id)
            );
            CREATE TABLE IF NOT EXISTS attempts (
                attempt_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                stage_id TEXT NOT NULL,
                owner TEXT NOT NULL,
                state TEXT NOT NULL,
                intent_committed INTEGER NOT NULL DEFAULT 0,
                request_id TEXT,
                payload_digest TEXT,
                target_json TEXT,
                native_session TEXT,
                native_job_id TEXT,
                native_operation_id TEXT,
                receipt_json TEXT,
                observation_json TEXT,
                sub_requests_json TEXT NOT NULL DEFAULT '[]',
                error_json TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                FOREIGN KEY (run_id, stage_id) REFERENCES stages(run_id, stage_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_single_active_attempt
                ON attempts(run_id, stage_id)
                WHERE state IN ('claimed', 'intent_committed', 'submitted', 'possibly_submitted');
            """
        )

    def prepare_run(self, product, normalized_inputs, spec_digest, plan, *, run_id=None):
        run_id = run_id or str(uuid.uuid4())
        now = time.time()
        inputs_digest = _digest_obj(normalized_inputs)
        if not isinstance(plan, list) or not plan:
            raise PreconditionError("workflow_plan_empty", "Workflow plan requires at least one stage.")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """INSERT INTO runs(run_id, product, inputs_json, inputs_digest, spec_digest, plan_json, state, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'prepared', ?, ?)""",
                (run_id, product, json.dumps(normalized_inputs, sort_keys=True), inputs_digest,
                 spec_digest, json.dumps(plan, sort_keys=True), now, now),
            )
            for idx, stage in enumerate(plan):
                stage_id = stage["stage_id"]
                kind = stage.get("kind", stage_id)
                self._conn.execute(
                    """INSERT INTO stages(run_id, stage_id, ordinal, kind, state, updated_at)
                       VALUES (?, ?, ?, ?, 'not_started', ?)""",
                    (run_id, stage_id, idx, kind, now),
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_run(run_id)

    def get_run(self, run_id):
        row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise PreconditionError("unknown_workflow_run", "Unknown workflow run: " + str(run_id))
        stages = [dict(r) for r in self._conn.execute(
            "SELECT * FROM stages WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)
        ).fetchall()]
        attempts = [dict(r) for r in self._conn.execute(
            "SELECT * FROM attempts WHERE run_id = ? ORDER BY created_at ASC", (run_id,)
        ).fetchall()]
        return {
            "run_id": row["run_id"],
            "product": row["product"],
            "inputs": json.loads(row["inputs_json"]),
            "inputs_digest": row["inputs_digest"],
            "spec_digest": row["spec_digest"],
            "plan": json.loads(row["plan_json"]),
            "state": row["state"],
            "stages": stages,
            "attempts": attempts,
        }

    def claim_stage(self, run_id, stage_id, owner, preconditions=None, *, lease_seconds=300.0):
        now = time.time()
        attempt_id = str(uuid.uuid4())
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            stage = self._conn.execute(
                "SELECT * FROM stages WHERE run_id = ? AND stage_id = ?", (run_id, stage_id)
            ).fetchone()
            if stage is None:
                raise PreconditionError("unknown_workflow_stage", f"Unknown stage {stage_id} in run {run_id}.")
            if stage["state"] == "succeeded":
                raise PreconditionError("stage_already_completed", f"Stage {stage_id} already succeeded.")
            if stage["state"] in ("blocked_unknown", "possibly_submitted"):
                raise PreconditionError(
                    "stage_blocked_unknown",
                    f"Stage {stage_id} has an unresolved prior intent; reconcile before creating a new attempt.",
                    {"active_attempt_id": stage["active_attempt_id"]},
                )
            if stage["active_attempt_id"]:
                prev = self._conn.execute(
                    "SELECT * FROM attempts WHERE attempt_id = ?", (stage["active_attempt_id"],)
                ).fetchone()
                if prev is not None:
                    if prev["intent_committed"]:
                        raise PreconditionError(
                            "stage_intent_unresolved",
                            f"Stage {stage_id} already committed a mutation intent; automatic retry is forbidden.",
                            {"attempt_id": prev["attempt_id"], "request_id": prev["request_id"]},
                        )
                    if stage["lease_expires_at"] and stage["lease_expires_at"] > now:
                        raise PreconditionError(
                            "stage_already_claimed",
                            f"Stage {stage_id} is currently claimed by {stage['owner']}.",
                            {"owner": stage["owner"], "attempt_id": prev["attempt_id"]},
                        )
                    # Claim without any committed intent and expired lease -> mark abandoned.
                    self._conn.execute(
                        "UPDATE attempts SET state='abandoned_pre_intent', updated_at=? WHERE attempt_id=?",
                        (now, prev["attempt_id"]),
                    )
            self._conn.execute(
                """INSERT INTO attempts(attempt_id, run_id, stage_id, owner, state, intent_committed, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'claimed', 0, ?, ?)""",
                (attempt_id, run_id, stage_id, owner, now, now),
            )
            self._conn.execute(
                """UPDATE stages SET state='claimed', active_attempt_id=?, owner=?, lease_expires_at=?,
                                     preconditions_json=?, updated_at=?
                   WHERE run_id=? AND stage_id=?""",
                (attempt_id, owner, now + lease_seconds, json.dumps(preconditions or {}, sort_keys=True),
                 now, run_id, stage_id),
            )
            self._conn.execute("UPDATE runs SET state='running', updated_at=? WHERE run_id=?", (now, run_id))
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_attempt(attempt_id)

    def get_attempt(self, attempt_id):
        row = self._conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise PreconditionError("unknown_attempt", "Unknown workflow attempt: " + str(attempt_id))
        result = dict(row)
        for key in ("target_json", "receipt_json", "observation_json", "sub_requests_json", "error_json"):
            if result[key] is not None:
                result[key[:-5]] = json.loads(result[key])
            else:
                result[key[:-5]] = None
        return result

    def record_intent(self, attempt_id, request_id, payload_digest, target, *, native_session=None):
        """Durably commit mutation intent BEFORE submitting any native RPC."""
        now = time.time()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            att = self._conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if att is None:
                raise PreconditionError("unknown_attempt", "Unknown attempt: " + str(attempt_id))
            if att["intent_committed"]:
                raise PreconditionError("intent_already_recorded", "Attempt already committed a mutation intent.")
            self._conn.execute(
                """UPDATE attempts
                   SET state='intent_committed', intent_committed=1, request_id=?, payload_digest=?,
                       target_json=?, native_session=?, updated_at=?
                   WHERE attempt_id=?""",
                (request_id, payload_digest, json.dumps(target or {}, sort_keys=True), native_session, now, attempt_id),
            )
            self._conn.execute(
                "UPDATE stages SET state='possibly_submitted', updated_at=? WHERE run_id=? AND stage_id=?",
                (now, att["run_id"], att["stage_id"]),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_attempt(attempt_id)

    def record_sub_request(self, attempt_id, sub_request):
        now = time.time()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            att = self._conn.execute("SELECT sub_requests_json FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if att is None:
                raise PreconditionError("unknown_attempt", "Unknown attempt: " + str(attempt_id))
            items = json.loads(att["sub_requests_json"] or "[]")
            items.append(sub_request)
            self._conn.execute(
                "UPDATE attempts SET sub_requests_json=?, updated_at=? WHERE attempt_id=?",
                (json.dumps(items, ensure_ascii=False), now, attempt_id),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def record_receipt(self, attempt_id, native_receipt, *, terminal=False, state=None):
        now = time.time()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            att = self._conn.execute("SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if att is None:
                raise PreconditionError("unknown_attempt", "Unknown attempt: " + str(attempt_id))
            job_id = native_receipt.get("job_id") or att["native_job_id"]
            session = native_receipt.get("session") or att["native_session"]
            op_id = native_receipt.get("operation_id") or att["native_operation_id"]
            if state is None:
                status = native_receipt.get("status")
                if not terminal:
                    new_state = "submitted" if status == "accepted" else "possibly_submitted"
                elif status == "success":
                    new_state = "succeeded"
                elif status in ("error", "partial_failure") and native_receipt.get("changes_applied") is False:
                    new_state = "failed_no_effect"
                elif status == "outcome_unknown" or native_receipt.get("changes_applied") == "unknown":
                    new_state = "blocked_unknown"
                else:
                    new_state = "failed"
            else:
                new_state = state
            self._conn.execute(
                """UPDATE attempts
                   SET state=?, native_session=?, native_job_id=?, native_operation_id=?,
                       receipt_json=?, updated_at=?
                   WHERE attempt_id=?""",
                (new_state, session, job_id, op_id, json.dumps(native_receipt, ensure_ascii=False), now, attempt_id),
            )
            if terminal:
                stage_state = new_state
                completed_id = attempt_id if new_state == "succeeded" else None
                active_id = attempt_id if new_state == "blocked_unknown" else None
                self._conn.execute(
                    """UPDATE stages SET state=?, active_attempt_id=?, completed_attempt_id=COALESCE(?, completed_attempt_id),
                                         updated_at=?
                       WHERE run_id=? AND stage_id=?""",
                    (stage_state, active_id, completed_id, now, att["run_id"], att["stage_id"]),
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_attempt(attempt_id)

    def record_observation(self, attempt_id, evidence):
        now = time.time()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                "UPDATE attempts SET observation_json=?, updated_at=? WHERE attempt_id=?",
                (json.dumps(evidence, ensure_ascii=False), now, attempt_id),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_attempt(attempt_id)

    def reconcile(self, attempt_id, observed_state):
        """Reconcile an unresolved/possibly_submitted attempt against observed host/artifact state (§9.3)."""
        att = self.get_attempt(attempt_id)
        if not att["intent_committed"]:
            return self.record_receipt(attempt_id, {"reconciled": True, "observed": observed_state},
                                       terminal=True, state="failed_no_effect")
        # request_not_observed is NEVER proof of no-effect (§9.3).
        if observed_state.get("request_not_observed") and not observed_state.get("artifact_reconciled"):
            return self.record_receipt(
                attempt_id,
                {"status": "outcome_unknown", "reconciled": False, "reason": "request_not_observed_is_not_no_effect",
                 "observed": observed_state},
                terminal=True,
                state="blocked_unknown",
            )
        if observed_state.get("terminal_status") == "succeeded" and observed_state.get("outputs_verified", True):
            return self.record_receipt(
                attempt_id,
                {"status": "success", "reconciled": True, "observed": observed_state},
                terminal=True,
                state="succeeded",
            )
        if observed_state.get("terminal_status") in ("failed", "cancelled") and observed_state.get("changes_applied") is False:
            return self.record_receipt(
                attempt_id,
                {"status": "error", "changes_applied": False, "reconciled": True, "observed": observed_state},
                terminal=True,
                state="failed_no_effect",
            )
        return self.record_receipt(
            attempt_id,
            {"status": "outcome_unknown", "reconciled": False, "observed": observed_state},
            terminal=True,
            state="blocked_unknown",
        )

    def check_inputs_unchanged(self, run_id, current_inputs, current_spec_digest):
        run = self.get_run(run_id)
        if _digest_obj(current_inputs) != run["inputs_digest"] or current_spec_digest != run["spec_digest"]:
            raise PreconditionError(
                "workflow_inputs_changed",
                "Workflow inputs or output spec changed since the run was prepared; start a new run instead of reusing stages.",
                {"run_id": run_id},
            )
        return True
