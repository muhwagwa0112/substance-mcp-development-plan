"""Painter async job lifecycle backed by shared substance_mcp_common.jobs (R02/R06/PNT-04/PNT-05)."""
from substance_mcp_common.jobs import Job as _BaseJob, Jobs as _BaseJobs, TERMINAL, VALID_TRANSITIONS
from .errors import PainterError


class Job(_BaseJob):
    def __init__(self, owner, kind, cancel=None, *, operation=None, evidence_kind="native_job", profile=None):
        super().__init__(owner, kind, cancel, error_cls=PainterError,
                         operation=operation, evidence_kind=evidence_kind, profile=profile)


class Jobs(_BaseJobs):
    def __init__(self, context, *, max_completed=256, max_receipts=8192):
        super().__init__(context, error_cls=PainterError, max_completed=max_completed, max_receipts=max_receipts)

    def create(self, kind, cancel=None, *, operation=None, evidence_kind="native_job", profile=None):
        if self.active():
            raise PainterError("busy", "A document job is already running.")
        job = Job(self, kind, cancel, operation=operation, evidence_kind=evidence_kind, profile=profile)
        self.items[job.id] = job
        completed = [j for j in self.items.values() if j.state in TERMINAL]
        if len(completed) > self.max_completed:
            for old in completed[:-self.max_completed]:
                self.record_terminal_receipt(old.id, old.snapshot())
                del self.items[old.id]
        return job
