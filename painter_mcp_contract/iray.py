from . import BOOL, STRING, spec

SETTINGS = {
    "min_samples": {"type": "integer", "minimum": 1, "maximum": 100000},
    "max_samples": {"type": "integer", "minimum": 1, "maximum": 100000},
    "max_time_seconds": {"type": "integer", "minimum": 0, "maximum": 86399},
    "width": {"type": "integer", "minimum": 256, "maximum": 16384},
    "height": {"type": "integer", "minimum": 256, "maximum": 16384},
    "override_resolution": BOOL,
}

TOOLS = [
    spec("painter_iray_status", "Read the observed Painter 12.1.5/12.2.1 Iray settings and native render status labels. "
         "An inactive mode does not imply completed rendering.", route="qt6", host_versions=("12.1.5", "12.2.1"), busy_safe=True),
    spec("painter_iray_settings", "Set observed Iray sample/time/resolution controls through their public Qt properties. "
         "Requires Visualisation mode; validates native ranges and readback. Currently the Korean 12.1.5/12.2.1 profile.",
         SETTINGS, mutates=True, route="qt6", host_versions=("12.1.5", "12.2.1")),
    spec("painter_iray_render", "Enter Iray mode, optionally apply render settings, wait for the native completed status "
         "with matching sample limit/resolution, and save the actual rendered PNG through Painter's save dialog. "
         "Returns a job; success requires a newly written decodable image. Restores prior mode/settings by default. "
         "Supports the observed Korean Painter 12.1.5/12.2.1 UI profile.",
         {"path": STRING, "overwrite": BOOL, "settings": {"type": "object", "properties": SETTINGS,
          "additionalProperties": False}, "timeout_seconds": {"type": "number", "minimum": 5, "maximum": 7200},
          "restore_ui": BOOL}, ["path"], mutates=True, route="qt6", host_versions=("12.1.5", "12.2.1")),
]
