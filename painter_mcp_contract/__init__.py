"""Dependency-free schemas shared by the client and the Painter plugin."""

PROTOCOL_VERSION = 1
MAX_FRAME = 16 * 1024 * 1024


def spec(name, description, properties=None, required=(), *, mutates=False,
         requires_project=True, busy_safe=False, route="python", host_versions=()):
    properties = dict(properties or {})
    properties.setdefault("expected_revision", {"type": "integer", "minimum": 0,
        "description": "Reject a write if the document revision changed."})
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": list(required), "additionalProperties": False},
            "mutates": mutates, "requires_project": requires_project,
            "busy_safe": busy_safe, "route": route,
            "host_versions": list(host_versions)}


REF = {"type": "object", "description": "Opaque reference returned by this Painter session.",
       "properties": {**{key: {"type": "string"} for key in ("session", "document", "kind", "handle")},
                      "revision": {"type": "integer", "minimum": 0}},
       "required": ["session", "document", "kind", "handle", "revision"], "additionalProperties": False}
STRING = {"type": "string"}
OBJECT = {"type": "object"}
BOOL = {"type": "boolean"}


def tools():
    from . import core, project, layers, assets, output, ui, recipe, layer_ui, layer_drag, layer_group, iray, paint, history, warp, layer_export
    return [item for module in (core, project, layers, assets, output, ui, recipe, layer_ui, layer_drag, layer_group, iray, paint, history, warp, layer_export)
            for item in module.TOOLS]
