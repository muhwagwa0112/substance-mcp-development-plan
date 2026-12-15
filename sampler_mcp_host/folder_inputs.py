"""Expand one explicitly selected photo directory into ordinary batch inputs."""
from copy import deepcopy
import os
from pathlib import Path

from substance_mcp_common.errors import PreconditionError


def expand(args):
    root = Path(args["directory"]).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise PreconditionError("photo_directory_required", "Select an existing absolute photo directory.")
    root = root.resolve()
    extensions = args.get("extensions", ["png", "jpg", "jpeg"])
    if not extensions or any(not isinstance(ext, str) or not ext.isascii()
                             or not ext.isalnum() for ext in extensions):
        raise PreconditionError("photo_extensions", "Supply filename extensions without dots or wildcards.")
    extensions = {"." + ext.lower() for ext in extensions}
    limit = args.get("max_items", 256)
    template = args.get("template", {})
    if set(template) & {"asset_name", "images", "textures", "save_path"}:
        raise PreconditionError("folder_template_source", "Photo paths and asset names are derived per file. Use the ordinary item workflow for per-item SSA saves.")
    if "name" in template.get("metadata", {}) or any("name" in export for export in template.get("exports", [])):
        raise PreconditionError("folder_template_name", "Omit metadata.name and export.name; each photo uses its unique filename stem.")
    photos = []
    with os.scandir(root) as entries:
        for count, entry in enumerate(entries, 1):
            if count > 8192:
                raise PreconditionError("photo_directory_limit", "The directory exceeds 8192 entries. Select a smaller folder; no partial batch was started.")
            path = Path(entry.path)
            if path.suffix.lower() not in extensions:
                continue
            if entry.is_symlink():
                raise PreconditionError("photo_symlink", "Matching symbolic links are not followed. Select the source photo directory explicitly.")
            if not entry.is_file(follow_symlinks=False):
                continue
            if path.resolve().parent != root:
                raise PreconditionError("photo_path_changed", "A photo resolves outside the selected directory.")
            photos.append(path)
            if len(photos) > limit:
                raise PreconditionError("photo_item_limit", "More photos matched than max_items. Narrow the folder or explicitly increase the limit; nothing was truncated or started.")
    photos.sort(key=lambda path: (path.name.casefold(), path.name))
    if not photos:
        raise PreconditionError("photo_directory_empty", "No regular photo files matched the selected extensions.")
    names = [path.stem for path in photos]
    if len({name.casefold() for name in names}) != len(names):
        raise PreconditionError("photo_name_collision", "Photo filename stems must be unique ignoring case, including across extensions.")
    return [{**deepcopy(template), "asset_name": path.stem, "images": [str(path)]} for path in photos]
