"""Shared request ledger, explicit envelope typing, and effect normalization.

Pure Python (no Adobe or Qt imports). Used by both substance_mcp_common.runtime
and painter_mcp_host.registry so R01/R02/R03/R05/R06/R08 share one contract.
"""
from collections import OrderedDict
import copy
import hashlib
import json
import time
from .errors import HostError, PreconditionError

VALID_STATUSES = frozenset({
    "success", "accepted", "error", "partial_failure",
    "outcome_unknown", "unsupported", "removed_in_host",
})
ENVELOPE_STATUSES = frozenset({
    "accepted", "partial_failure", "outcome_unknown", "unsupported", "removed_in_host",
})
ALLOWED_ENVELOPE_MERGE_KEYS = frozenset({
    "status", "job_id", "data", "error", "warnings", "recovery",
    "changes_applied", "effect_scope",
})
VALID_EFFECT_SCOPES = frozenset({
    "none", "document", "ui", "file", "job_control", "unknown",
})
CONTROL_SUFFIXES = frozenset({
    "status", "capabilities", "types", "job_get", "job_list", "job_cancel",
    "reference_refresh", "request_get", "events_read", "bridge_reload",
    "diagnostics", "window_target",
})


class RawPayload:
    """Explicit wrapper telling Registry.dispatch to place value under data.

    Prevents any dict returned by a handler (such as request_get) from being
    misinterpreted as a top-level status envelope or overwriting request_id.
    """
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class Envelope:
    """Explicit top-level status envelope returned by domain handlers."""
    __slots__ = ("fields",)

    def __init__(self, status, **fields):
        if status not in VALID_STATUSES:
            raise HostError("invalid_envelope_status", "Unsupported envelope status: " + str(status))
        if "request_id" in fields or "observed_revision" in fields:
            raise HostError("invalid_envelope_field", "Handlers cannot override request_id or observed_revision.")
        self.fields = {"status": status, **fields}


def is_control_operation(operation):
    if not isinstance(operation, str):
        return False
    for prefix in ("painter_", "designer_", "sampler_"):
        if operation.startswith(prefix):
            return operation[len(prefix):] in CONTROL_SUFFIXES
    return operation in CONTROL_SUFFIXES


def request_digest(operation, args):
    return hashlib.sha256(
        json.dumps({"operation": operation, "args": args}, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def normalize_effect(mutates, status, explicit_changes=None, effect_scope=None):
    """Single source of truth for changes_applied and document revision policy.

    Returns (changes_applied, normalized_scope, should_bump_document, requires_resync).
    """
    if explicit_changes is not None:
        if type(explicit_changes) is not bool and not (
            isinstance(explicit_changes, str) and explicit_changes in {"pending", "unknown"}
        ):
            raise HostError("invalid_change_outcome", "Handler returned an invalid changes_applied value.")
        changes = explicit_changes
    elif not mutates:
        changes = False
    elif status == "accepted":
        changes = "pending"
    elif status in {"partial_failure", "outcome_unknown"}:
        changes = "unknown"
    elif status in {"unsupported", "removed_in_host", "error"}:
        changes = False
    else:
        changes = True

    if effect_scope is not None:
        if effect_scope not in VALID_EFFECT_SCOPES:
            raise HostError("invalid_effect_scope", "Handler returned an invalid effect_scope value.")
        scope = effect_scope
    elif changes is False:
        scope = "none"
    elif changes == "unknown":
        scope = "unknown"
    elif mutates:
        scope = "document"
    else:
        scope = "none"

    if changes is False:
        return False, scope, False, False
    if changes == "unknown":
        # Unknown side effect: bump revision conservatively and require resync
        # before further document mutations.
        return "unknown", scope, scope in {"document", "unknown"}, True
    if changes == "pending":
        # Accepted async job has not necessarily modified the document yet;
        # job completion/invalidation handles final revision updates.
        return "pending", scope, False, False
    # changes is True
    return True, scope, scope == "document", False


def build_request_lookup_payload(original_response, job_receipt=None):
    """Build immutable request_get data payload with 1-release compatibility fields."""
    snapshot = copy.deepcopy(original_response)
    receipt = copy.deepcopy(job_receipt) if job_receipt is not None else None
    payload = {
        # Canonical nested structure (R01 / PNT-03)
        "original_response": snapshot,
        "original_request_id": snapshot.get("request_id"),
        "original_status": snapshot.get("status"),
        "original_changes_applied": snapshot.get("changes_applied"),
        "original_observed_revision": snapshot.get("observed_revision"),
        "job_receipt": receipt,
        # Backwards-compatible read adapter fields for legacy callers
        "request_id": snapshot.get("request_id"),
        "status": snapshot.get("status"),
        "changes_applied": snapshot.get("changes_applied"),
        "observed_revision": snapshot.get("observed_revision"),
        "data": copy.deepcopy(snapshot.get("data")),
    }
    for optional in ("job_id", "error", "warnings", "recovery", "effect_scope"):
        if optional in snapshot:
            payload[optional] = copy.deepcopy(snapshot[optional])
    return RawPayload(payload)


def extract_original_response(lookup_response):
    """Compatibility adapter for clients reading request_get responses."""
    if not isinstance(lookup_response, dict):
        return None
    data = lookup_response.get("data")
    if isinstance(data, dict) and isinstance(data.get("original_response"), dict):
        return copy.deepcopy(data["original_response"])
    return copy.deepcopy(data) if isinstance(data, dict) else None


def _slim_receipt(response):
    """Compact durable write receipt keeping identity, status, job, error, and revision."""
    copy_resp = copy.deepcopy(response)
    encoded = json.dumps(copy_resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) <= 65536:
        return copy_resp, len(encoded)
    slim = {
        "request_id": copy_resp.get("request_id"),
        "status": copy_resp.get("status"),
        "changes_applied": copy_resp.get("changes_applied"),
        "observed_revision": copy_resp.get("observed_revision"),
        "warnings": copy_resp.get("warnings", [])[:16],
        "receipt_compacted": True,
        "original_bytes": len(encoded),
    }
    for key in ("job_id", "error", "recovery", "effect_scope"):
        if key in copy_resp:
            slim[key] = copy_resp[key]
    raw_slim = json.dumps(slim, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return slim, len(raw_slim)


class RequestLedger:
    """Separates bounded write receipts from LRU read cache, inflight reservations,
    and terminal job receipts (R01/R02/R03/C01).
    """

    def __init__(self, *, max_writes=8192, max_write_bytes=32 * 1024 * 1024,
                 max_reads=2048, max_read_bytes=8 * 1024 * 1024, max_job_receipts=8192):
        self.max_writes = max_writes
        self.max_write_bytes = max_write_bytes
        self.max_reads = max_reads
        self.max_read_bytes = max_read_bytes
        self.max_job_receipts = max_job_receipts
        self._writes = {}  # request_id -> (digest, receipt, byte_size)
        self._write_bytes = 0
        self._reads = OrderedDict()  # request_id -> (digest, response, byte_size)
        self._read_bytes = 0
        self._inflight = {}  # request_id -> entry dict
        self._active_writes = set()  # request_ids currently mutating
        self._request_jobs = {}  # request_id -> job_id
        self._job_receipts = OrderedDict()  # job_id -> terminal snapshot

    @property
    def write_count(self):
        return len(self._writes)

    @property
    def write_bytes(self):
        return self._write_bytes

    @property
    def read_count(self):
        return len(self._reads)

    def has_active_write(self):
        return bool(self._active_writes)

    def active_write_ids(self):
        return sorted(self._active_writes)

    def begin(self, session, request_id, digest, operation, *, mutates=False,
              control=False, target=None, intent_id=None):
        """Reserve request_id before native execution.

        Returns ("replay", response) if already observed with same digest,
        ("in_flight", status_response) if currently executing with same digest,
        or ("execute", reservation) if newly reserved.
        Raises PreconditionError on digest mismatch, reentrant mutation, or write quota.
        """
        existing = self._writes.get(request_id)
        if existing is not None:
            if existing[0] != digest:
                raise PreconditionError("request_id_reused", "Request ID was already used with different arguments.")
            return "replay", copy.deepcopy(existing[1])
        existing_read = self._reads.get(request_id)
        if existing_read is not None:
            if existing_read[0] != digest:
                raise PreconditionError("request_id_reused", "Request ID was already used with different arguments.")
            self._reads.move_to_end(request_id)
            return "replay", copy.deepcopy(existing_read[1])
        inflight = self._inflight.get(request_id)
        if inflight is not None:
            if inflight["digest"] != digest:
                raise PreconditionError("request_id_reused", "In-flight request ID was reused with different arguments.")
            return "in_flight", {
                "request_id": request_id,
                "status": "outcome_unknown",
                "changes_applied": "unknown" if inflight["mutates"] else False,
                "warnings": [],
                "error": {"code": "request_in_flight", "message": "Request is currently executing; wait and query request_get without resubmitting."},
                "data": {"in_flight": True, "operation": inflight["operation"],
                         "intent_id": inflight["intent_id"], "started_at": inflight["started_at"]},
            }
        if mutates and not control and self._active_writes:
            raise PreconditionError(
                "reentrant_mutation_blocked",
                "A mutating host operation is already executing; nested reentrant mutations are rejected.",
                {"active_write_request_ids": sorted(self._active_writes)},
            )
        if mutates and not control:
            if len(self._writes) >= self.max_writes or self._write_bytes >= self.max_write_bytes:
                raise PreconditionError(
                    "session_write_limit",
                    "Session write ledger reached its limit. Recover pending jobs and reconnect to a fresh session before submitting more writes.",
                    {"write_count": len(self._writes), "max_writes": self.max_writes,
                     "write_bytes": self._write_bytes, "max_write_bytes": self.max_write_bytes},
                )
        reservation = {
            "session": session,
            "request_id": request_id,
            "digest": digest,
            "operation": operation,
            "mutates": bool(mutates),
            "control": bool(control),
            "target": target,
            "intent_id": intent_id or request_id,
            "started_at": time.time(),
        }
        self._inflight[request_id] = reservation
        if mutates and not control:
            self._active_writes.add(request_id)
        return "execute", reservation

    def bind_job(self, request_id, job_id):
        if request_id and job_id:
            self._request_jobs[request_id] = job_id

    def finish_job(self, job_id, snapshot):
        if not job_id or not isinstance(snapshot, dict):
            return
        compact = copy.deepcopy(snapshot)
        self._job_receipts[job_id] = compact
        self._job_receipts.move_to_end(job_id)
        while len(self._job_receipts) > self.max_job_receipts:
            self._job_receipts.popitem(last=False)

    def get_job_receipt(self, job_id):
        receipt = self._job_receipts.get(job_id)
        return copy.deepcopy(receipt) if receipt is not None else None

    def job_id_for_request(self, request_id):
        return self._request_jobs.get(request_id)

    def request_job_links(self, limit=50):
        items = list(self._request_jobs.items())[-limit:]
        return [{"request_id": req_id, "job_id": job_id,
                 "terminal_state": (self._job_receipts.get(job_id) or {}).get("state")}
                for req_id, job_id in items]

    def abort_inflight(self, request_id):
        self._inflight.pop(request_id, None)
        self._active_writes.discard(request_id)

    def finish(self, request_id, digest, response, *, mutates=False, control=False, record_write=True):
        """Release inflight reservation and persist into write ledger or read LRU."""
        self._inflight.pop(request_id, None)
        self._active_writes.discard(request_id)
        job_id = response.get("job_id")
        if job_id:
            self.bind_job(request_id, job_id)
        if mutates and not control:
            if not record_write:
                return
            if request_id not in self._writes:
                receipt, size = _slim_receipt(response)
                self._writes[request_id] = (digest, receipt, size)
                self._write_bytes += size
        else:
            receipt, size = _slim_receipt(response)
            if request_id in self._reads:
                _, _, old_size = self._reads.pop(request_id)
                self._read_bytes -= old_size
            self._reads[request_id] = (digest, receipt, size)
            self._read_bytes += size
            while len(self._reads) > self.max_reads or (self._read_bytes > self.max_read_bytes and len(self._reads) > 1):
                _, (_, _, evicted_size) = self._reads.popitem(last=False)
                self._read_bytes -= evicted_size

    def lookup(self, request_id):
        """Return (stored_response, job_receipt) or (None, None) if not observed."""
        if request_id in self._writes:
            resp = copy.deepcopy(self._writes[request_id][1])
            job_id = resp.get("job_id") or self._request_jobs.get(request_id)
            return resp, self.get_job_receipt(job_id) if job_id else None
        if request_id in self._reads:
            self._reads.move_to_end(request_id)
            resp = copy.deepcopy(self._reads[request_id][1])
            job_id = resp.get("job_id") or self._request_jobs.get(request_id)
            return resp, self.get_job_receipt(job_id) if job_id else None
        return None, None

    def is_inflight(self, request_id):
        return request_id in self._inflight
