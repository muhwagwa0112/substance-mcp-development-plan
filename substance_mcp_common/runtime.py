import collections
import dataclasses
import enum
import json
import locale
import math
from pathlib import Path
import platform
import time
import uuid
from .build_info import package_build_info
from .errors import HostError, PreconditionError
from .jobs import Jobs
from .protocol import core_tools
from .request_ledger import (
    ALLOWED_ENVELOPE_MERGE_KEYS,
    ENVELOPE_STATUSES,
    Envelope,
    RawPayload,
    RequestLedger,
    build_request_lookup_payload,
    is_control_operation,
    normalize_effect,
    request_digest,
)
from .scope import PLAN_REPOSITORY, PLAN_REVISION, feature_scope
from .validation import audit_schema_keywords, validate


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
        if c.resync_required and c.writing:
            raise PreconditionError("resync_required", "Document state is uncertain after an unknown outcome; inspect status and refresh references first.")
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
        self.resync_required = False
        self.refs, self.jobs = References(self), Jobs(self)
        self.cleanup_errors, self.runtime_cleanup = [], []
        self._fingerprint, self.registry = None, None
        self._fingerprint_revision = None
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
            self._fingerprint_revision = None
            self.bump()
        getter = getattr(self.adapter, "fingerprint", None)
        if fingerprint and getter is not None:
            current = json.dumps(json_value(getter()), sort_keys=True, separators=(",", ":"))
            if self._fingerprint is not None and current != self._fingerprint:
                self.bump()
            self._fingerprint = current
            self._fingerprint_revision = self.revision
            if not self.jobs.active():
                self.resync_required = False
        elif fingerprint and not self.jobs.active():
            self.resync_required = False

    def content_witness(self):
        getter = getattr(self.adapter, "fingerprint", None)
        if getter is None:
            return None
        try:
            raw = json.dumps(json_value(getter()), sort_keys=True, separators=(",", ":")).encode("utf-8")
            import hashlib
            return hashlib.sha256(raw).hexdigest()
        except Exception:
            return None

    def status(self):
        self.sync_document(fingerprint=not bool(self.jobs.active() or self.adapter.status().get("busy")))
        return {**self.adapter.status(), "product": self.product, "session": self.session_id,
                "document": self.document_id, "revision": self.revision,
                "resync_required": self.resync_required,
                "jobs": [job.snapshot() for job in self.jobs.active()]}

    def require_project(self):
        if not self.adapter.status().get("project_open"):
            raise PreconditionError("project_required", "Open/create an explicit project first.")

    def require_idle(self):
        if self.jobs.active() or self.adapter.status().get("busy"):
            raise PreconditionError("busy", "A host/document operation is already active.")


class Registry:
    def __init__(self, context):
        self.ctx = context
        self.ledger = RequestLedger()
        # Backwards-compatible alias for tests/inspectors expecting .responses
        self.responses = self.ledger._writes
        self.evidence = set()
        self.evidence_records = {}  # (host_build, session, operation, profile) -> record
        self.operations = {}
        self.outcomes = collections.deque(maxlen=100)
        context.registry = self
        product = context.product
        core_descriptors = core_tools(product)
        core_handler_map = {
            product + "_status": lambda c, a: c.status(),
            product + "_capabilities": self.capabilities,
            product + "_job_get": lambda c, a: c.jobs.get(a["job_id"]).snapshot(),
            product + "_job_list": lambda c, a: [job.snapshot() for job in c.jobs.items.values()],
            product + "_job_cancel": lambda c, a: c.jobs.get(a["job_id"]).cancel(),
            product + "_reference_refresh": self.refresh,
            product + "_request_get": self.request_get,
            product + "_bridge_reload": self.reload,
            product + "_diagnostics": self.diagnostics,
            product + "_window_target": self.window_target,
        }
        descriptor_names = [d["name"] for d in core_descriptors]
        if len(descriptor_names) != len(set(descriptor_names)):
            raise ValueError("Duplicate core tool descriptor name.")
        if set(descriptor_names) != set(core_handler_map):
            missing = sorted(set(descriptor_names) - set(core_handler_map))
            extra = sorted(set(core_handler_map) - set(descriptor_names))
            raise ValueError(f"Core tool/handler mismatch: missing={missing}, extra={extra}")
        for descriptor in core_descriptors:
            self.add(descriptor, core_handler_map[descriptor["name"]])
        seen_domain = set()
        for descriptor in context.adapter.tools:
            name = descriptor["name"]
            if name in seen_domain:
                raise ValueError("Duplicate domain tool descriptor: " + name)
            seen_domain.add(name)
            handler = context.adapter.handlers.get(name)
            if handler is None:
                raise ValueError("Missing domain handler: " + name)
            self.add(descriptor, handler)
        extra_handlers = set(context.adapter.handlers) - seen_domain
        if extra_handlers:
            raise ValueError("Unregistered domain handlers without descriptors: " + ", ".join(sorted(extra_handlers)))

    def add(self, descriptor, handler):
        if descriptor["name"] in self.operations:
            raise ValueError("Duplicate domain operation: " + descriptor["name"])
        unsupported = audit_schema_keywords(descriptor.get("inputSchema", {}))
        if unsupported:
            raise ValueError(f"Unsupported schema keywords in {descriptor['name']}: {unsupported}")
        self.operations[descriptor["name"]] = descriptor, handler

    def record_evidence(self, operation, *, evidence_kind="direct_call", profile=None):
        host_version = self.ctx.adapter.status().get("host_version")
        key = (str(host_version), self.ctx.session_id, operation, str(profile or "default"))
        self.evidence.add(operation)
        self.evidence_records[key] = {
            "host_build": host_version,
            "session": self.ctx.session_id,
            "operation": operation,
            "profile": profile or "default",
            "evidence_kind": evidence_kind,
            "level": "native-observed",
            "observed_at": time.time(),
        }

    def build_info(self):
        descriptors = [desc for desc, _ in self.operations.values()]
        return package_build_info(self.ctx.product, descriptors=descriptors)

    def capabilities(self, ctx, args):
        extra = getattr(ctx.adapter, "capabilities", lambda: {})()
        host_version = ctx.adapter.status().get("host_version")
        return {
            **extra,
            "host_version": host_version,
            "build_info": self.build_info(),
            "evidence_scope": "session_and_host_build",
            "evidence_records": list(self.evidence_records.values()),
            "development_plan": {
                "repository": PLAN_REPOSITORY,
                "revision": PLAN_REVISION,
                "feature_groups": feature_scope(ctx.product),
                "scope_is_completion_evidence": False,
            },
            "operations": [
                {
                    "id": name,
                    "route": desc["route"],
                    "implementation_state": desc.get("implementation_state", "implemented"),
                    "runtime_state": "observed_success" if name in self.evidence else "unprobed",
                    "mutates": desc["mutates"],
                    "input_schema": desc["inputSchema"],
                }
                for name, (desc, handler) in self.operations.items()
            ],
        }

    def refresh(self, ctx, args):
        ctx.refs.resolve(args["target"], refresh=True)
        return {**args["target"], "revision": ctx.revision}

    def request_get(self, ctx, args):
        target_id = args["request_id"]
        if self.ledger.is_inflight(target_id):
            raise PreconditionError("request_in_flight", "Request is still running; no-effect is not established.")
        stored, job_receipt = self.ledger.lookup(target_id)
        if stored is None:
            raise PreconditionError("request_not_observed", "Request is unknown or still running; no-effect is not established.")
        return build_request_lookup_payload(stored, job_receipt=job_receipt)

    def reload(self, ctx, args):
        if ctx.jobs.active():
            raise PreconditionError("busy", "Cannot reload bridge while a native job is active.")
        callback = getattr(ctx, "schedule_reload", None)
        if callback is None:
            raise PreconditionError("reload_unavailable", "This host does not provide its fixed-module reload path.")
        callback()
        ctx.reload_pending = True
        return {"reload_scheduled": True, "references_invalidated": True,
                "next": "Rediscover the new session. Do not resubmit document mutations."}

    def diagnostics(self, ctx, args):
        import sys
        qt_version = None
        dpi = None
        try:
            from PySide6 import QtCore, QtGui
            qt_version = QtCore.qVersion()
            app = QtGui.QGuiApplication.instance()
            if app is not None and app.primaryScreen() is not None:
                dpi = {"logical_dpi": app.primaryScreen().logicalDotsPerInch(),
                       "device_pixel_ratio": app.primaryScreen().devicePixelRatio()}
        except Exception:
            pass
        prefixes = (ctx.product + "_mcp_host", ctx.product + "_mcp_contract", "substance_mcp_common")
        modules = [{"name": name, "path": getattr(module, "__file__", None)}
                   for name, module in list(sys.modules.items())
                   if any(name == p or name.startswith(p + ".") for p in prefixes)]
        recent = list(self.outcomes)[-args.get("limit", 20):]
        failure_counts = {}
        for item in self.outcomes:
            code = item.get("error_code")
            if code:
                failure_counts[code] = failure_counts.get(code, 0) + 1
        binfo = self.build_info()
        return {
            "product": ctx.product,
            "host_version": ctx.adapter.status().get("host_version"),
            "python": sys.version.split()[0],
            "qt": qt_version,
            "os": {"system": platform.system(), "release": platform.release(), "version": platform.version()},
            "locale": locale.getlocale()[0],
            "dpi": dpi,
            "contract_hash": binfo.get("contract_hash"),
            "build_info": binfo,
            "session": ctx.session_id,
            "resync_required": ctx.resync_required,
            "ledger": {
                "write_count": self.ledger.write_count,
                "max_writes": self.ledger.max_writes,
                "write_bytes": self.ledger.write_bytes,
                "read_count": self.ledger.read_count,
            },
            "request_job_links": self.ledger.request_job_links(limit=args.get("limit", 20)),
            "modules": sorted(modules, key=lambda item: item["name"]),
            "recent_outcomes": recent,
            "failure_summary": failure_counts,
            "request_arguments_included": False,
            "native_document_contents_included": False,
            "cleanup_errors": ctx.cleanup_errors[-20:],
        }

    def window_target(self, ctx, args):
        from .window_target import describe
        idle = not bool(ctx.jobs.active() or ctx.adapter.status().get("busy"))
        ctx.sync_document(fingerprint=idle)
        witness = ctx.content_witness() if idle else None
        # Obtain the Qt window wrapper AFTER sync_document/content_witness so any
        # internal topLevelWindows() scan during status/UI observation cannot
        # invalidate PySide6's borrowed QQuickWindow wrapper before describe(root).
        if ctx.product == "designer":
            root = ctx.adapter.qt_window()
        elif ctx.product == "sampler":
            root = ctx.adapter.ui.main_window()
        else:
            raise PreconditionError("window_capture_unavailable", "The host has no fixed main-window provider.")
        return {
            **describe(root),
            "session": ctx.session_id,
            "document": ctx.document_id,
            "document_generation": ctx.revision,
            "revision": ctx.revision,
            "idle": idle,
            "content_witness": witness,
            "content_observation_supported": witness is not None,
            "resync_required": ctx.resync_required,
            "renderer_completion_established": False,
        }

    def dispatch(self, request):
        request_id, operation, args = request["request_id"], request["operation"], request.get("args", {})
        digest = request_digest(operation, args)
        response = {"request_id": request_id, "status": "success", "warnings": [], "changes_applied": False}
        c, begun = self.ctx, False
        adapter_scope = False
        reserved = False
        is_mutating = False
        is_control = is_control_operation(operation)
        record_write = True
        try:
            if operation not in self.operations:
                raise PreconditionError("unsupported", "Unknown domain operation.")
            descriptor, handler = self.operations[operation]
            is_mutating = bool(descriptor["mutates"])
            mode, existing = self.ledger.begin(
                c.session_id, request_id, digest, operation,
                mutates=is_mutating, control=is_control,
                target=args.get("target") if isinstance(args, dict) else None,
                intent_id=request.get("intent_id"),
            )
            if mode == "replay":
                return existing
            if mode == "in_flight":
                existing["observed_revision"] = c.revision
                return existing
            reserved = True
            if c.reload_pending and is_mutating:
                raise PreconditionError("reload_pending", "Wait for the new session before submitting another mutation.")
            if request["deadline"] < time.time():
                raise PreconditionError("deadline_expired", "Request expired before host execution.")
            validate(descriptor["inputSchema"], args)
            if is_mutating and not is_control and c.resync_required:
                raise PreconditionError(
                    "resync_required",
                    "Document state became uncertain after a previous unknown outcome; call status to resync before mutating.",
                )
            begin_request = getattr(c.adapter, "begin_request", None)
            if begin_request is not None:
                adapter_scope = True
                begin_request(request_id, operation)
            c.sync_document(fingerprint=not descriptor["busy_safe"])
            if not descriptor["busy_safe"]:
                c.require_idle()
            if descriptor["requires_project"]:
                c.require_project()
            if is_mutating and not is_control and args.get("expected_revision", c.revision) != c.revision:
                raise PreconditionError("revision_conflict", "Document revision changed.")
            c.writing, c.write_revision = is_mutating and not is_control, c.revision
            c.current_operation, c.request_deadline = operation, request["deadline"]
            begun = True
            result = handler(c, args)
            explicit_changes = None
            effect_scope = None
            if isinstance(result, RawPayload):
                response["data"] = c.encode(result.value)
            elif isinstance(result, Envelope):
                encoded_fields = c.encode(result.fields)
                explicit_changes = encoded_fields.pop("changes_applied", None)
                effect_scope = encoded_fields.pop("effect_scope", None)
                for key, val in encoded_fields.items():
                    if key in ALLOWED_ENVELOPE_MERGE_KEYS:
                        response[key] = val
            elif (
                isinstance(result, dict)
                and result.get("status") in ENVELOPE_STATUSES
                and "request_id" not in result
                and "original_response" not in result
            ):
                encoded_env = c.encode(result)
                explicit_changes = encoded_env.pop("changes_applied", None)
                effect_scope = encoded_env.pop("effect_scope", None)
                for key, val in encoded_env.items():
                    if key in ALLOWED_ENVELOPE_MERGE_KEYS:
                        response[key] = val
            else:
                response["data"] = c.encode(result)
            # Enforce request_id immutability unconditionally (R01).
            response["request_id"] = request_id
            if is_control and operation.endswith("_job_cancel"):
                effect_scope = effect_scope or "job_control"
            changes, scope, should_bump, requires_resync = normalize_effect(
                is_mutating, response["status"], explicit_changes, effect_scope
            )
            response["changes_applied"] = changes
            response["effect_scope"] = scope
            if should_bump:
                c.bump()
                c._fingerprint = None
            if requires_resync:
                c.resync_required = True
            if changes is True or changes == "pending":
                c.refresh_ref_revisions(response)
            if response["status"] == "success":
                self.record_evidence(operation, evidence_kind="direct_call")
        except Exception as exc:
            if getattr(exc, "code", None) == "session_write_limit":
                record_write = False
            changed = begun and c.writing and getattr(exc, "changes_applied", None) is not False
            response.update(
                request_id=request_id,
                status="partial_failure" if changed else "error",
                changes_applied="unknown" if changed else False,
                effect_scope="unknown" if changed else "none",
                error={"code": getattr(exc, "code", type(exc).__name__), "message": str(exc),
                       "data": c.encode(getattr(exc, "data", None))},
            )
            if changed:
                c.bump()
                c._fingerprint = None
                c.resync_required = True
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
        self.outcomes.append({
            "time": time.time(),
            "request_id": request_id,
            "operation": operation,
            "status": response["status"],
            "changes_applied": response["changes_applied"],
            "job_id": response.get("job_id"),
            "error_code": (response.get("error") or {}).get("code"),
        })
        if reserved:
            self.ledger.finish(
                request_id, digest, response,
                mutates=is_mutating, control=is_control, record_write=record_write,
            )
        return response
