from . import REF, spec

TOOLS = [
    spec("painter_history_status", "Read Painter's observed native history index, command labels and owned stroke references eligible for undo/redo.",
         {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, route="qt6", host_versions=("12.1.5", "12.2.1"), busy_safe=True),
    spec("painter_history_undo", "Undo one complete captured stroke macro created by this bridge, including path input with multiple native child commands. Requires its owned history reference and unchanged native command tree identities/index. Verifies restored target raster; for UDIM Content painting this is every declared tile of the composed stack channel, not isolated layer pixels. Returns a job. Rejects intervening history, changed tile identities and observed user input.",
         {"target": REF}, ["target"], mutates=True, route="qt6", host_versions=("12.1.5", "12.2.1")),
    spec("painter_history_redo", "Redo the complete captured bridge stroke macro after its guarded undo, with unchanged native command tree identities/index and restored raster evidence.",
         {"target": REF}, ["target"], mutates=True, route="qt6", host_versions=("12.1.5", "12.2.1")),
]
