import time
import uuid
from .errors import HostError

TERMINAL = {"succeeded", "failed", "cancelled", "outcome_unknown"}


class Job:
    def __init__(self, owner, kind, cancel=None):
        self.owner = owner
        self.id = str(uuid.uuid4())
        self.kind = kind
        self.operation = owner.context.current_operation
        self.document = owner.context.document_id
        self.state = "queued"
        self.progress = None
        self.data = None
        self.error = None
        self.operation_state = None
        self.cleanup_errors = []
        self.created = time.time()
        self.updated = self.created
        self._cancel = cancel
        self._cleanup = []

    def start(self):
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
        self._cancel = callback

    def add_cleanup(self, callback):
        self._cleanup.append(callback)

    def finish(self, state, data=None, error=None):
        if self.state in TERMINAL:
            return
        self.data = self.owner.context.encode(data)
        self.error = error
        self.state = state
        self.operation_state = state
        self.updated = time.time()
        self.owner.context.bump()
        self.owner.context.refresh_ref_revisions(self.data)
        callbacks, self._cleanup = self._cleanup, []
        for callback in callbacks:
            try:
                callback()
            except Exception as exc:
                self.owner.context.cleanup_errors.append(str(exc))
                self.cleanup_errors.append({"code": type(exc).__name__, "message": str(exc)})
        if self.cleanup_errors and state in {"succeeded", "cancelled"}:
            self.state = "failed"
            self.error = {"code": "job_cleanup_failed", "message": "The operation finished, but its owned cleanup failed. Inspect operation_state, data and cleanup_errors before further edits."}
        # Cleanup may still need the controller captured by cancellation. Once
        # it has run, completed history must not retain that callback's targets.
        self._cancel = None

    def succeed(self, data=None):
        self.finish("succeeded", data)
        if self.state == "succeeded" and self.operation and self.owner.context.registry:
            self.owner.context.registry.evidence.add(self.operation)

    def fail(self, code, message, data=None):
        self.finish("failed", data, {"code": code, "message": message})

    def accepted(self, data=None):
        return {"status": "accepted", "job_id": self.id, "data": data}

    def snapshot(self):
        return {"job_id": self.id, "kind": self.kind, "state": self.state,
                "document": self.document, "progress": self.progress,
                "data": self.data, "error": self.error, "can_cancel": self._cancel is not None,
                "operation_state": self.operation_state, "cleanup_errors": list(self.cleanup_errors),
                "created": self.created, "updated": self.updated}

    def cancel(self):
        if self.state in TERMINAL:
            return self.snapshot()
        if self._cancel is None:
            raise HostError("cancellation_unavailable", "Host operation has no native cancellation.")
        requested = self._cancel()
        if self.state in TERMINAL:
            return self.snapshot()
        if requested is False:
            raise HostError("cancellation_rejected", "Host rejected cancellation.")
        self.state = "cancelling"
        self.updated = time.time()
        return self.snapshot()


class Jobs:
    def __init__(self, context):
        self.context = context
        self.items = {}

    def create(self, kind, cancel=None):
        if self.active():
            raise HostError("busy", "A document job is already running.")
        job = Job(self, kind, cancel)
        self.items[job.id] = job
        # Keep active jobs and a bounded completed history.
        completed = [j for j in self.items.values() if j.state in TERMINAL]
        for old in completed[:-256]:
            del self.items[old.id]
        return job

    def get(self, job_id):
        if job_id not in self.items:
            raise HostError("unknown_job", "Job does not belong to this session.")
        return self.items[job_id]

    def active(self):
        return [j for j in self.items.values() if j.state not in TERMINAL]

    def invalidate(self, preserve_opening=False):
        for job in self.active():
            if preserve_opening and job.kind in {"project_create", "project_open"}:
                continue
            job.finish("outcome_unknown", error={"code": "document_changed", "message": "Document/session ended before completion."})
