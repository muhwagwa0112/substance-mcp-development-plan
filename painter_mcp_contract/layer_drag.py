from . import REF, spec

TOOLS = [spec("painter_layer_drag_observe",
    "Observe a native layer drag gesture for one explicitly referenced UID within Painter's own layer view. "
    "start/read/stop returns captured MIME metadata and before/after native parent IDs. Does not synthesize a move or claim completion.",
    {"action": {"type": "string", "enum": ["start", "read", "stop"]}, "node": REF},
    ["action"], route="qt6", busy_safe=True)]
