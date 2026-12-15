"""Painter entry to the shared visible desktop compositor capture."""


def capture(root, target, args):
    from substance_mcp_common.windows_capture import capture as capture_pixels
    return capture_pixels(root, target, args)
