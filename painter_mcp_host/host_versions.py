"""Capability descriptions only; execution guards remain in their handlers."""

# These handlers enforce paint._viewport/paint_controls._version even though
# their shared descriptors do not declare a host_versions restriction.
_HANDLER_PROFILES = {
    "painter_paint_stroke": ("12.1.5",),
    "painter_paint_status": ("12.1.5",),
    "painter_paint_settings": ("12.1.5",),
}


def compatibility(host_version, name, descriptor):
    versions = list(descriptor.get("host_versions") or _HANDLER_PROFILES.get(name, ()))
    return {
        "state": ("profile_version_match" if host_version in versions else "unsupported_host_version")
                 if versions else "not_declared",
        "supported_versions": versions,
        "runtime_validation_required": True,
    }


def path_warp_limits():
    # Local installed public layerstack documentation and its API version.
    # This baseline is documentation evidence, not a running-host observation.
    baseline = {"host_version": "12.2.0", "python_api_version": "0.3.5"}
    return [
        {"id": "painter.path.individual", "state": "documented_api_unavailable",
         "documentation_baseline": dict(baseline),
         "reason": "The installed public Python API documents no individual Path IDs, vertex access or Path CRUD. Existing Path point input and owned stroke history use the observed 12.1.5 UI profile; they do not provide individual Path CRUD or establish 12.2.0 UI compatibility."},
        {"id": "painter.warp.control_points", "state": "documented_api_unavailable",
         "documentation_baseline": dict(baseline),
         "reason": "The installed public WarpProjectionParams documents filtering, wrapping, crop, depth/culling and UV/3D transforms, with no control point IDs, positions, tangents or CRUD. Projection parameters are already exposed through painter_fill_settings_set. Native grid division/linking/automatic tangent controls remain restricted to the observed 12.1.5 UI profile; they are not control point access or established 12.2.0 UI support."},
    ]
