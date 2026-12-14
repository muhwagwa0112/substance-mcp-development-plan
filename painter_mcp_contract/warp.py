"""Warp controls outside the public projection parameter dataclass."""
from . import BOOL, REF, spec

DIVISIONS = {"type": "integer", "minimum": 1, "maximum": 16}

TOOLS = [
    spec("painter_warp_grid_status", "Observe native Warp rows/columns (grid divisions), linking and automatic tangents for the exact selected Fill layer/effect UID. Returns a cancellable UI job that briefly opens/closes the owned menu to refresh current values; closed-menu values can be stale. Requires Windows Painter 12.1.5/12.2.1, Warp projection, Edition mode and actual Painter foreground before opening, retaining Painter or its exact owned menu foreground during the job; never requests activation. This operation changes UI focus/menu state and is marked mutating. These are observed UI controls, not a complete Warp snapshot; individual point IDs, positions and tangents are unavailable.",
         {"node": REF}, ["node"], mutates=True, route="qt6", host_versions=("12.1.5", "12.2.1")),
    spec("painter_warp_grid_settings", "Commit native Warp grid divisions and/or linking or automatic tangents for an already selected Fill layer/effect UID. Requires Windows Painter 12.1.5/12.2.1 and actual Painter foreground before opening, retaining Painter or its exact owned menu foreground during the job; never requests activation. Returns a cancellable job with actual control readback. Rows/columns must be enabled by Painter (modified vertices can disable them); no reset is performed. Linked unequal rows/columns are rejected. Settings and UI focus changes may remain after failure/cancellation. This does not edit or identify individual grid points.",
         {"node": REF, "rows": DIVISIONS, "columns": DIVISIONS, "linked": BOOL,
          "automatic_tangents": BOOL}, ["node"], mutates=True, route="qt6", host_versions=("12.1.5", "12.2.1")),
]
