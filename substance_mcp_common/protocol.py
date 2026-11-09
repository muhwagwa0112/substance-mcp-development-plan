"""JSON-only operation contracts; importable without Adobe or MCP packages."""
from . import PROTOCOL_VERSION, MAX_FRAME

STRING = {"type": "string"}
BOOL = {"type": "boolean"}
OBJECT = {"type": "object"}
RESULT_SCHEMA = {"type": "object", "required": ["request_id", "status", "changes_applied"], "properties": {
    "request_id": STRING, "status": STRING,
    "changes_applied": {"oneOf": [BOOL, {"type": "string", "enum": ["pending", "unknown"]}]},
    "observed_revision": {"type": "integer", "minimum": 0}, "job_id": STRING,
    "data": {}, "warnings": {"type": "array"},
    "error": {"type": "object", "required": ["code", "message"],
              "properties": {"code": STRING, "message": STRING, "data": {}}},
    "recovery": OBJECT}}
REF = {"type": "object", "properties": {
    **{key: STRING for key in ("session", "document", "kind", "handle")},
    "revision": {"type": "integer", "minimum": 0}},
    "required": ["session", "document", "kind", "handle", "revision"], "additionalProperties": False}


def spec(name, description, properties=None, required=(), *, mutates=False,
         requires_project=True, busy_safe=False, route="python"):
    properties = dict(properties or {})
    properties.setdefault("expected_revision", {"type": "integer", "minimum": 0})
    return {"name": name, "description": description, "mutates": mutates,
            "requires_project": requires_project, "busy_safe": busy_safe, "route": route,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(required), "additionalProperties": False}}


def core_tools(product):
    def tool(suffix, description, properties=None, required=(), **kwargs):
        return spec(product + "_" + suffix, description, properties, required,
                    requires_project=False, busy_safe=True, **kwargs)
    return [
        tool("status", "Read actual host, session and document state."),
        tool("capabilities", "Read implemented routes, session observations and unresolved product features."),
        tool("job_get", "Read an accepted job until its real terminal result.", {"job_id": STRING}, ["job_id"]),
        tool("job_list", "Read this host session's jobs."),
        tool("job_cancel", "Request supported native cancellation; applied changes are not rolled back.", {"job_id": STRING}, ["job_id"], mutates=True),
        tool("reference_refresh", "Refresh a surviving object in this document after a known edit.", {"target": REF}, ["target"]),
        tool("request_get", "Recover an observed request without replaying a mutation.", {"request_id": STRING}, ["request_id"]),
        spec(product + "_bridge_reload", "Reload this product's fixed installed domain modules while idle. Keeps native documents open; all session references expire.",
             mutates=True, requires_project=False),
        tool("diagnostics", "Read bounded recent operation outcomes and loaded bridge module locations. Excludes tokens, request arguments and native document contents.",
             {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}),
        tool("window_target", "Read this host process's own visible main-window HWND/PID and bounds for window graphics capture. Accepts no caller window identifier."),
    ]
