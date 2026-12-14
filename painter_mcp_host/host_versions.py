"""Single authoritative host version compatibility manifest for Painter (PNT-08 / P06).

Capabilities reporting and Registry.dispatch pre-input rejection both read from
the same manifest so declared profiles and runtime enforcement never diverge.
"""

import os
from .errors import PreconditionError

# Handlers whose execution paths are bound to the observed Painter 12.1.5 UI profile
# even when their shared descriptor omits host_versions.
_HANDLER_PROFILES = {
    "painter_paint_stroke": ("12.1.5",),
    "painter_paint_status": ("12.1.5",),
    "painter_paint_settings": ("12.1.5",),
    "painter_paint_resource": ("12.1.5",),
    "painter_skew_status": ("12.1.5",),
    "painter_skew_settings": ("12.1.5",),
    "painter_skew_stroke": ("12.1.5",),
    "painter_stencil_input": ("12.1.5",),
    "painter_uv_frame": ("12.1.5",),
    "painter_uv_calibrate": ("12.1.5",),
    "painter_uv_navigate": ("12.1.5",),
    "painter_paint_raster": ("12.1.5",),
    "painter_paint_raster_history": ("12.1.5",),
    "painter_paint_raster_history_status": ("12.1.5",),
    "painter_uv_mask_calibrate": ("12.1.5",),
    "painter_layer_export": ("12.1.5",),
    "painter_layer_move_into_group": ("12.1.5",),
    "painter_layer_move_relative": ("12.1.5",),
    "painter_layer_cut_paste_above": ("12.1.5",),
    "painter_layer_group": ("12.1.5",),
    "painter_effect_move": ("12.1.5",),
    "painter_layer_flatten": ("12.1.5",),
    "painter_layer_drag_observe": ("12.1.5",),
    "painter_layer_ui_actions": ("12.1.5",),
    "painter_layer_ui_discover": ("12.1.5",),
    "painter_layer_context_menu": ("12.1.5",),
    "painter_ui_welcome_dismiss": ("12.1.5",),
    "painter_viewport_display_status": ("12.1.5",),
    "painter_viewport_display_set": ("12.1.5",),
    "painter_iray_status": ("12.1.5",),
    "painter_iray_settings": ("12.1.5",),
    "painter_iray_render": ("12.1.5",),
    "painter_history_status": ("12.1.5",),
    "painter_history_undo": ("12.1.5",),
    "painter_history_redo": ("12.1.5",),
    "painter_warp_grid_status": ("12.1.5",),
    "painter_warp_grid_settings": ("12.1.5",),
}

_OS_PROFILES = {
    "painter_uv_calibrate": ("nt",),
    "painter_uv_mask_calibrate": ("nt",),
    "painter_uv_frame": ("nt",),
    "painter_uv_navigate": ("nt",),
    "painter_layer_move_into_group": ("nt",),
    "painter_layer_move_relative": ("nt",),
    "painter_warp_grid_status": ("nt",),
    "painter_warp_grid_settings": ("nt",),
}


def version_requirement(name, descriptor=None):
    """Return tuple of supported Painter host versions from the unified manifest."""
    desc_versions = tuple((descriptor or {}).get("host_versions") or ())
    profile_versions = tuple(_HANDLER_PROFILES.get(name, ()))
    if desc_versions and profile_versions:
        # Intersect if both exist so neither widens the other silently.
        merged = tuple(v for v in desc_versions if v in profile_versions)
        return merged or desc_versions
    return desc_versions or profile_versions


def os_requirement(name):
    return tuple(_OS_PROFILES.get(name, ()))


def compatibility(host_version, name, descriptor=None, *, current_os=None):
    active_os = current_os or os.name
    versions = list(version_requirement(name, descriptor))
    required_os = list(os_requirement(name))
    if required_os and active_os not in required_os:
        return {
            "state": "unsupported_os_profile",
            "supported_versions": versions,
            "supported_os": required_os,
            "verified_support": False,
            "runtime_validation_required": True,
            "rejection_reason": f"unsupported_os_profile: running {active_os}, established for {required_os}",
        }
    if versions:
        matched = host_version in versions
        return {
            "state": "profile_version_match" if matched else "unsupported_host_version",
            "supported_versions": versions,
            "supported_os": required_os or None,
            "verified_support": False,
            "runtime_validation_required": True,
            "rejection_reason": None if matched else f"unsupported_host_version: running {host_version}, established for {versions}",
        }
    return {
        "state": "not_declared",
        "supported_versions": [],
        "supported_os": required_os or None,
        "verified_support": False,
        "runtime_validation_required": True,
        "note": "not_declared does not establish compatibility; verify on the target Painter build.",
    }


def require_supported(host_version, name, descriptor=None, *, current_os=None):
    """Enforce the unified compatibility manifest before any native side effect (PNT-08 / P06)."""
    compat = compatibility(host_version, name, descriptor, current_os=current_os)
    state = compat["state"]
    if state == "unsupported_os_profile":
        raise PreconditionError(
            "unsupported_os_profile",
            f"Operation '{name}' has no established UI profile for OS '{current_os or os.name}'.",
            {"operation": name, "os": current_os or os.name,
             "supported_os": compat["supported_os"], "supported_versions": compat["supported_versions"]},
        )
    if state == "unsupported_host_version":
        raise PreconditionError(
            "unsupported_host_version",
            f"Operation '{name}' has no established UI profile for Painter {host_version}.",
            {"operation": name, "host_version": host_version,
             "supported_versions": compat["supported_versions"]},
        )
    return compat


def ui_profile_preflight_key(*, app_build, os_name=None, qt_version=None, dpr=None,
                             viewport_size=None, foreground=None, occluded=None,
                             ui_mode=None, active_stack=None, modal_open=False,
                             profile_kind="observed_affine", target_part="content",
                             api_version=None):
    """Build explicit UI route preflight key separating API version and UI profile (P06)."""
    return {
        "ui_profile_version": app_build,
        "installed_api_version": api_version,
        "os": os_name or os.name,
        "qt_version": qt_version,
        "dpr": dpr,
        "viewport_size": list(viewport_size) if viewport_size is not None else None,
        "foreground": foreground,
        "occluded": occluded,
        "ui_mode": ui_mode,
        "active_stack": active_stack,
        "modal_open": bool(modal_open),
        "profile_kind": profile_kind,  # "observed_affine" | "fixed_505x914_F" — never interchangeable
        "target_part": target_part,    # "content" | "mask" — never interchangeable
    }


def path_warp_limits():
    """Distinguish documentation baseline from runtime support without claiming permanent app limits (P06)."""
    baseline = {"host_version": "12.2.0", "python_api_version": "0.3.5", "evidence_type": "documentation_baseline"}
    return [
        {
            "id": "painter.path.individual",
            "state": "documented_api_unavailable",
            "permanent_application_limit": False,
            "documentation_baseline": dict(baseline),
            "observed_ui_profile": "12.1.5",
            "reason": (
                "The inspected public Python API documentation (12.2.0 / Python API 0.3.5) does not document "
                "individual Path IDs, vertex access, or Path CRUD. Existing Path point input and owned stroke "
                "history use the observed 12.1.5 UI profile; this reflects current API documentation and probed "
                "profile scope rather than a permanent Painter limitation."
            ),
        },
        {
            "id": "painter.warp.control_points",
            "state": "documented_api_unavailable",
            "permanent_application_limit": False,
            "documentation_baseline": dict(baseline),
            "observed_ui_profile": "12.1.5",
            "reason": (
                "The inspected public WarpProjectionParams documentation (12.2.0 / Python API 0.3.5) covers "
                "filtering, wrapping, crop, depth/culling, and UV/3D transforms without control-point CRUD. "
                "Native grid controls remain bound to the 12.1.5 UI profile; this reflects current documented "
                "API coverage rather than a permanent Painter limitation."
            ),
        },
    ]
