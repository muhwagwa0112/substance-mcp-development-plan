"""Single authoritative host version compatibility manifest for Painter (PNT-08 / P06).

Capabilities reporting and Registry.dispatch pre-input rejection both read from
the same manifest so declared profiles and runtime enforcement never diverge.
"""

import os
from .errors import PreconditionError

# Handlers whose execution paths are bound to observed Painter UI profiles
# even when their shared descriptor omits host_versions.
_OBSERVED_UI_VERSIONS = ("12.1.5", "12.2.1")
_LEGACY_12_1_5_ONLY = ("12.1.5",)
_HANDLER_PROFILES = {
    "painter_paint_stroke": _OBSERVED_UI_VERSIONS,
    "painter_paint_status": _OBSERVED_UI_VERSIONS,
    "painter_paint_settings": _OBSERVED_UI_VERSIONS,
    "painter_paint_resource": _OBSERVED_UI_VERSIONS,
    "painter_skew_status": _OBSERVED_UI_VERSIONS,
    "painter_skew_settings": _OBSERVED_UI_VERSIONS,
    # Live 12.2.1 probe has not yet confirmed blendingMask pixel change on skew stroke.
    "painter_skew_stroke": _LEGACY_12_1_5_ONLY,
    "painter_stencil_input": _OBSERVED_UI_VERSIONS,
    # Fixed 505x914 landmark coordinates are measured only on 12.1.5.
    "painter_uv_frame": _LEGACY_12_1_5_ONLY,
    "painter_uv_calibrate": _OBSERVED_UI_VERSIONS,
    "painter_uv_navigate": _OBSERVED_UI_VERSIONS,
    "painter_paint_raster": _OBSERVED_UI_VERSIONS,
    # Native raster undo/redo has not yet completed a live 12.2.1 observation.
    "painter_paint_raster_history": _LEGACY_12_1_5_ONLY,
    "painter_paint_raster_history_status": _OBSERVED_UI_VERSIONS,
    # Live 12.2.1 probe observed uv_mask_settings_changed; keep gated until adapted.
    "painter_uv_mask_calibrate": _LEGACY_12_1_5_ONLY,
    "painter_layer_export": _OBSERVED_UI_VERSIONS,
    "painter_layer_move_into_group": _OBSERVED_UI_VERSIONS,
    "painter_layer_move_relative": _OBSERVED_UI_VERSIONS,
    "painter_layer_cut_paste_above": _OBSERVED_UI_VERSIONS,
    "painter_layer_group": _OBSERVED_UI_VERSIONS,
    "painter_effect_move": _OBSERVED_UI_VERSIONS,
    "painter_layer_flatten": _OBSERVED_UI_VERSIONS,
    "painter_layer_drag_observe": _OBSERVED_UI_VERSIONS,
    "painter_layer_ui_actions": _OBSERVED_UI_VERSIONS,
    "painter_layer_ui_discover": _OBSERVED_UI_VERSIONS,
    "painter_layer_context_menu": _OBSERVED_UI_VERSIONS,
    "painter_ui_welcome_dismiss": _OBSERVED_UI_VERSIONS,
    "painter_viewport_display_status": _OBSERVED_UI_VERSIONS,
    "painter_viewport_display_set": _OBSERVED_UI_VERSIONS,
    "painter_iray_status": _OBSERVED_UI_VERSIONS,
    "painter_iray_settings": _OBSERVED_UI_VERSIONS,
    "painter_iray_render": _OBSERVED_UI_VERSIONS,
    "painter_history_status": _OBSERVED_UI_VERSIONS,
    "painter_history_undo": _OBSERVED_UI_VERSIONS,
    "painter_history_redo": _OBSERVED_UI_VERSIONS,
    "painter_warp_grid_status": _OBSERVED_UI_VERSIONS,
    "painter_warp_grid_settings": _OBSERVED_UI_VERSIONS,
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
    """Distinguish installed API baseline from runtime support without claiming permanent app limits (P06)."""
    baseline = {"host_version": "12.2.1", "python_api_version": "0.3.8", "evidence_type": "installed_sdk_inspection"}
    return [
        {
            "id": "painter.path.individual",
            "state": "documented_api_unavailable",
            "permanent_application_limit": False,
            "documentation_baseline": dict(baseline),
            "observed_ui_profile": "12.1.5/12.2.1",
            "observed_ui_profiles": ["12.1.5", "12.2.1"],
            "reason": (
                "The inspected installed Python API (Painter 12.2.1 / substance_painter 0.3.8) does not expose "
                "individual Path IDs, vertex access, or Path CRUD. Existing Path point input and owned stroke "
                "history use observed 12.1.5/12.2.1 UI profiles; this reflects current API coverage and probed "
                "profile scope rather than a permanent Painter limitation."
            ),
        },
        {
            "id": "painter.warp.control_points",
            "state": "documented_api_unavailable",
            "permanent_application_limit": False,
            "documentation_baseline": dict(baseline),
            "observed_ui_profile": "12.1.5/12.2.1",
            "observed_ui_profiles": ["12.1.5", "12.2.1"],
            "reason": (
                "The inspected installed WarpProjectionParams dataclass (Painter 12.2.1 / substance_painter 0.3.8) "
                "covers filtering, wrapping, crop, depth/culling, and UV/3D transforms without control-point CRUD. "
                "Native grid controls are verified on the 12.1.5 and 12.2.1 UI profiles; this reflects current "
                "API coverage rather than a permanent Painter limitation."
            ),
        },
    ]
