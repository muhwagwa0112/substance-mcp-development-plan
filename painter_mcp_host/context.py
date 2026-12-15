import uuid
import collections
import dataclasses
import time
from substance_painter import application, event, project, textureset, layerstack
from . import codec
from .errors import PainterError, PreconditionError
from .jobs import Jobs


class Events:
    def __init__(self):
        self.callbacks = []

    def bind(self, event_type, callback):
        event.DISPATCHER.connect(event_type, callback)
        pair = (event_type, callback)
        self.callbacks.append(pair)
        def unbind():
            if pair in self.callbacks:
                event.DISPATCHER.disconnect(event_type, callback)
                self.callbacks.remove(pair)
        return unbind

    def close(self):
        for event_type, callback in list(self.callbacks):
            event.DISPATCHER.disconnect(event_type, callback)
        self.callbacks.clear()


class References:
    def __init__(self, context):
        self.context = context
        self.objects = {}
        self.keys = {}

    def clear(self):
        self.objects.clear()
        self.keys.clear()

    def put(self, obj, kind, key=None):
        key = (kind, str(key)) if key is not None else (kind, str(id(obj)))
        handle = self.keys.get(key)
        if not handle:
            handle = str(uuid.uuid4())
            self.keys[key] = handle
        self.objects[handle] = (kind, obj)
        return {"session": self.context.session_id, "document": self.context.document_id,
                "kind": kind, "handle": handle, "revision": self.context.revision}

    def resolve(self, ref, kind=None, refresh=False):
        if not isinstance(ref, dict) or ref.get("session") != self.context.session_id or ref.get("document") != self.context.document_id:
            raise PreconditionError("stale_reference", "Reference belongs to another document/session.")
        record = self.objects.get(ref.get("handle"))
        if record is None or (kind is not None and record[0] != kind) or ref.get("kind") != record[0]:
            raise PreconditionError("invalid_reference", "Unknown reference or wrong object kind.")
        if not refresh and self.context.writing and ref.get("revision") != self.context.write_revision:
            raise PreconditionError("revision_conflict", "Refresh the target after a document change.")
        return record[1]

    def remove(self, ref):
        handle = ref["handle"]
        self.objects.pop(handle, None)
        self.keys = {k: v for k, v in self.keys.items() if v != handle}


class Context:
    encode = staticmethod(codec.encode)
    decode = staticmethod(codec.decode)
    enum = staticmethod(codec.enum_value)

    def __init__(self, session_id):
        self.session_id = session_id
        self.document_id = "closed:" + str(uuid.uuid4())
        self.revision = 0
        self.writing = False
        self.write_revision = None
        self.current_operation = None
        self.reload_pending = False
        self.resync_required = False
        self.cleanup_errors = []
        self.runtime_cleanup = []
        self.events = Events()
        self.refs = References(self)
        self.jobs = Jobs(self)
        self._fingerprint = None
        self.registry = None
        self.sync_document()
        for event_type in (event.ProjectCreated, event.ProjectOpened, event.ProjectClosed):
            self.events.bind(event_type, self._document_event)
        self.event_history = collections.deque(maxlen=1000)
        self.event_sequence = 0
        self.events.bind(event.LayerStacksModelDataChanged, self._content_event)
        self.events.bind(event.TextureStateEvent, self._content_event)
        self.events.bind(event.CameraPropertiesChanged, self._content_event)
        for name in dir(event):
            cls = getattr(event, name)
            if name.startswith("_") or cls is event.Event or not isinstance(cls, type):
                continue
            if issubclass(cls, event.Event):
                self.events.bind(cls, self._record_event)

    def _content_event(self, _):
        self.bump()
        self._fingerprint = None

    def _record_event(self, native):
        self.event_sequence += 1
        values = {}
        for field in dataclasses.fields(native):
            try:
                values[field.name] = self.encode(getattr(native, field.name))
            except Exception:
                values[field.name] = {"native_type": type(getattr(native, field.name)).__name__}
        self.event_history.append({"sequence": self.event_sequence, "time": time.time(),
                                   "type": type(native).__name__, "data": values})

    def _document_event(self, _):
        self.reset_document(preserve_opening=isinstance(_, (event.ProjectCreated, event.ProjectOpened)))

    def reset_document(self, preserve_opening=False):
        self.jobs.invalidate(preserve_opening)
        self.refs.clear()
        self.document_id = (str(project.get_uuid()) if project.is_open() and project.is_in_edition_state() else "closed") + ":" + str(uuid.uuid4())
        self._fingerprint = None
        self.bump()

    def sync_document(self):
        if project.is_open() and project.is_in_edition_state() and not project.is_busy():
            uid = str(project.get_uuid())
            if not self.document_id.startswith(uid + ":"):
                self.reset_document(preserve_opening=True)
            # Detect UI edits for which Painter has no public content-change event.
            layers = []
            def collect(nodes):
                for node in nodes:
                    layers.append((node.uid(), node.get_name(), node.is_visible()))
                    if isinstance(node, layerstack.GroupLayerNode):
                        collect(node.sub_layers())
            sets = []
            for texture_set in textureset.all_texture_sets():
                sets.append((codec.texture_set_name(texture_set), str(texture_set.get_resolution())))
                for stack in texture_set.all_stacks():
                    sets.append((stack.name(), tuple(str(k) for k in stack.all_channels())))
                    collect(layerstack.get_root_layer_nodes(stack))
            fingerprint = str((sets, layers, project.needs_saving()))
            if self._fingerprint is not None and fingerprint != self._fingerprint:
                self.bump()
            self._fingerprint = fingerprint
            if not self.jobs.active():
                self.resync_required = False
        elif not project.is_open() and not project.is_busy():
            if not self.document_id.startswith("closed:"):
                self.reset_document()
            if not self.jobs.active():
                self.resync_required = False

    def bump(self):
        self.revision += 1

    def refresh_ref_revisions(self, value):
        if isinstance(value, dict):
            if "handle" in value and value.get("session") == self.session_id:
                value["revision"] = self.revision
            for item in value.values():
                self.refresh_ref_revisions(item)
        elif isinstance(value, list):
            for item in value:
                self.refresh_ref_revisions(item)

    def require_project(self):
        if not project.is_open() or not project.is_in_edition_state():
            raise PainterError("no_editable_project", "Open/create a project and await edition state.")

    def require_idle(self):
        if project.is_busy() or self.jobs.active():
            raise PainterError("busy", "Painter or a document job is busy.")

    def status(self):
        opened = project.is_open()
        editable = opened and project.is_in_edition_state()
        return {"host_version": application.version(), "session": self.session_id,
                "document": self.document_id, "revision": self.revision,
                "project_open": opened, "editable": editable, "busy": project.is_busy(),
                "name": project.name() if editable else None,
                "path": project.file_path() if editable else None,
                "dirty": project.needs_saving() if editable else None,
                "resync_required": self.resync_required,
                "jobs": [j.snapshot() for j in self.jobs.active()]}
