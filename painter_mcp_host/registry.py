import collections
import hashlib
import locale
import platform
import time
from painter_mcp_contract.core import TOOLS
from substance_mcp_common.build_info import package_build_info
from substance_mcp_common.errors import PreconditionError as SchemaError
from substance_mcp_common.request_ledger import (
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
from substance_mcp_common.validation import audit_schema_keywords, validate as validate_schema
from . import codec
from .errors import PainterError, PreconditionError
from .host_versions import compatibility, path_warp_limits, require_supported, version_requirement


def validate(schema, value, path="args"):
    try:
        validate_schema(schema, value, path)
    except SchemaError as exc:
        raise PreconditionError(exc.code, str(exc), exc.data) from exc


class Registry:
    def __init__(self, ctx):
        self.ctx = ctx
        ctx.registry = self
        self.operations = {}
        self.ledger = RequestLedger()
        self.responses = self.ledger._writes
        self.evidence = set()
        self.evidence_records = {}
        self.outcomes = collections.deque(maxlen=100)
        core_handler_map = {
            "painter_status": lambda c, a: (c.sync_document(), c.status())[1],
            "painter_capabilities": self.capabilities,
            "painter_types": lambda c, a: codec.describe(a.get("module"), a.get("name")),
            "painter_job_get": lambda c, a: c.jobs.get(a["job_id"]).snapshot(),
            "painter_job_list": lambda c, a: [j.snapshot() for j in c.jobs.items.values()],
            "painter_job_cancel": lambda c, a: c.jobs.get(a["job_id"]).cancel(),
            "painter_reference_refresh": self.refresh,
            "painter_request_get": self.request_get,
            "painter_events_read": lambda c, a: {"sequence": c.event_sequence, "events": [e for e in c.event_history if e["sequence"] > a.get("after", 0)]},
            "painter_bridge_reload": self.reload,
            "painter_diagnostics": self.diagnostics,
            "painter_window_target": self.window_target,
        }
        descriptor_names = [d["name"] for d in TOOLS]
        if len(descriptor_names) != len(set(descriptor_names)):
            raise ValueError("Duplicate core Painter tool descriptor name.")
        if set(descriptor_names) != set(core_handler_map):
            missing = sorted(set(descriptor_names) - set(core_handler_map))
            extra = sorted(set(core_handler_map) - set(descriptor_names))
            raise ValueError(f"Painter core tool/handler mismatch: missing={missing}, extra={extra}")
        for descriptor in TOOLS:
            self.add(descriptor, core_handler_map[descriptor["name"]])

    def add(self, descriptor, handler):
        if descriptor["name"] in self.operations:
            raise ValueError("Duplicate operation: " + descriptor["name"])
        unsupported = audit_schema_keywords(descriptor.get("inputSchema", {}))
        if unsupported:
            raise ValueError(f"Unsupported schema keywords in {descriptor['name']}: {unsupported}")
        self.operations[descriptor["name"]] = (descriptor, handler)

    def record_evidence(self, operation, *, evidence_kind="direct_call", profile=None):
        host_version = self.ctx.status().get("host_version")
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
        return package_build_info("painter", descriptors=descriptors)

    def request_get(self, ctx, args):
        target_id = args["request_id"]
        if self.ledger.is_inflight(target_id):
            raise PainterError("request_in_flight", "Request is still running; this does not prove it had no effect.")
        stored, job_receipt = self.ledger.lookup(target_id)
        if stored is None:
            raise PainterError("request_not_observed", "Request is unknown or still running; this does not prove it had no effect.")
        return build_request_lookup_payload(stored, job_receipt=job_receipt)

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
        # R15: Include substance_mcp_common alongside Painter host/contract prefixes.
        prefixes = ("painter_mcp_host", "painter_mcp_contract", "substance_mcp_common")
        modules = [{"name": name, "path": getattr(module, "__file__", None)}
                   for name, module in list(sys.modules.items())
                   if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)]
        failure_counts = {}
        for item in self.outcomes:
            code = item.get("error_code")
            if code:
                failure_counts[code] = failure_counts.get(code, 0) + 1
        binfo = self.build_info()
        return {
            "product": "painter",
            "host_version": ctx.status().get("host_version"),
            "python": sys.version.split()[0],
            "qt": qt_version,
            "os": {"system": platform.system(), "release": platform.release(), "version": platform.version()},
            "locale": locale.getlocale()[0],
            "dpi": dpi,
            "contract_hash": binfo.get("contract_hash"),
            "build_info": binfo,
            "session": ctx.session_id,
            "resync_required": getattr(ctx, "resync_required", False),
            "ledger": {
                "write_count": self.ledger.write_count,
                "max_writes": self.ledger.max_writes,
                "write_bytes": self.ledger.write_bytes,
                "read_count": self.ledger.read_count,
            },
            "request_job_links": self.ledger.request_job_links(limit=args.get("limit", 20)),
            "modules": sorted(modules, key=lambda item: item["name"]),
            "recent_outcomes": list(self.outcomes)[-args.get("limit", 20):],
            "failure_summary": failure_counts,
            "request_arguments_included": False,
            "native_document_contents_included": False,
            "cleanup_errors": ctx.cleanup_errors[-20:],
        }

    def window_target(self, ctx, args):
        from substance_mcp_common.window_target import describe
        from .services.ui import _root
        st = ctx.status()
        idle = not bool(st.get("busy") or ctx.jobs.active())
        if idle:
            ctx.sync_document()
        fp = getattr(ctx, "_fingerprint", None)
        witness = hashlib.sha256(fp.encode("utf-8")).hexdigest() if isinstance(fp, str) else None
        return {
            **describe(_root()),
            "session": ctx.session_id,
            "document": ctx.document_id,
            "document_generation": ctx.revision,
            "revision": ctx.revision,
            "idle": idle,
            "content_witness": witness,
            "content_observation_supported": witness is not None,
            "resync_required": getattr(ctx, "resync_required", False),
            "renderer_completion_established": False,
        }

    def reload(self, ctx, args):
        if ctx.jobs.active():
            raise PainterError("busy", "Cannot reload Painter bridge while a job is active.")
        from PySide6.QtCore import QTimer
        import importlib
        import painter_mcp_host
        def installed_reload():
            root = getattr(painter_mcp_host, "_ui_root", None)
            painter_mcp_host.stop()
            importlib.reload(painter_mcp_host)
            if root is not None:
                painter_mcp_host._ui_root = root
            painter_mcp_host.reload_installed()
        QTimer.singleShot(200, installed_reload)
        ctx.reload_pending = True
        return {"reload_scheduled": True, "message": "Rediscover the new session after reload; all old references will be invalid."}

    def refresh(self, ctx, args):
        ref = args["target"]
        obj = ctx.refs.resolve(ref, refresh=True)
        if hasattr(obj, "get_name"):
            obj.get_name()
        return {**ref, "revision": ctx.revision}

    def capabilities(self, ctx, args):
        host_version = ctx.status()["host_version"]
        return {
            "host_version": host_version,
            "build_info": self.build_info(),
            "evidence_scope": "session_and_host_build",
            "evidence_records": list(self.evidence_records.values()),
            "operations": [
                {
                    "id": name,
                    "route": desc["route"],
                    "implementation_state": "implemented",
                    "runtime_state": "observed_success" if name in self.evidence else "unprobed",
                    "mutates": desc["mutates"],
                    "input_schema": desc["inputSchema"],
                    "host_compatibility": compatibility(host_version, name, desc),
                }
                for name, (desc, handler) in self.operations.items()
            ],
            "unresolved": path_warp_limits() + [
                {"id": "painter.layers.duplicate_instances", "state": "ui_adapter_required", "reason": "Official Python instantiation returns a linked native instance with its original source. Single instance conversion and groups whose instance sources are outside the group remain unresolved."},
                {"id": "painter.layers.move", "state": "ui_adapter_required", "reason": "painter_layer_move_into_group requires DPR 1 and unique destination name; relative move and cross-stack movement remain limited."},
                {"id": "painter.paint.extended", "state": "ui_adapter_required", "reason": "UI paint/calibration/skew/mask routes are bound to declared host_versions profiles and unprobed versions are rejected before native input."},
                {"id": "painter.iray.other_profiles", "state": "ui_adapter_required", "reason": "The render settings/completion/PNG-save adapter uses the declared UI profile. Other versions/locales and non-PNG formats remain unprobed."},
            ],
        }

    def dispatch(self, request):
        request_id = request.get("request_id")
        operation = request.get("operation")
        args = request.get("args", {})
        digest = request_digest(operation, args)
        ctx = self.ctx
        response = {"request_id": request_id, "status": "success", "warnings": [], "changes_applied": False}
        begun = False
        reserved = False
        is_mutating = False
        is_control = is_control_operation(operation)
        record_write = True
        try:
            if operation not in self.operations:
                raise PreconditionError("unsupported", "Unknown operation.")
            desc, handler = self.operations[operation]
            is_mutating = bool(desc["mutates"])
            mode, existing = self.ledger.begin(
                ctx.session_id, request_id, digest, operation,
                mutates=is_mutating, control=is_control,
                target=args.get("target") if isinstance(args, dict) else None,
                intent_id=request.get("intent_id"),
            )
            if mode == "replay":
                return existing
            if mode == "in_flight":
                existing["observed_revision"] = ctx.revision
                return existing
            reserved = True
            if request.get("deadline", 0) < time.time():
                raise PreconditionError("deadline_expired", "Request expired before host execution.")
            if getattr(ctx, "reload_pending", False) and is_mutating:
                raise PreconditionError("reload_pending", "A Painter bridge reload is pending; rediscover the new session before another mutation.")
            validate(desc["inputSchema"], args)
            # PNT-08: Single manifest source of truth for host version and OS profile restrictions.
            require_supported(ctx.status().get("host_version"), operation, desc)
            if is_mutating and not is_control and getattr(ctx, "resync_required", False):
                raise PreconditionError(
                    "resync_required",
                    "Document state became uncertain after a previous unknown outcome; call painter_status to resync before mutating.",
                )
            if not desc["busy_safe"]:
                ctx.sync_document()
                ctx.require_idle()
            if desc["requires_project"]:
                ctx.require_project()
            expected = args.get("expected_revision")
            if is_mutating and not is_control and expected is not None and expected != ctx.revision:
                raise PreconditionError("revision_conflict", "Document revision differs from expected_revision.")
            ctx.writing = is_mutating and not is_control
            ctx.write_revision = ctx.revision
            ctx.current_operation = operation
            ctx.request_deadline = request["deadline"]
            begun = True
            data = handler(ctx, args)
            explicit_changes = None
            effect_scope = None
            if isinstance(data, RawPayload):
                response["data"] = ctx.encode(data.value)
            elif isinstance(data, Envelope):
                encoded_fields = ctx.encode(data.fields)
                explicit_changes = encoded_fields.pop("changes_applied", None)
                effect_scope = encoded_fields.pop("effect_scope", None)
                for key, val in encoded_fields.items():
                    if key in ALLOWED_ENVELOPE_MERGE_KEYS:
                        response[key] = val
            elif (
                isinstance(data, dict)
                and data.get("status") in ENVELOPE_STATUSES
                and "request_id" not in data
                and "original_response" not in data
            ):
                encoded_env = ctx.encode(data)
                explicit_changes = encoded_env.pop("changes_applied", None)
                effect_scope = encoded_env.pop("effect_scope", None)
                for key, val in encoded_env.items():
                    if key in ALLOWED_ENVELOPE_MERGE_KEYS:
                        response[key] = val
            else:
                response["data"] = ctx.encode(data)
            response["request_id"] = request_id
            if is_control and operation == "painter_job_cancel":
                effect_scope = effect_scope or "job_control"
            changes, scope, should_bump, requires_resync = normalize_effect(
                is_mutating, response["status"], explicit_changes, effect_scope
            )
            response["changes_applied"] = changes
            response["effect_scope"] = scope
            if should_bump:
                ctx.bump()
                ctx._fingerprint = None
            if requires_resync:
                ctx.resync_required = True
            if changes is True or changes == "pending":
                ctx.refresh_ref_revisions(response)
            if response["status"] == "success":
                self.record_evidence(operation, evidence_kind="direct_call")
        except Exception as exc:
            if getattr(exc, "code", None) == "session_write_limit":
                record_write = False
            changed = begun and is_mutating and not is_control and getattr(exc, "changes_applied", None) is not False
            response.update({
                "request_id": request_id,
                "status": "partial_failure" if changed else "error",
                "changes_applied": "unknown" if changed else False,
                "effect_scope": "unknown" if changed else "none",
                "error": {"code": getattr(exc, "code", type(exc).__name__),
                          "message": str(exc), "data": getattr(exc, "data", None)},
            })
            if changed:
                ctx.bump()
                ctx._fingerprint = None
                ctx.resync_required = True
                response["recovery"] = {"message": "Read affected state before retrying; changes may remain."}
        finally:
            ctx.writing = False
            ctx.write_revision = None
            ctx.current_operation = None
        response["observed_revision"] = ctx.revision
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

    def error(self, request_id, code, message):
        return {"request_id": request_id, "status": "error", "error": {"code": code, "message": message},
                "changes_applied": False, "observed_revision": self.ctx.revision}
