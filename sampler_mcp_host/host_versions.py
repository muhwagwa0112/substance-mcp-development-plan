"""Centralized host version compatibility profiles for Sampler MCP Next."""

VERIFIED_6_0_4 = ("6.0.4", "6.0.4.0")
VERIFIED_6_1_0 = ("6.1.0", "6.1.0.0")
SUPPORTED_VERSIONS = VERIFIED_6_0_4 + VERIFIED_6_1_0

# Public create_project(name, path) from Home failed to produce an active saved SSA
# in both 6.0.4 and live-probed 6.1.0.0; keep refused before mutation.
UNSAFE_PUBLIC_CREATE_PROJECT_VERSIONS = SUPPORTED_VERSIONS

# Auto Tiling catalog insertion stalled the bridge in 6.0.4; keep guarded on 6.1.0.
UNSAFE_AUTO_TILING_INSERT_VERSIONS = SUPPORTED_VERSIONS

# QuickStart tab click via synthetic Qt events crashed 6.0.4; keep guarded unless separately proven.
UNSAFE_QUICKSTART_TAB_VERSIONS = SUPPORTED_VERSIONS

# Sampler 6.1.0.0 C++ SDK property getters (Asset.get_layers, Layer.position/name/type,
# etc.) pump Qt's event loop internally during read-only calls. Clearing the cached
# snapshot value on QTimer.singleShot(0) without fatally poisoning the active request
# preserves freshness across Qt turns while nested bridge requests/callbacks still
# expire outer scopes immediately.
QT_PUMPING_GETTER_VERSIONS = VERIFIED_6_1_0

# Per-subsystem supported versions (every 6.1.0.0 entry below was live-verified PASS;
# unverified or 6.1.0-changed UI routes remain honestly gated to 6.0.4).
LAYER_REMOVE_INVERTED_VERSIONS = VERIFIED_6_0_4
LAYER_REMOVE_DIRECT_VERSIONS = VERIFIED_6_1_0
LAYER_REMOVE_VERSIONS = LAYER_REMOVE_INVERTED_VERSIONS + LAYER_REMOVE_DIRECT_VERSIONS
TILING_VERSIONS = SUPPORTED_VERSIONS
CROP_VERSIONS = SUPPORTED_VERSIONS
CLONE_PATCH_VERSIONS = SUPPORTED_VERSIONS
# Live probe on 6.1.0.0 observed LayerDropArea drop bars not both visible/enabled under
# the 6.0.4 regular-layer policy; keep gated until adapted and reopen-verified on 6.1.0.0.
LAYER_MOVE_UI_VERSIONS = VERIFIED_6_0_4
# Custom Project wizard was not end-to-end live-verified on 6.1.0.0 (6.1.0.0 defaults to OpenPBR).
PROJECT_CREATION_UI_VERSIONS = VERIFIED_6_0_4
