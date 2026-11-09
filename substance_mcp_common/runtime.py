import dataclasses
import collections
import enum
import hashlib
import json
import math
from pathlib import Path
import time
import uuid
from .errors import HostError, PreconditionError
from .jobs import Jobs
from .protocol import core_tools
from .validation import validate
from .scope import feature_scope, PLAN_REPOSITORY, PLAN_REVISION


def json_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise HostError("nonfinite_result", "Native result contains a non-finite number.")
        return value
    if isinstance(value, enum.Enum):
        return {"enum_type": type(value).__name__, "value": value.name}
    if isinstance(value, (Path, uuid.UUID)):
        return str(value)
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise HostError("unserialized_result", "Native dictionary keys need a domain serializer.")
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_value(item) for item in value]
    if dataclasses.is_dataclass(value):
        return {field.name: json_value(getattr(value, field.name)) for field in dataclasses.fields(value)}
    raise HostError("unserialized_result", "Native " + type(value).__name__ + " needs a typed value or session reference.")


class References:
    def __init__(self, context):
        self.context, self.objects, self.keys = context, {}, {}

    def clear(self):
        self.objects.clear()
        self.keys.clear()

    def put(self, obj, kind, key=None):
        identity = (kind, str(key) if key is not None else str(id(obj)))
        handle = self.keys.get(identity) or str(uuid.uuid4())
        self.keys[identity] = handle
        self.objects[handle] = (kind, obj)
        return {"session": self.context.session_id, "document": self.context.document_id,
                "kind": kind, "handle": handle, "revision": self.context.revision}

    def resolve(self, ref, kind=None, refresh=False):
        c = self.context
        if not isinstance(ref, dict) or ref.get("session") != c.session_id or ref.get("document") != c.document_id:
            raise PreconditionError("stale_reference", "Reference belongs to another session/document.")
        record = self.objects.get(ref.get("handle"))
        if record is None or (kind is not None and record[0] != kind) or ref.get("kind") != record[0]:
            raise PreconditionError("invalid_reference", "Unknown reference or wrong native object kind.")
        if c.writing and not refresh and ref.get("revision") != c.write_revision:
            raise PreconditionError("revision_conflict", "Refresh the surviving target after a document change.")
        checker = getattr(c.adapter, "validate_reference", None)
        if checker is not None:
            checker(record[1], record[0])
        return record[1]

    def remove(self, ref):
        handle = ref["handle"]
        self.objects.pop(handle, None)
        self.keys = {key: value for key, value in self.keys.items() if value != handle}


class Context:
    def __init__(self, product, adapter, session_id):
        self.product, self.adapter, self.session_id = product, adapter, session_id
        self.document_id, self._document_key = "closed:" + str(uuid.uuid4()), object()
        self.revision, self.writing, self.write_revision = 0, False, None
        self.current_operation, self.request_deadline = None, None
        self.reload_pending = False
        self.refs, self.jobs = References(self), Jobs(self)
        self.cleanup_errors, self.runtime_cleanup = [], []
        self._fingerprint, self.registry = None, None
        adapter.ctx = self

    def encode(self, value):
        encoder = getattr(self.adapter, "encode", None)
        return json_value(encoder(value) if encoder is not None else value)

    def bump(self):
        self.revision += 1

    def refresh_ref_revisions(self, value):
        if isinstance(value, dict):
            if value.get("session") == self.session_id and value.get("document") == self.document_id and "handle" in value:
                value["revision"] = self.revision
            for item in value.values():
                self.refresh_ref_revisions(item)
        elif isinstance(value, list):
            for item in value:
                self.refresh_ref_revisions(item)

    def sync_document(self, fingerprint=True):
        key = self.adapter.document_key()
        if key != self._document_key:
            self._document_key = key
            self.jobs.invalidate()
            self.refs.clear()
            self.document_id = str(uuid.uuid4())
            self._fingerprint = None
            self.bump()
        getter = getattr(self.adapter, "fingerprint", None)
        if fingerprint and getter is not None:
            current = json.dumps(json_value(getter()), sort_keys=True, separators=(",", ":"))
            if self._fingerprint is not None and current != self._fingerprint:
                self.bump()
            self._fingerprint = current

    def status(self):
        return {**self.adapter.status(), "product": self.product, "session": self.session_id,
                "document": self.document_id, "revision": self.revision,
                "jobs": [job.snapshot() for job in self.jobs.active()]}

    def require_project(self):
        if not self.adapter.status().get("project_open"):
            raise PreconditionError("project_required", "Open/create an explicit project first.")

    def require_idle(self):
        if self.jobs.active() or self.adapter.status().get("busy"):
            raise PreconditionError("busy", "A host/document operation is already active.")


class Registry:
    def __init__(self, context):
        self.ctx, self.responses, self.evidence, self.operations = context, {}, set(), {}
        self.outcomes = collections.deque(maxlen=100)
        context.registry = self
        product = context.product
        handlers = [lambda c,a: c.status(), self.capabilities,
                    lambda c,a: c.jobs.get(a["job_id"]).snapshot(),
                    lambda c,a: [job.snapshot() for job in c.jobs.items.values()],
                    lambda c,a: c.jobs.get(a["job_id"]).cancel(), self.refresh, self.request_get, self.reload, self.diagnostics, self.window_target]
        for descriptor, handler in zip(core_tools(product), handlers):
            self.add(descriptor, handler)
        for descriptor in context.adapter.tools:
            handler = context.adapter.handlers.get(descriptor["name"])
            if handler is None:
                raise ValueError("Missing domain handler: " + descriptor["name"])
            self.add(descriptor, handler)

    def add(self, descriptor, handler):
        if descriptor["name"] in self.operations:
            raise ValueError("Duplicate domain operation: " + descriptor["name"])
        self.operations[descriptor["name"]] = descriptor, handler

    def capabilities(self, ctx, args):
        extra = getattr(ctx.adapter, "capabilities", lambda: {})()
        return {**extra, "host_version": ctx.adapter.status().get("host_version"),
                "development_plan": {"repository": PLAN_REPOSITORY, "revision": PLAN_REVISION,
                                     "feature_groups": feature_scope(ctx.product),
                                     "scope_is_completion_evidence": False},
                "operations": [{"id": name, "route": desc["route"],
                                "implementation_state": desc.get("implementation_state", "implemented"),
                                "runtime_state": "observed_success" if name in self.evidence else "unprobed",
                                "mutates": desc["mutates"], "input_schema": desc["inputSchema"]}
                               for name, (desc, handler) in self.operations.items()]}

    def refresh(self, ctx, args):
        ctx.refs.resolve(args["target"], refresh=True)
        return {**args["target"], "revision": ctx.revision}

    def request_get(self, ctx, args):
        result = self.responses.get(args["request_id"])
        if result is None:
            raise PreconditionError("request_not_observed", "Request is unknown or still running; no-effect is not established.")
        return result[1]

    def reload(self, ctx, args):
        callback = getattr(ctx, "schedule_reload", None)
        if callback is None:
            raise PreconditionError("reload_unavailable", "This host does not provide its fixed-module reload path.")
        callback()
        ctx.reload_pending = True
        return {"reload_scheduled": True, "references_invalidated": True,
                "next": "Rediscover the new session. Do not resubmit document mutations."}

    def diagnostics(self, ctx, args):
        import sys
        from PySide6 import QtCore
        prefixes = (ctx.product + "_mcp_host", ctx.product + "_mcp_contract", "substance_mcp_common")
        modules = [{"name": name, "path": getattr(module, "__file__", None)}
                   for name, module in list(sys.modules.items()) if any(name == p or name.startswith(p + ".") for p in prefixes)]
        return {"python": sys.version.split()[0], "qt": QtCore.qVersion(),
                "session": ctx.session_id, "modules": sorted(modules, key=lambda item: item["name"]),
                "recent_outcomes": list(self.outcomes)[-args.get("limit", 20):],
                "request_arguments_included": False, "native_document_contents_included": False,
                "cleanup_errors": ctx.cleanup_errors[-20:]}

    def window_target(self, ctx, args):
        from .window_target import describe
        if ctx.product == "designer":
            root = ctx.adapter.qt_window()
        elif ctx.product == "sampler":
            root = ctx.adapter.ui.main_window()
        else:
            raise PreconditionError("window_capture_unavailable", "The host has no fixed main-window provider.")
        return {**describe(root), "session": ctx.session_id, "document": ctx.document_id, "revision": ctx.revision}

    def dispatch(self, request):
        request_id, operation, args = request["request_id"], request["operation"], request.get("args", {})
        digest = hashlib.sha256(json.dumps({"operation": operation, "args": args}, sort_keys=True).encode()).hexdigest()
        response = {"request_id": request_id, "status": "success", "warnings": [], "changes_applied": False}
        c, begun = self.ctx, False
        adapter_scope = False
        try:
            previous = self.responses.get(request_id)
            if previous is not None:
                if previous[0] != digest:
                    raise PreconditionError("request_id_reused", "Request ID was already used with different arguments.")
                return previous[1]
            if len(self.responses) >= 8192:
                raise PreconditionError("session_request_limit", "Reconnect to a fresh session before submitting more operations.")
            if operation not in self.operations:
                raise PreconditionError("unsupported", "Unknown domain operation.")
            descriptor, handler = self.operations[operation]
            if c.reload_pending and descriptor["mutates"]:
                raise PreconditionError("reload_pending", "Wait for the new session before submitting another mutation.")
            if request["deadline"] < time.time():
                raise PreconditionError("deadline_expired", "Request expired before host execution.")
            validate(descriptor["inputSchema"], args)
            begin_request = getattr(c.adapter, "begin_request", None)
            if begin_request is not None:
                adapter_scope = True
                begin_request(request_id, operation)
            c.sync_document(fingerprint=not descriptor["busy_safe"])
            if not descriptor["busy_safe"]:
                c.require_idle()
            if descriptor["requires_project"]:
                c.require_project()
            if descriptor["mutates"] and args.get("expected_revision", c.revision) != c.revision:
                raise PreconditionError("revision_conflict", "Document revision changed.")
            c.writing, c.write_revision = descriptor["mutates"], c.revision
            c.current_operation, c.request_deadline = operation, request["deadline"]
            begun = True
            result = handler(c, args)
            envelope = isinstance(result, dict) and result.get("status") in {"accepted", "partial_failure", "outcome_unknown", "unsupported", "removed_in_host"}
            if envelope:
                response.update(c.encode(result))
            else:
                response["data"] = c.encode(result)
            if descriptor["mutates"]:
                c.bump()
                c._fingerprint = None
                # Domain handlers may prove that a failed start changed
                # nothing, or report an uncertain/partially applied result.
                # Preserve that evidence instead of treating every return
                # from a mutating tool as a successful write.
                if envelope and "changes_applied" in result:
                    changed = result["changes_applied"]
                    if type(changed) is not bool and not (isinstance(changed, str) and changed in {"pending", "unknown"}):
                        raise HostError("invalid_change_outcome", "The domain handler returned an invalid changes_applied value.")
                    response["changes_applied"] = changed
                else:
                    response["changes_applied"] = (
                        "pending" if response["status"] == "accepted" else
                        "unknown" if response["status"] in {"partial_failure", "outcome_unknown"} else
                        False if response["status"] in {"unsupported", "removed_in_host"} else True)
                c.refresh_ref_revisions(response)
            if response["status"] == "success":
                self.evidence.add(operation)
        except Exception as exc:
            changed = begun and c.writing and getattr(exc, "changes_applied", None) is not False
            response.update(status="partial_failure" if changed else "error", changes_applied="unknown" if changed else False,
                            error={"code": getattr(exc, "code", type(exc).__name__), "message": str(exc), "data": c.encode(getattr(exc, "data", None))})
            if changed:
                c.bump()
                c._fingerprint = None
                response["recovery"] = {"message": "Read affected document/job state; applied changes may remain."}
        finally:
            if adapter_scope:
                try:
                    c.adapter.end_request()
                except Exception as exc:
                    c.cleanup_errors.append(str(exc))
                    response.setdefault("warnings", []).append({"code": "adapter_request_cleanup_failed", "message": str(exc)})
            c.writing, c.write_revision, c.current_operation = False, None, None
        response["observed_revision"] = c.revision
        self.outcomes.append({"time": time.time(), "request_id": request_id, "operation": operation,
                              "status": response["status"], "changes_applied": response["changes_applied"],
                              "error_code": (response.get("error") or {}).get("code")})
        if request_id not in self.responses:
            self.responses[request_id] = digest, response
        return response
