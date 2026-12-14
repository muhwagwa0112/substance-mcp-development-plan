from . import spec, STRING, OBJECT, REF, BOOL

TOOLS = [
    spec("painter_project_create", "Create a project from an explicit mesh and typed native Settings; returns a job until editable.", {"mesh_path": STRING, "settings": OBJECT, "template_path": STRING, "mesh_maps": {"type": "array", "items": STRING}}, ["mesh_path"], mutates=True, requires_project=False),
    spec("painter_project_open", "Open an SPP in a closed session; await the returned job.", {"path": STRING}, ["path"], mutates=True, requires_project=False),
    spec("painter_project_close", "Close the project. Unsaved changes require discard_changes=true.", {"discard_changes": BOOL}, mutates=True),
    spec("painter_project_save", "Save/as/copy/template with explicit overwrite and native save mode, then verify the file. General save (kind omitted or 'save') rejects explicit path and requires kind='as' for initial unsaved projects; kind='template' requires texture_set.", {"path": STRING, "kind": {"enum": ["save", "as", "copy", "template"]}, "mode": STRING, "texture_set": REF, "overwrite": BOOL}, mutates=True),
    spec("painter_project_info", "Read UUID, path, version, mesh and scene bounds."),
    spec("painter_project_metadata", "Read/write project metadata in a named context. Omitting values or writing identical values performs a read/no-op with changes_applied=false without bumping document revision.", {"context": STRING, "values": OBJECT}, ["context"], mutates=True),
    spec("painter_mesh_reload", "Reload mesh with native MeshReloadingSettings and asynchronous completion.", {"mesh_path": STRING, "settings": OBJECT}, ["mesh_path"], mutates=True),
    spec("painter_texture_sets", "List texture sets, stacks, channels and UV tiles with session references."),
    spec("painter_texture_set_edit", "Edit a referenced texture set's name/description/resolution.", {"target": REF, "name": STRING, "description": STRING, "resolution": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2}}, ["target"], mutates=True),
    spec("painter_uv_tile_edit", "Edit/reset a referenced UV tile resolution, name or description.", {"target": REF, "name": STRING, "description": STRING, "resolution": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2}, "reset_resolution": BOOL}, ["target"], mutates=True),
    spec("painter_stack_activate", "Activate a referenced material stack.", {"target": REF}, ["target"], mutates=True),
    spec("painter_channel_edit", "Add, edit or remove a channel using current ChannelType/ChannelFormat member names.", {"target": REF, "action": {"enum": ["add", "edit", "remove"]}, "channel": STRING, "format": STRING, "label": STRING}, ["target", "action", "channel"], mutates=True),
    spec("painter_mesh_map", "Read/assign a native mesh map resource on a texture set. Omitting resource or assigning the current URL performs a read/no-op with changes_applied=false without bumping document revision.", {"target": REF, "usage": STRING, "resource": OBJECT}, ["target", "usage"], mutates=True),
]
