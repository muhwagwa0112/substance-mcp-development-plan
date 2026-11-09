"""Bounded reading of shipped UI definitions, never instantiation or evaluation."""
from substance_mcp_common.errors import PreconditionError


ROOT = ":/qt/qml/Sampler/AlchGUI"
MODULES = ("Components", "Containers", "Create", "Panels", "Popups", "Project", "Settings",
           "Substance", "TextureTools", "Widgets", "FieldWidgets", "Viewport", "Utils")
SECTIONS = {
    "authoring": ("crop", "tiling", "clone", "paintmask", "paint_mask",
                  "patchtexturetool", "brushwidget", "brushtoolbar", "tweak.qml",
                  "renderableassetstweaker"),
    "export": ("export", "algbookpopup.qml", "algtakeoverdialog.qml", "algpopup.qml"),
    "layers": ("layer", "treepanel", "blendmode"),
    "channels": ("channel", "materialmodel", "converttoopenpbr", "applicationwidgets"),
    "viewport": ("viewport", "viewer2d", "view3d", "meshsettings", "lightsettings", "camerasettings",
                 "viewsettings", "materialsettings", "displacementsettings"),
    "main": ("main.qml",),
    "project": ("project", "quickstart", "newmaterial", "creatematerial", "assetcreation", "quickaction", "sidebutton"),
    "history": ("editmenu", "menubar", "filemenu"),
    "settings": ("viewsettings.qml", "meshsettings.qml", "lightsettings.qml", "materialsettings.qml", "displacementsettings.qml"),
}


def definitions(ctx, args):
    from PySide6.QtCore import QDir, QDirIterator, QFile, QIODevice
    section = args["section"]
    if section not in SECTIONS:
        raise PreconditionError("ui_definition_section", "Choose a fixed installed UI section.")
    if not QDir(ROOT).exists():
        raise PreconditionError("ui_definitions_unavailable", "The fixed shipped Sampler QML resource root is not exposed.", {"root": ROOT})
    paths, visited = [], 0
    # Main.qml imports these product modules. Probe only fixed resource roots;
    # there is no caller path, filesystem traversal, QML context or model read.
    roots = [ROOT] + [prefix + "/" + module for prefix in (":", ":/qml", ":/qt/qml") for module in MODULES]
    exposed_roots, scan_truncated = [], False
    for root in roots:
        if not QDir(root).exists():
            continue
        exposed_roots.append(root)
        iterator = QDirIterator(root, ["*.qml"], QDir.Filter.Files, QDirIterator.IteratorFlag.Subdirectories)
        while iterator.hasNext() and visited < 4096:
            path = iterator.next()
            visited += 1
            basename = path.rsplit("/", 1)[-1].casefold()
            if any(word in basename for word in SECTIONS[section]):
                paths.append(path)
        if iterator.hasNext():
            scan_truncated = True
            break
    paths = sorted(set(paths))
    limit, max_bytes = args.get("max_files", 4), args.get("max_bytes", 32768)
    file_offset = args.get("file_offset", 0)
    output = []
    for path in paths[file_offset:file_offset + limit]:
        item = {"resource": path}
        if not args.get("index_only", False):
            source = QFile(path)
            if not source.open(QIODevice.OpenModeFlag.ReadOnly):
                item.update(state="unreadable", reason=source.errorString())
            else:
                try:
                    size = source.size()
                    offset = args.get("offset", 0)
                    if not source.seek(offset):
                        raise PreconditionError("ui_definition_offset", "Cannot seek to the requested bounded source offset.")
                    raw = bytes(source.read(max_bytes))
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        item.update(state="compiled_or_non_utf8", bytes=size)
                    else:
                        if "\x00" in text:
                            item.update(state="compiled_or_binary", bytes=size)
                        else:
                            item.update(state="readable_source", text=text, bytes=size, offset=offset, truncated=size > offset + max_bytes)
                finally:
                    source.close()
        output.append(item)
    return {"section": section, "root": ROOT, "matches": len(paths), "files": output,
            "matching_resources": paths, "directory_scan_truncated": scan_truncated,
            "exposed_roots": exposed_roots, "scanned_files": visited,
            "resource_entries": {root: QDir(root).entryList()[:64] for root in (":/", ":/qml", ":/qt/qml", ROOT)},
            "file_offset": file_offset,
            "next_file_offset": file_offset + limit if file_offset + limit < len(paths) else None,
            "files_truncated": file_offset > 0 or len(paths) > limit, "source_executed": False,
            "ui_actions": False, "sampler_sdk_called": False}
