from . import spec, STRING, OBJECT, REF

TOOLS = [
    spec("painter_status", "Read host/session/document state.", requires_project=False, busy_safe=True),
    spec("painter_capabilities", "List implemented routes and runtime evidence, including unresolved UI functions.", requires_project=False, busy_safe=True),
    spec("painter_types", "Describe current native enum and dataclass input models. Typed values use $enum/value or $type/fields.", {"module": STRING, "name": STRING}, requires_project=False, busy_safe=True),
    spec("painter_job_get", "Read a previously accepted asynchronous job.", {"job_id": STRING}, ["job_id"], requires_project=False, busy_safe=True),
    spec("painter_job_list", "List this session's jobs.", requires_project=False, busy_safe=True),
    spec("painter_job_cancel", "Request native cancellation; this does not undo changes.", {"job_id": STRING}, ["job_id"], mutates=True, requires_project=False, busy_safe=True),
    spec("painter_reference_refresh", "Refresh a surviving reference after a known document edit.", {"target": REF}, ["target"], busy_safe=True),
    spec("painter_request_get", "Recover a previously processed request response after a lost connection.", {"request_id": STRING}, ["request_id"], requires_project=False, busy_safe=True),
    spec("painter_events_read", "Read public host events since a sequence; texture cache updates provide content observation.", {"after": {"type": "integer", "minimum": 0}}, requires_project=False, busy_safe=True),
    spec("painter_bridge_reload", "Reload this plugin's installed modules while Painter stays open. Requires no active job; session references become invalid.", mutates=True, requires_project=False),
    spec("painter_diagnostics", "Read Python/Qt versions, loaded bridge module paths and bounded recent outcomes. Excludes tokens, request arguments and native document contents.",
         {"limit": {"type": "integer", "minimum": 1, "maximum": 100}}, requires_project=False, busy_safe=True),
    spec("painter_window_target", "Read this Painter process's own visible main-window HWND/PID and bounds for graphics capture. Accepts no caller window identifier.", requires_project=False, busy_safe=True),
]
