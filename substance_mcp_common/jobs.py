"""Unified async job lifecycle shared across common runtime and Painter host (R02/R06/R08/PNT-04/PNT-05)."""
from collections import OrderedDict
import copy
import time
import uuid
from .errors import HostError

TERMINAL = frozenset({"succeeded", "failed", "cancelled", "outcome_unknown"})
VALID_TRANSITIONS = {
    "queued": frozenset({"running", "cancelling", "succeeded", "failed", "cancelled", "outcome_unknown"}),
    "running": frozenset({"cancelling", "succeeded", "failed", "cancelled", "outcome_unknown"}),
    "cancelling": frozenset({"succeeded", "failed", "cancelled", "outcome_unknown"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
    "outcome_unknown": frozenset(),
}


class JobReceiptView:
    """Read-only view for terminal jobs pruned from active history (R02)."""
    __slots__ = ("id", "state", "_snapshot")

    def __init__(self, snapshot):
        self.id = snapshot["job_id"]
        self.state = snapshot["state"]
        self._snapshot = copy.deepcopy(snapshot)

    def snapshot(self):
        return copy.deepcopy(self._snapshot)

    def cancel(self):
        return self.snapshot()


class Job:
    def __init__(self, owner, kind, cancel=None, *, error_cls=HostError,
                 operation=None, evidence_kind="native_job", profile=None):
        self.owner = owner
        self._error_cls = error_cls
        self.id = str(uuid.uuid4())
        self.kind = kind
        self.operation = operation or getattr(owner.context, "current_operation", None)
        self.session_id = getattr(owner.context, "session_id", None)
        self.document = owner.context.document_id
        self.evidence_kind = evidence_kind
        self.profile = profile
        self.state = "queued"
        self.progress = None
        self.data = None
        self.error = None
        self.operation_state = None
        self.cleanup_errors = []
        self.cancel_outcome = None  # None | requested | synchronous_terminal | rejected | unknown
        self.created = time.time()
        self.updated = self.created
        self._cancel = cancel
        self._cancel_submitted = False
        self._cleanup = []
        self._cleanup_ran = False
        self._finalizing = False

    def start(self):
        if self.state in TERMINAL or self.state == "cancelling":
            return
        self.state = "running"
        self.updated = time.time()

    def update(self, progress=None, data=None):
        if self.state in TERMINAL:
            return
        self.progress = progress
        if data is not None:
            self.data = self.owner.context.encode(data)
        self.updated = time.time()

    def set_cancel(self, callback):
        if self.state in TERMINAL:
            return
        self._cancel = callback

    def add_cleanup(self, callback):
        if self._cleanup_ran:
            # Already finalizing/terminal: run cleanup immediately once rather than leaking.
            try:
                callback()
            except Exception as exc:
                self.owner.context.cleanup_errors.append(str(exc))
                self.cleanup_errors.append({"code": type(exc).__name__, "message": str(exc)})
            return
        self._cleanup.append(callback)

    def finish(self, state, data=None, error=None):
        if self.state in TERMINAL or self._finalizing:
            return
        if state not in TERMINAL:
            state = "outcome_unknown"
        self._finalizing = True
        encode_error = None
        encoded_data = None
        try:
            self.operation_state = state
            try:
                encoded_data = self.owner.context.encode(data)
            except Exception as exc:
                encode_error = {"code": "job_result_encode_failed", "message": str(exc)}
                encoded_data = None
            self.data = encoded_data
            self.error = error or encode_error
            if encode_error is not None and state in {"succeeded", "cancelled"}:
                self.state = "failed"
            else:
                self.state = state
            self.updated = time.time()
            try:
                self.owner.context.bump()
                if self.data is not None:
                    self.owner.context.refresh_ref_revisions(self.data)
            except Exception as exc:
                if self.error is None:
                    self.error = {"code": "job_revision_update_failed", "message": str(exc)}
                if self.state == "succeeded":
                    self.state = "failed"
        finally:
            callbacks, self._cleanup = self._cleanup, []
            self._cleanup_ran = True
            for callback in callbacks:
                try:
                    callback()
                except Exception as exc:
                    self.owner.context.cleanup_errors.append(str(exc))
                    self.cleanup_errors.append({"code": type(exc).__name__, "message": str(exc)})
            if self.cleanup_errors and self.state in {"succeeded", "cancelled"}:
                self.state = "failed"
                self.error = {
                    "code": "job_cleanup_failed",
                    "message": "The operation finished, but its owned cleanup failed. Inspect operation_state, data and cleanup_errors before further edits.",
                }
            # Always detach cancel callback on terminal state (R06 / PNT-05).
            self._cancel = None
            self._finalizing = False
            self.updated = time.time()
            snap = self.snapshot()
            self.owner.record_terminal_receipt(self.id, snap)
            registry = getattr(self.owner.context, "registry", None)
            if registry is not None:
                ledger = getattr(registry, "ledger", None)
                if ledger is not None:
                    ledger.finish_job(self.id, snap)
                if self.state == "outcome_unknown":
                    setattr(self.owner.context, "resync_required", True)

    def succeed(self, data=None):
        self.finish("succeeded", data)
        registry = getattr(self.owner.context, "registry", None)
        if self.state == "succeeded" and self.operation and registry is not None:
            record_fn = getattr(registry, "record_evidence", None)
            if record_fn is not None:
                record_fn(self.operation, evidence_kind=self.evidence_kind, profile=self.profile)
            else:
                registry.evidence.add(self.operation)

    def fail(self, code, message, data=None):
        self.finish("failed", data, {"code": code, "message": message})

    def accepted(self, data=None):
        return {"status": "accepted", "job_id": self.id, "data": data}

    @property
    def can_cancel(self):
        return (
            self._cancel is not None
            and self.state not in TERMINAL
            and self.state != "cancelling"
            and not self._cancel_submitted
        )

    def snapshot(self):
        return {
            "job_id": self.id,
            "kind": self.kind,
            "operation": self.operation,
            "state": self.state,
            "document": self.document,
            "progress": self.progress,
            "data": self.data,
            "error": self.error,
            "can_cancel": self.can_cancel,
            "cancel_outcome": self.cancel_outcome,
            "operation_state": self.operation_state,
            "cleanup_errors": list(self.cleanup_errors),
            "created": self.created,
            "updated": self.updated,
        }

    def cancel(self):
        # Terminal or already cancelling: return existing snapshot without re-invoking callback (R06/PNT-05).
        if self.state in TERMINAL or self.state == "cancelling" or self._cancel_submitted:
            return self.snapshot()
        if self._cancel is None:
            raise self._error_cls("cancellation_unavailable", "Host operation has no native cancellation.")
        callback = self._cancel
        self._cancel_submitted = True
        try:
            requested = callback()
        except Exception as exc:
            self.cancel_outcome = "unknown"
            self.updated = time.time()
            raise self._error_cls(
                "cancellation_unknown",
                "Native cancellation raised an error; inspect job state before continuing: " + str(exc),
                {"job_id": self.id, "state": self.state},
            ) from exc
        if self.state in TERMINAL:
            self.cancel_outcome = "synchronous_terminal"
            return self.snapshot()
        if requested is False:
            self.cancel_outcome = "rejected"
            self._cancel = None
            self.updated = time.time()
            raise self._error_cls("cancellation_rejected", "Host rejected cancellation.")
        self.cancel_outcome = "requested"
        self.state = "cancelling"
        self.updated = time.time()
        return self.snapshot()


class Jobs:
    def __init__(self, context, *, error_cls=HostError, max_completed=256, max_receipts=8192):
        self.context = context
        self._error_cls = error_cls
        self.max_completed = max_completed
        self.max_receipts = max_receipts
        self.items = {}
        self.receipts = OrderedDict()

    def record_terminal_receipt(self, job_id, snapshot):
        self.receipts[job_id] = copy.deepcopy(snapshot)
        self.receipts.move_to_end(job_id)
        while len(self.receipts) > self.max_receipts:
            self.receipts.popitem(last=False)

    def create(self, kind, cancel=None, *, operation=None, evidence_kind="native_job", profile=None):
        if self.active():
            raise self._error_cls("busy", "A document job is already running.")
        job = Job(self, kind, cancel, error_cls=self._error_cls,
                  operation=operation, evidence_kind=evidence_kind, profile=profile)
        self.items[job.id] = job
        completed = [j for j in self.items.values() if j.state in TERMINAL]
        if len(completed) > self.max_completed:
            for old in completed[:-self.max_completed]:
                self.record_terminal_receipt(old.id, old.snapshot())
                del self.items[old.id]
        return job

    def get(self, job_id):
        if job_id in self.items:
            return self.items[job_id]
        if job_id in self.receipts:
            return JobReceiptView(self.receipts[job_id])
        raise self._error_cls("unknown_job", "Job does not belong to this session.")

    def active(self):
        return [j for j in self.items.values() if j.state not in TERMINAL]

    def invalidate(self, preserve_opening=False):
        for job in self.active():
            if preserve_opening and job.kind in {"project_create", "project_open"}:
                continue
            job.finish("outcome_unknown", error={"code": "document_changed", "message": "Document/session ended before completion."})
