"""Isolated unit and mock-host audit remediation tests for Painter MCP (PNT-01..08, P01..P07)."""
import dataclasses
import enum
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import struct
import sys
import time
import types
import pytest

from substance_mcp_common.errors import PreconditionError as CommonPreconditionError
from substance_mcp_common.output_spec import normalize_output_spec
from substance_mcp_common.request_ledger import Envelope, extract_original_response
from substance_mcp_common.validation import audit_schema_keywords
from substance_mcp_common.workflow_store import WorkflowStore

from painter_mcp_contract import tools as contract_tools
from painter_mcp.server import build_catalog
from painter_mcp.workflows import (
    MaterialRecipeTemplate,
    PainterMaterialWorkflowConfig,
    resume_material_workflow,
    run_material_workflow,
)
from painter_mcp_host.errors import PainterError, PreconditionError
from painter_mcp_host import host_versions
from painter_mcp_host import obj_geometry
from painter_mcp_host.services import paint_raster, paint_quality


# ---------------------------------------------------------------------------
# Lightweight Mock Substance Painter + PySide6 Harness for Host Service Tests
# ---------------------------------------------------------------------------

class FakeSignal:
    def __init__(self):
        self._slots = []

    def connect(self, fn):
        self._slots.append(fn)

    def disconnect(self, fn):
        if fn in self._slots:
            self._slots.remove(fn)

    def emit(self, *args, **kwargs):
        for fn in list(self._slots):
            fn(*args, **kwargs)


class FakeQTimer:
    instances = []

    def __init__(self):
        self.timeout = FakeSignal()
        self.interval = 0
        self.single_shot = False
        self.running = False
        self.stopped_count = 0
        self.deleted = False
        FakeQTimer.instances.append(self)

    def setInterval(self, ms):
        self.interval = ms

    def setSingleShot(self, val):
        self.single_shot = bool(val)

    def start(self, ms=None):
        if ms is not None:
            self.interval = ms
        if not self.deleted:
            self.running = True

    def stop(self):
        self.running = False
        self.stopped_count += 1

    def deleteLater(self):
        self.running = False
        self.deleted = True

    def fire(self):
        """Simulate Qt firing the timer if it is still running and not deleted."""
        if not self.running or self.deleted:
            return False
        if self.single_shot:
            self.running = False
        self.timeout.emit()
        return True

    @classmethod
    def singleShot(cls, ms, fn):
        t = cls()
        t.setSingleShot(True)
        t.timeout.connect(fn)
        t.start(ms)
        return t


class FakeDispatcher:
    def __init__(self):
        self.listeners = {}

    def connect(self, event_type, cb):
        self.listeners.setdefault(event_type, []).append(cb)

    def disconnect(self, event_type, cb):
        if event_type in self.listeners and cb in self.listeners[event_type]:
            self.listeners[event_type].remove(cb)

    def emit(self, evt):
        for cb in list(self.listeners.get(type(evt), [])):
            cb(evt)


class FakeState:
    def __init__(self):
        self.host_version = "12.1.5"
        self.is_open = True
        self.editable = True
        self.busy = False
        self.uuid = "uuid-doc-A"
        self.name = "DocA"
        self.file_path = ""
        self.dirty = True
        self.last_mesh = ""
        self.save_calls = []
        self.open_calls = []
        self.create_calls = []
        self.reload_callbacks = []
        self.metadata_store = {}
        self.metadata_set_calls = 0
        self.mesh_map_store = {}
        self.mesh_map_set_calls = 0
        self.texture_sets = []
        self.active_stack = None
        self.export_textures_fn = None
        self.list_textures_fn = None
        self.export_mesh_fn = None
        self.js_eval_fn = None
        self.nodes_by_uid = {}


def _install_painter_stubs(monkeypatch):
    """Install self-contained fake PySide6, shiboken6, and substance_painter modules."""
    FakeQTimer.instances.clear()
    state = FakeState()

    # shiboken6 stub
    shiboken = types.ModuleType("shiboken6")
    shiboken.isValid = lambda obj: obj is not None

    # PySide6 stubs
    pyside = types.ModuleType("PySide6")
    qtcore = types.ModuleType("PySide6.QtCore")
    qtgui = types.ModuleType("PySide6.QtGui")
    qtwidgets = types.ModuleType("PySide6.QtWidgets")

    class _DummyQtObj:
        def __init__(self, *a, **kw):
            pass

    qtcore.QTimer = FakeQTimer
    qtcore.QObject = _DummyQtObj
    qtcore.Signal = lambda *a, **kw: FakeSignal()
    qtcore.Slot = lambda *a, **kw: (lambda fn: fn)
    qtcore.Qt = types.SimpleNamespace(
        ConnectionType=types.SimpleNamespace(QueuedConnection=1, DirectConnection=2),
        MouseButton=types.SimpleNamespace(NoButton=0, LeftButton=1),
        KeyboardModifier=types.SimpleNamespace(NoModifier=0),
        Key=types.SimpleNamespace(Key_V=86, Key_Return=13),
        FocusReason=types.SimpleNamespace(OtherFocusReason=7),
        ApplicationAttribute=types.SimpleNamespace(AA_DontUseNativeDialogs=1),
    )
    for name in ("QCoreApplication", "QThread", "QEvent", "QPointF", "QPoint", "QRect", "QRectF",
                 "QSize", "QSizeF", "QUrl", "QMetaMethod", "QMetaObject", "QAbstractItemModel",
                 "QModelIndex", "QBuffer", "QByteArray", "QIODevice", "QSaveFile", "QMimeData"):
        setattr(qtcore, name, _DummyQtObj)

    for name in ("QAction", "QColor", "QKeySequence", "QContextMenuEvent", "QMouseEvent",
                 "QTabletEvent", "QPointingDevice", "QInputDevice", "QKeyEvent", "QImage",
                 "QImageReader", "QCursor", "QGuiApplication", "QDrag", "QPixmap"):
        setattr(qtgui, name, _DummyQtObj)

    for name in ("QApplication", "QWidget", "QMenu", "QAbstractItemView", "QDialog", "QFileDialog",
                 "QLineEdit", "QProgressDialog", "QComboBox", "QAbstractButton", "QPushButton",
                 "QSpinBox", "QLabel", "QToolButton", "QCheckBox", "QUndoView", "QScrollArea"):
        setattr(qtwidgets, name, _DummyQtObj)

    pyside.QtCore = qtcore
    pyside.QtGui = qtgui
    pyside.QtWidgets = qtwidgets

    # substance_painter stubs
    sp = types.ModuleType("substance_painter")
    sp_app = types.ModuleType("substance_painter.application")
    sp_event = types.ModuleType("substance_painter.event")
    sp_project = types.ModuleType("substance_painter.project")
    sp_ts = types.ModuleType("substance_painter.textureset")
    sp_ls = types.ModuleType("substance_painter.layerstack")
    sp_res = types.ModuleType("substance_painter.resource")
    sp_ui = types.ModuleType("substance_painter.ui")
    sp_export = types.ModuleType("substance_painter.export")
    sp_display = types.ModuleType("substance_painter.display")
    sp_js = types.ModuleType("substance_painter.js")
    sp_baking = types.ModuleType("substance_painter.baking")
    sp_source = types.ModuleType("substance_painter.source")
    sp_levels = types.ModuleType("substance_painter.levels")
    sp_cm = types.ModuleType("substance_painter.colormanagement")
    sp_exc = types.ModuleType("substance_painter.exception")

    sp_app.version = lambda: state.host_version

    class BaseEvent:
        pass

    sp_event.Event = BaseEvent
    sp_event.DISPATCHER = FakeDispatcher()
    for ename in ("ProjectCreated", "ProjectOpened", "ProjectClosed", "ProjectAboutToClose",
                  "LayerStacksModelDataChanged", "TextureStateEvent", "CameraPropertiesChanged",
                  "ExportTexturesAboutToStart", "ExportTexturesEnded",
                  "BakingProcessAboutToStart", "BakingProcessProgress", "BakingProcessEnded"):
        cls = dataclasses.make_dataclass(ename, [], bases=(BaseEvent,))
        setattr(sp_event, ename, cls)

    class ProjectSaveMode(enum.Enum):
        Full = 0
        Incremental = 1

    class ReloadMeshStatus(enum.Enum):
        SUCCESS = 0
        ERROR = 1

    @dataclasses.dataclass
    class Settings:
        default_texture_resolution: int = 1024

    @dataclasses.dataclass
    class MeshReloadingSettings:
        preserve_strokes: bool = True

    class FakeMetadata:
        def __init__(self, context_name):
            self.context_name = context_name
            state.metadata_store.setdefault(context_name, {})

        def list(self):
            return list(state.metadata_store[self.context_name].keys())

        def get(self, key):
            return state.metadata_store[self.context_name][key]

        def set(self, key, value):
            state.metadata_set_calls += 1
            state.metadata_store[self.context_name][key] = value

    sp_project.ProjectSaveMode = ProjectSaveMode
    sp_project.ReloadMeshStatus = ReloadMeshStatus
    sp_project.Settings = Settings
    sp_project.MeshReloadingSettings = MeshReloadingSettings
    sp_project.Metadata = FakeMetadata
    sp_project.is_open = lambda: state.is_open
    sp_project.is_in_edition_state = lambda: state.editable
    sp_project.is_busy = lambda: state.busy
    sp_project.get_uuid = lambda: state.uuid
    sp_project.name = lambda: state.name
    sp_project.file_path = lambda: state.file_path
    sp_project.needs_saving = lambda: state.dirty
    sp_project.last_imported_mesh_path = lambda: state.last_mesh
    sp_project.last_saved_substance_painter_version = lambda: (12, 1, 5)
    sp_project.get_scene_bounding_box = lambda: types.SimpleNamespace(radius=10.0)
    sp_project.close = lambda: setattr(state, "is_open", False)
    sp_project.execute_when_not_busy = lambda fn: fn()

    def _do_save(mode):
        state.save_calls.append(("save", state.file_path, mode))

    def _do_save_as(path, mode):
        state.save_calls.append(("as", path, mode))

    def _do_save_copy(path, mode):
        state.save_calls.append(("copy", path, mode))

    def _do_save_template(path, ts_name):
        state.save_calls.append(("template", path, ts_name))

    def _do_open(path):
        state.open_calls.append(path)

    def _do_create(mesh_path, maps, template, settings):
        state.create_calls.append((mesh_path, maps, template, settings))

    def _do_reload(path, settings, cb):
        state.reload_callbacks.append((path, cb))

    sp_project.save = _do_save
    sp_project.save_as = _do_save_as
    sp_project.save_as_copy = _do_save_copy
    sp_project.save_as_template = _do_save_template
    sp_project.open = _do_open
    sp_project.create = _do_create
    sp_project.reload_mesh = _do_reload

    class MeshMapUsage(enum.Enum):
        Normal = 0
        AO = 1
        Curvature = 2

    class ChannelType(enum.Enum):
        BaseColor = 0
        Roughness = 1

    class ChannelFormat(enum.Enum):
        sRGB8 = 0
        L8 = 1
        RGB16 = 2

    @dataclasses.dataclass
    class Resolution:
        width: int
        height: int

    class FakeResourceID:
        def __init__(self, url):
            self._url = url

        @classmethod
        def from_url(cls, url):
            return cls(url)

        def url(self):
            return self._url

    class FakeStack:
        def __init__(self, stack_id="stack-1", name="", mat=None):
            self.stack_id = stack_id
            self._name = name
            self._mat = mat

        def name(self):
            return self._name

        def material(self):
            return self._mat

        def all_channels(self):
            return {}

    class FakeTextureSet:
        def __init__(self, material_id="mat-1", name="MatA"):
            self.material_id = material_id
            self._name = name
            self.original_name = name
            self.description = ""
            self._stack = FakeStack(stack_id=f"stack-{material_id}", name="", mat=self)

        def name(self):
            return self._name

        def get_resolution(self):
            return Resolution(1024, 1024)

        def all_mesh_names(self):
            return ["MeshA"]

        def all_stacks(self):
            return [self._stack]

        def has_uv_tiles(self):
            return False

        def all_uv_tiles(self):
            return []

        def get_mesh_map_resource(self, usage):
            return state.mesh_map_store.get((self.material_id, usage))

        def set_mesh_map_resource(self, usage, rid):
            state.mesh_map_set_calls += 1
            state.mesh_map_store[(self.material_id, usage)] = rid

    ts_default = FakeTextureSet()
    state.texture_sets = [ts_default]
    state.active_stack = ts_default._stack

    sp_ts.MeshMapUsage = MeshMapUsage
    sp_ts.ChannelType = ChannelType
    sp_ts.ChannelFormat = ChannelFormat
    sp_ts.Resolution = Resolution
    sp_ts.all_texture_sets = lambda: list(state.texture_sets)
    sp_ts.get_active_stack = lambda: state.active_stack
    sp_ts.set_active_stack = lambda s: setattr(state, "active_stack", s)

    class _BaseNode:
        def __init__(self, uid, name="Layer", parent=None, stack=None):
            self._uid = uid
            self._name = name
            self._parent = parent
            self._stack = stack or state.active_stack
            self._visible = True
            self._children = []

        def uid(self):
            return self._uid

        def get_name(self):
            return self._name

        def is_visible(self):
            return self._visible

        def get_parent(self):
            return self._parent

        def get_stack(self):
            return self._stack

        def sub_layers(self):
            return list(self._children)

        def content_effects(self):
            return []

        def has_mask(self):
            return False

        def mask_effects(self):
            return []

    class LayerNode(_BaseNode):
        pass

    class GroupLayerNode(LayerNode):
        pass

    class PaintLayerNode(LayerNode):
        pass

    class FillLayerNode(LayerNode):
        pass

    class InstanceLayerNode(LayerNode):
        pass

    class EffectNode(_BaseNode):
        pass

    class PaintEffectNode(EffectNode):
        pass

    class FillEffectNode(EffectNode):
        pass

    class GeneratorEffectNode(EffectNode):
        pass

    class FilterEffectNode(EffectNode):
        pass

    class ScopedModification:
        def __init__(self, name=""):
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sp_ls.LayerNode = LayerNode
    sp_ls.GroupLayerNode = GroupLayerNode
    sp_ls.PaintLayerNode = PaintLayerNode
    sp_ls.FillLayerNode = FillLayerNode
    sp_ls.InstanceLayerNode = InstanceLayerNode
    sp_ls.EffectNode = EffectNode
    sp_ls.PaintEffectNode = PaintEffectNode
    sp_ls.FillEffectNode = FillEffectNode
    sp_ls.GeneratorEffectNode = GeneratorEffectNode
    sp_ls.FilterEffectNode = FilterEffectNode
    sp_ls.ScopedModification = ScopedModification
    sp_ls.SelectionType = enum.Enum("SelectionType", ["Content", "Mask"])
    sp_ls.get_root_layer_nodes = lambda stack: [
        n for n in state.nodes_by_uid.values() if n.get_parent() is None
    ]
    sp_ls.get_node_by_uid = lambda uid: (
        state.nodes_by_uid[uid] if uid in state.nodes_by_uid else (_ for _ in ()).throw(ValueError(f"Unknown uid {uid}"))
    )
    sp_ls.get_selected_nodes = lambda stack: []
    sp_ls.set_selected_nodes = lambda nodes: None

    sp_res.ResourceID = FakeResourceID
    sp_res.Resource = types.SimpleNamespace(retrieve=lambda rid: rid)

    class UIMode(enum.Enum):
        Edition = 0
        Baking = 1
        Visualisation = 2

    sp_ui.UIMode = UIMode
    sp_ui.get_current_mode = lambda: UIMode.Edition
    sp_ui.show_main_window = lambda: None
    sp_ui.get_main_window = lambda: _DummyQtObj()

    class ExportStatus(enum.Enum):
        Success = 0
        Warning = 1
        Error = 2
        Cancelled = 3

    class MeshExportOption(enum.Enum):
        BaseMesh = 0
        TriangulatedMesh = 1

    sp_export.ExportStatus = ExportStatus
    sp_export.MeshExportOption = MeshExportOption
    sp_export.list_project_textures = lambda cfg: state.list_textures_fn(cfg) if state.list_textures_fn else {}
    sp_export.export_project_textures = lambda cfg: state.export_textures_fn(cfg)
    sp_export.export_mesh = lambda p, opt: state.export_mesh_fn(p, opt)
    sp_export.scene_is_triangulated = lambda: True
    sp_export.scene_has_tessellation = lambda: False

    sp_display.CameraProjectionType = enum.Enum("CameraProjectionType", ["Perspective", "Orthographic"])
    sp_display.ToneMappingFunction = enum.Enum("ToneMappingFunction", ["Linear", "ACES"])
    sp_display.Camera = _DummyQtObj
    sp_js.evaluate = lambda expr: state.js_eval_fn(expr) if state.js_eval_fn else {}
    sp_baking.BakingStatus = enum.Enum("BakingStatus", ["Success", "Cancel", "Error"])
    sp_source.SourceEditorMixin = type("SourceEditorMixin", (), {})
    sp_source.SourceMode = enum.Enum("SourceMode", ["Material", "Split"])
    sp_source.SourceReference = type("SourceReference", (), {})
    sp_source.SourceSubstance = type("SourceSubstance", (), {})
    sp_source.SourceUniformColor = type("SourceUniformColor", (), {})
    sp_source.SourceBitmap = type("SourceBitmap", (), {})
    sp_source.SourceFont = type("SourceFont", (), {})
    sp_source.SourceVectorial = type("SourceVectorial", (), {})
    sp_exc.ProjectError = type("ProjectError", (RuntimeError,), {})

    sp.application = sp_app
    sp.event = sp_event
    sp.project = sp_project
    sp.textureset = sp_ts
    sp.layerstack = sp_ls
    sp.resource = sp_res
    sp.ui = sp_ui
    sp.export = sp_export
    sp.display = sp_display
    sp.js = sp_js
    sp.baking = sp_baking
    sp.source = sp_source
    sp.levels = sp_levels
    sp.colormanagement = sp_cm
    sp.exception = sp_exc

    modules = {
        "shiboken6": shiboken,
        "PySide6": pyside,
        "PySide6.QtCore": qtcore,
        "PySide6.QtGui": qtgui,
        "PySide6.QtWidgets": qtwidgets,
        "substance_painter": sp,
        "substance_painter.application": sp_app,
        "substance_painter.event": sp_event,
        "substance_painter.project": sp_project,
        "substance_painter.textureset": sp_ts,
        "substance_painter.layerstack": sp_ls,
        "substance_painter.resource": sp_res,
        "substance_painter.ui": sp_ui,
        "substance_painter.export": sp_export,
        "substance_painter.display": sp_display,
        "substance_painter.js": sp_js,
        "substance_painter.baking": sp_baking,
        "substance_painter.source": sp_source,
        "substance_painter.levels": sp_levels,
        "substance_painter.colormanagement": sp_cm,
        "substance_painter.exception": sp_exc,
    }
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)

    # Clear cached painter_mcp_host modules that bind top-level substance_painter/PySide6 imports
    for mod_name in list(sys.modules):
        if mod_name in ("painter_mcp_host.context", "painter_mcp_host.codec", "painter_mcp_host.registry", "painter_mcp_host.services") or mod_name.startswith("painter_mcp_host.services."):
            if mod_name not in ("painter_mcp_host.services.paint_raster", "painter_mcp_host.services.paint_quality"):
                monkeypatch.delitem(sys.modules, mod_name, raising=False)

    return state, sp


@pytest.fixture
def painter_env(monkeypatch):
    state, sp = _install_painter_stubs(monkeypatch)
    from painter_mcp_host.context import Context
    from painter_mcp_host.registry import Registry
    ctx = Context("sess-painter-test")
    reg = Registry(ctx)
    return state, sp, ctx, reg


def _make_minimal_exr_half(path: Path, width=4, height=4):
    """Create a minimal valid scanline OpenEXR 2.0 file with HALF RGBA channels for header-only tests."""
    magic_ver = struct.pack("<II", 20000630, 2)  # version 2, scanline, no flags

    def attr(name: bytes, kind: bytes, val: bytes) -> bytes:
        return name + b"\0" + kind + b"\0" + struct.pack("<i", len(val)) + val

    chlist = bytearray()
    for cname in (b"A", b"B", b"G", b"R"):
        chlist += cname + b"\0" + struct.pack("<iB3sii", 1, 0, b"\0\0\0", 1, 1)  # pixel_type=1 -> HALF
    chlist += b"\0"

    header = bytearray(magic_ver)
    header += attr(b"channels", b"chlist", bytes(chlist))
    header += attr(b"compression", b"compression", b"\x00")  # NONE (1 scanline/chunk)
    header += attr(b"dataWindow", b"box2i", struct.pack("<4i", 0, 0, width - 1, height - 1))
    header += attr(b"displayWindow", b"box2i", struct.pack("<4i", 0, 0, width - 1, height - 1))
    header += attr(b"lineOrder", b"lineOrder", b"\x00")
    header += attr(b"pixelAspectRatio", b"float", struct.pack("<f", 1.0))
    header += attr(b"screenWindowCenter", b"v2f", struct.pack("<2f", 0.0, 0.0))
    header += attr(b"screenWindowWidth", b"float", struct.pack("<f", 1.0))
    header += b"\0"

    # Build offset table + scanline blocks
    chunk_count = height
    row_payload = b"\x00" * (width * 4 * 2)  # 4 HALF channels
    table_start = len(header)
    data_start = table_start + 8 * chunk_count
    offsets = []
    blocks = bytearray()
    for y in range(height):
        offsets.append(data_start + len(blocks))
        blocks += struct.pack("<2i", y, len(row_payload)) + row_payload
    offset_table = struct.pack("<" + str(chunk_count) + "Q", *offsets)
    path.write_bytes(bytes(header) + offset_table + bytes(blocks))
    return path


# ===========================================================================
# 0. Static Contract <-> Host Registration & Schema Audit
# ===========================================================================

def test_static_contract_handler_registration_parity(painter_env):
    state, sp, ctx, reg = painter_env
    service_names = (
        "project", "layers", "assets", "output", "ui", "recipe",
        "layer_ui", "layer_drag", "layer_group", "iray", "paint",
        "history", "warp", "layer_export",
    )
    for mod_name in service_names:
        mod = importlib.import_module("painter_mcp_host.services." + mod_name)
        mod.register(reg)

    host_specs = contract_tools()
    host_names = [t["name"] for t in host_specs]
    assert len(host_names) == 179
    assert len(set(host_names)) == 179
    assert set(reg.operations.keys()) == set(host_names)
    for name, (desc, handler) in reg.operations.items():
        assert callable(handler), f"Handler for {name} is not callable"
        assert audit_schema_keywords(desc["inputSchema"]) == []

    # External MCP server catalog adds exactly 3 external tools -> 182 total.
    catalog = build_catalog()
    assert len(catalog) == 182
    assert set(host_names).issubset(set(catalog.keys()))
    assert {"painter_exchange_write", "painter_exchange_import", "painter_window_capture"} == (
        set(catalog.keys()) - set(host_names)
    )

    # Capabilities tool list matches registered operations 1:1.
    caps = reg.capabilities(ctx, {})
    assert {op["id"] for op in caps["operations"]} == set(host_names)


# ===========================================================================
# 1. PNT-01: painter_project_save path rules, modes, and change evidence
# ===========================================================================

def test_pnt01_project_save_validation_and_modes(painter_env, tmp_path):
    state, sp, ctx, reg = painter_env
    proj_mod = importlib.import_module("painter_mcp_host.services.project")
    proj_mod.register(reg)

    file_a = tmp_path / "project_a.spp"
    file_b = tmp_path / "project_b.spp"
    file_c = tmp_path / "project_c.spp"
    file_tpl = tmp_path / "template.spt"
    file_a.write_bytes(b"SPP_A_V1")
    file_b.write_bytes(b"SPP_B_EXISTING")
    state.file_path = str(file_a)
    state.dirty = True

    def call(req_id, op, args):
        return reg.dispatch({"request_id": req_id, "operation": op, "args": args, "deadline": time.time() + 30})

    # 1. Omitted kind + explicit path=B -> rejected pre-input, 0 save calls!
    r1 = call("s1", "painter_project_save", {"path": str(file_b), "overwrite": True})
    assert r1["status"] == "error" and r1["error"]["code"] == "path_not_allowed"
    assert r1["changes_applied"] is False and len(state.save_calls) == 0

    # 2. kind="save" + explicit path=B -> rejected pre-input, 0 save calls!
    r2 = call("s2", "painter_project_save", {"kind": "save", "path": str(file_b), "overwrite": True})
    assert r2["status"] == "error" and r2["error"]["code"] == "path_not_allowed"
    assert len(state.save_calls) == 0

    # 3. Initial unsaved project with kind="save" -> guides to kind="as", 0 save calls!
    state.file_path = ""
    r3 = call("s3", "painter_project_save", {"kind": "save", "overwrite": True})
    assert r3["status"] == "error" and r3["error"]["code"] == "initial_save_requires_as"
    assert "kind='as'" in r3["error"]["message"] and len(state.save_calls) == 0
    state.file_path = str(file_a)

    # 4. kind="template" without texture_set -> rejected pre-input, 0 save calls!
    r4 = call("s4", "painter_project_save", {"kind": "template", "path": str(file_tpl)})
    assert r4["status"] == "error" and r4["error"]["code"] == "texture_set_required"
    assert len(state.save_calls) == 0

    # 5. Existing B with overwrite=False -> rejected pre-input, 0 save calls, B untouched!
    r5 = call("s5", "painter_project_save", {"kind": "as", "path": str(file_b), "overwrite": False})
    assert r5["status"] == "error" and r5["error"]["code"] == "file_exists"
    assert len(state.save_calls) == 0 and file_b.read_bytes() == b"SPP_B_EXISTING"

    # 6. kind="copy" to new C -> writes C and keeps active project path on A!
    def _save_copy(path, mode):
        state.save_calls.append(("copy", path, mode))
        Path(path).write_bytes(b"SPP_COPY_BYTES")
    sp.project.save_as_copy = _save_copy

    r6 = call("s6", "painter_project_save", {"kind": "copy", "path": str(file_c)})
    assert r6["status"] == "accepted"
    job6 = ctx.jobs.get(r6["job_id"])
    assert job6._save_timer.fire() is True
    snap6 = job6.snapshot()
    assert snap6["state"] == "succeeded"
    assert snap6["data"]["write_evidence"] == "created_new"
    assert snap6["data"]["target_path_matched"] is True
    assert snap6["data"]["source_project_preserved"] is True
    assert snap6["data"]["project_path"] == str(file_a)

    # 7. kind="as" overwriting existing B where native does NOT change file bytes/mtime -> unconfirmed!
    def _save_as_untouched(path, mode):
        state.save_calls.append(("as", path, mode))
        state.file_path = path
        state.dirty = False
    sp.project.save_as = _save_as_untouched

    r7 = call("s7", "painter_project_save", {"kind": "as", "path": str(file_b), "overwrite": True})
    job7 = ctx.jobs.get(r7["job_id"])
    job7._save_timer.fire()
    snap7 = job7.snapshot()
    assert snap7["state"] == "succeeded"
    assert snap7["data"]["write_evidence"] == "unconfirmed"
    assert snap7["data"]["changed"] is False
    assert snap7["data"]["project_path_switched"] is True

    # 8. kind="save" on clean project with untouched file -> separated into no_op (not hard error, not modified)!
    state.dirty = False
    def _save_noop(mode):
        state.save_calls.append(("save", state.file_path, mode))
    sp.project.save = _save_noop

    r8 = call("s8", "painter_project_save", {"kind": "save", "overwrite": True})
    job8 = ctx.jobs.get(r8["job_id"])
    job8._save_timer.fire()
    snap8 = job8.snapshot()
    assert snap8["state"] == "succeeded"
    assert snap8["data"]["write_evidence"] == "no_op"
    assert snap8["data"]["changed"] is False

    # 9. kind="save" on dirty project with actual byte modification -> modified!
    state.dirty = True
    def _save_modify(mode):
        state.save_calls.append(("save", state.file_path, mode))
        Path(state.file_path).write_bytes(b"SPP_B_MODIFIED_V2")
        state.dirty = False
    sp.project.save = _save_modify

    r9 = call("s9", "painter_project_save", {"kind": "save", "overwrite": True})
    job9 = ctx.jobs.get(r9["job_id"])
    job9._save_timer.fire()
    snap9 = job9.snapshot()
    assert snap9["state"] == "succeeded"
    assert snap9["data"]["write_evidence"] == "modified"
    assert snap9["data"]["changed"] is True

    # 10. Empty 0-byte destination fails save_output_missing!
    empty_d = tmp_path / "empty_d.spp"
    def _save_empty(path, mode):
        Path(path).write_bytes(b"")
        state.file_path = path
    sp.project.save_as = _save_empty
    r10 = call("s10", "painter_project_save", {"kind": "as", "path": str(empty_d)})
    job10 = ctx.jobs.get(r10["job_id"])
    job10._save_timer.fire()
    assert job10.snapshot()["state"] == "failed"
    assert job10.snapshot()["error"]["code"] == "save_output_missing"


# ===========================================================================
# 2. PNT-02: Job-owned timer cleanup & document ownership on save/open/create/reload
# ===========================================================================

def test_pnt02_late_save_open_create_and_mesh_reload_ownership(painter_env, tmp_path):
    state, sp, ctx, reg = painter_env
    proj_mod = importlib.import_module("painter_mcp_host.services.project")
    proj_mod.register(reg)

    file_a = tmp_path / "doc_a.spp"
    file_b = tmp_path / "doc_b.spp"
    mesh_a = tmp_path / "mesh_a.fbx"
    mesh_b = tmp_path / "mesh_b.fbx"
    for f in (file_a, file_b, mesh_a, mesh_b):
        f.write_bytes(b"DATA")

    # 1. Accept save on Doc A -> invalidate job (e.g. bridge stop / doc switch to B) ->
    #    job-owned timer is stopped & deleted; firing it invokes save 0 times!
    state.file_path = str(file_a)
    state.uuid = "uuid-A"
    r_save = reg.dispatch({"request_id": "p2-save-1", "operation": "painter_project_save",
                           "args": {"kind": "save", "overwrite": True}, "deadline": time.time() + 30})
    assert r_save["status"] == "accepted"
    save_job = ctx.jobs.get(r_save["job_id"])
    timer = save_job._save_timer
    assert timer.running is True

    # Simulate doc switch to B (invalidates jobs & resets document)
    state.uuid = "uuid-B"
    state.file_path = str(file_b)
    ctx.reset_document()
    assert save_job.state == "outcome_unknown"
    assert timer.running is False and timer.deleted is True and timer.stopped_count >= 1
    assert timer.fire() is False
    assert len(state.save_calls) == 0  # B was NEVER saved!

    # 2. Even if perform() callback were somehow invoked directly while doc switched underneath,
    #    re-verification blocks native save 0 times!
    state.uuid = "uuid-A"
    state.file_path = str(file_a)
    ctx.sync_document()
    r_save2 = reg.dispatch({"request_id": "p2-save-2", "operation": "painter_project_save",
                            "args": {"kind": "save", "overwrite": True}, "deadline": time.time() + 30})
    save_job2 = ctx.jobs.get(r_save2["job_id"])
    # Swap native project to B right before timer fires (without reset_document yet)
    state.uuid = "uuid-B"
    state.file_path = str(file_b)
    save_job2._save_timer.fire()
    assert save_job2.state == "failed"
    assert save_job2.error["code"] == "document_changed"
    assert len(state.save_calls) == 0

    # 3. painter_project_open: opening A must FAIL if Painter ends up editable on arbitrary document B!
    state.is_open = False
    state.editable = False
    ctx.reset_document()
    r_open = reg.dispatch({"request_id": "p2-open-1", "operation": "painter_project_open",
                           "args": {"path": str(file_a)}, "deadline": time.time() + 30})
    assert r_open["status"] == "accepted"
    open_job = ctx.jobs.get(r_open["job_id"])
    # Painter unexpectedly opens B instead of requested A!
    state.is_open = True
    state.editable = True
    state.uuid = "uuid-B"
    state.file_path = str(file_b)
    open_job._poll_timer.fire()
    assert open_job.state == "failed"
    assert open_job.error["code"] == "project_path_mismatch"

    # Now open A cleanly with equivalent non-canonical path representation -> succeeds!
    state.is_open = False
    state.editable = False
    ctx.reset_document()
    alt_a = str(tmp_path / "." / "doc_a.spp")
    r_open2 = reg.dispatch({"request_id": "p2-open-2", "operation": "painter_project_open",
                            "args": {"path": alt_a}, "deadline": time.time() + 30})
    open_job2 = ctx.jobs.get(r_open2["job_id"])
    state.is_open = True
    state.editable = True
    state.uuid = "uuid-A"
    state.file_path = str(file_a)
    open_job2._poll_timer.fire()
    assert open_job2.state == "succeeded"

    # 4. painter_project_create: must match requested mesh identifier!
    state.is_open = False
    state.editable = False
    ctx.reset_document()
    r_create = reg.dispatch({"request_id": "p2-create-1", "operation": "painter_project_create",
                             "args": {"mesh_path": str(mesh_a)}, "deadline": time.time() + 30})
    create_job = ctx.jobs.get(r_create["job_id"])
    state.is_open = True
    state.editable = True
    state.last_mesh = str(mesh_b)  # wrong mesh!
    create_job._poll_timer.fire()
    assert create_job.state == "failed"
    assert create_job.error["code"] == "project_mesh_mismatch"

    # 5. Late mesh_reload callback MUST NOT clear Document B's references!
    state.is_open = True
    state.editable = True
    state.uuid = "uuid-A"
    state.file_path = str(file_a)
    ctx.sync_document()
    r_reload = reg.dispatch({"request_id": "p2-reload-1", "operation": "painter_mesh_reload",
                             "args": {"mesh_path": str(mesh_a)}, "deadline": time.time() + 30})
    assert r_reload["status"] == "accepted"
    _, late_cb = state.reload_callbacks[-1]

    # Switch to Document B and register a reference on Document B
    state.uuid = "uuid-B"
    state.file_path = str(file_b)
    ctx.reset_document()
    ref_b = ctx.refs.put(state.texture_sets[0], "texture_set", "doc-B-ts")
    assert len(ctx.refs.objects) == 1

    # Late callback from Doc A's mesh reload arrives!
    late_cb(sp.project.ReloadMeshStatus.SUCCESS)
    # Document B's references MUST still exist untouched!
    assert len(ctx.refs.objects) == 1
    assert ctx.refs.resolve(ref_b, "texture_set") is state.texture_sets[0]


# ===========================================================================
# 3. PNT-03 / PNT-04 / PNT-05: Painter request_get, evidence timing, cancel
# ===========================================================================

def test_pnt03_pnt04_pnt05_registry_evidence_and_cancel(painter_env):
    state, sp, ctx, reg = painter_env
    from painter_mcp_contract import spec as make_spec

    call_count = 0

    def test_handler(c, a):
        nonlocal call_count
        call_count += 1
        mode = a["mode"]
        if mode == "ok":
            return {"ok": True}
        if mode == "accepted":
            job = c.jobs.create("async_op", operation="painter_test_op")
            job.start()
            return job.accepted({"started": True})
        if mode == "partial":
            return Envelope("partial_failure", changes_applied="unknown", error={"code": "p", "message": "partial"})
        if mode == "unknown":
            return Envelope("outcome_unknown", changes_applied="unknown", error={"code": "u", "message": "unknown"})
        if mode == "unsupported":
            return Envelope("unsupported", changes_applied=False, error={"code": "ns", "message": "unsupported"})
        if mode == "removed":
            return Envelope("removed_in_host", changes_applied=False, error={"code": "rm", "message": "removed"})
        return {}

    reg.add(make_spec("painter_test_op", "Test op", {"mode": {"type": "string"}}, ["mode"], mutates=True), test_handler)

    # PNT-03: All 6 statuses preserved under original_response without mutating outer lookup ID
    for mode, expected in [
        ("ok", "success"), ("accepted", "accepted"), ("partial", "partial_failure"),
        ("unknown", "outcome_unknown"), ("unsupported", "unsupported"), ("removed", "removed_in_host"),
    ]:
        # Reset resync flag if previous test set it
        ctx.resync_required = False
        if ctx.jobs.active():
            ctx.jobs.active()[0].finish("cancelled")
        orig = reg.dispatch({"request_id": f"orig-{mode}", "operation": "painter_test_op",
                             "args": {"mode": mode}, "deadline": time.time() + 30})
        assert orig["status"] == expected
        lk = reg.dispatch({"request_id": f"lookup-{mode}", "operation": "painter_request_get",
                           "args": {"request_id": f"orig-{mode}"}, "deadline": time.time() + 30})
        assert lk["request_id"] == f"lookup-{mode}"
        assert lk["status"] == "success" and lk["changes_applied"] is False
        extracted = extract_original_response(lk)
        assert extracted["request_id"] == f"orig-{mode}"
        assert extracted["status"] == expected
        assert lk["data"]["original_observed_revision"] == orig["observed_revision"]
    assert call_count == 6  # Lookups NEVER re-ran handler!

    # Unknown request ID returns request_not_observed
    unk = reg.dispatch({"request_id": "lookup-missing", "operation": "painter_request_get",
                        "args": {"request_id": "does-not-exist"}, "deadline": time.time() + 30})
    assert unk["status"] == "error" and unk["error"]["code"] == "request_not_observed"

    # PNT-04: Cleanup failure prevents evidence promotion even when operation_state=="succeeded"!
    if ctx.jobs.active():
        ctx.jobs.active()[0].finish("cancelled")
    job_fail_clean = ctx.jobs.create("paint_stroke", operation="painter_paint_stroke")
    job_fail_clean.start()
    job_fail_clean.add_cleanup(lambda: (_ for _ in ()).throw(RuntimeError("cleanup_boom")))
    job_fail_clean.succeed({"changed_pixels": 5})
    assert job_fail_clean.state == "failed"
    assert job_fail_clean.operation_state == "succeeded"
    assert job_fail_clean.error["code"] == "job_cleanup_failed"
    assert "painter_paint_stroke" not in reg.evidence  # MUST NOT be promoted!

    # Clean async succeed promotes operation into evidence + evidence_records
    job_ok = ctx.jobs.create("project_save", operation="painter_project_save")
    job_ok.start()
    job_ok.succeed({"saved": True})
    assert job_ok.state == "succeeded"
    assert "painter_project_save" in reg.evidence
    assert any(rec["operation"] == "painter_project_save" and rec["evidence_kind"] == "native_job"
               for rec in reg.evidence_records.values())

    # Static check: no premature ctx.registry.evidence.add(...) remains in async job services!
    services_dir = Path(__file__).resolve().parent.parent / "painter_mcp_host" / "services"
    for py_file in services_dir.glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        if py_file.name == "recipe.py":
            continue  # recipe uses record_evidence fallback only after synchronous step success
        assert "evidence.add(" not in text, f"Premature evidence.add still present in {py_file.name}"

    # PNT-05: can_cancel and idempotent cancelling
    cancel_calls = 0
    def _cancel():
        nonlocal cancel_calls
        cancel_calls += 1
        return True
    job_c = ctx.jobs.create("baking", cancel=_cancel, operation="painter_bake_start")
    job_c.start()
    assert job_c.can_cancel is True
    s1 = job_c.cancel()
    s2 = job_c.cancel()
    assert cancel_calls == 1 and s1["state"] == "cancelling" and s2["can_cancel"] is False
    job_c.finish("cancelled")
    assert job_c.can_cancel is False and job_c._cancel is None


# ===========================================================================
# 4. PNT-06: Output empty/mismatch rejection, freshness & header verification
# ===========================================================================

def test_pnt06_output_empty_mismatch_freshness_and_headers(painter_env, tmp_path):
    state, sp, ctx, reg = painter_env
    out_mod = importlib.import_module("painter_mcp_host.services.output")
    out_mod.register(reg)

    # 1. Empty expected output list rejected BEFORE native export is called!
    native_export_calls = 0
    state.list_textures_fn = lambda cfg: {}
    def _exp_never(cfg):
        nonlocal native_export_calls
        native_export_calls += 1
        return types.SimpleNamespace(status=sp.export.ExportStatus.Success, message="", textures={})
    state.export_textures_fn = _exp_never

    r_empty = reg.dispatch({"request_id": "o1", "operation": "painter_export_textures",
                            "args": {"config": {"exportPath": str(tmp_path)}, "async": False},
                            "deadline": time.time() + 30})
    assert r_empty["status"] == "error" and r_empty["error"]["code"] == "no_outputs"
    assert native_export_calls == 0

    # 2. Direct _export_outcome with both empty expected & empty reported -> no_outputs (never false success!)
    res_both_empty = out_mod._export_outcome({}, native_ok=True, expected=[], reported=[])
    assert res_both_empty["status"] == "partial_failure"
    assert res_both_empty["error"]["code"] == "no_outputs"

    # 3. Normal fresh PNG output -> fresh + file_existence_verified + header_verified + pixel_payload_verified=False
    p1 = tmp_path / "Mat_BaseColor.png"
    p2 = tmp_path / "Mat_Roughness.png"
    p_extra = tmp_path / "Mat_Unexpected.png"
    paint_raster.encode_png_canonical(p1, 4, 4, 4, "uint8", bytes([100, 150, 200, 255] * 16))
    paint_raster.encode_png_canonical(p2, 4, 4, 1, "uint16", struct.pack(">16H", *([30000] * 16)))

    before_absent = {str(p1): {"exists": False}, str(p2): {"exists": False}}
    res_ok = out_mod._export_outcome({}, native_ok=True, expected=[str(p1), str(p2)],
                                     reported=[str(p1), str(p2)], before=before_absent)
    assert res_ok.get("status") != "partial_failure"
    assert res_ok["exported_file_count"] == 2
    assert res_ok["verification"]["file_existence_verified"] is True
    assert res_ok["verification"]["header_verified"] is True
    assert res_ok["verification"]["pixel_payload_verified"] is False
    assert res_ok["verification"]["all_outputs_fresh"] is True
    assert res_ok["files"][0]["header"]["width"] == 4 and res_ok["files"][0]["header"]["bit_depth"] == 8
    assert res_ok["files"][1]["header"]["bit_depth"] == 16 and res_ok["files"][1]["header"]["channels"] == 1

    # 4. Native reports empty list -> explicit output_mismatch error!
    res_rep_empty = out_mod._export_outcome({}, native_ok=True, expected=[str(p1)], reported=[], before=before_absent)
    assert res_rep_empty["status"] == "partial_failure"
    assert res_rep_empty["error"]["code"] == "output_mismatch"

    # 5. Partial missing output -> output_files_missing, existing p1 NOT deleted!
    res_missing = out_mod._export_outcome({}, native_ok=True, expected=[str(p1), str(tmp_path / "missing.png")],
                                          reported=[str(p1)], before=before_absent)
    assert res_missing["status"] == "partial_failure"
    assert res_missing["error"]["code"] == "output_files_missing"
    assert p1.is_file()  # pre-existing file preserved!

    # 6. Extra unexpected output -> output_files_mismatch, existing files NOT deleted!
    paint_raster.encode_png_canonical(p_extra, 4, 4, 4, "uint8", bytes([0, 0, 0, 255] * 16))
    res_extra = out_mod._export_outcome({}, native_ok=True, expected=[str(p1)],
                                        reported=[str(p1), str(p_extra)], before=before_absent)
    assert res_extra["status"] == "partial_failure"
    assert res_extra["error"]["code"] == "output_files_mismatch"
    assert str(p_extra) in res_extra["data"]["unexpected_outputs"]
    assert p1.is_file() and p_extra.is_file()

    # 7. Overwrite existing untouched file -> classified unchanged_unconfirmed (NOT fresh!)
    before_existing = {str(p1): out_mod._file(p1, sha256=True)}
    res_untouched = out_mod._export_outcome({}, native_ok=True, expected=[str(p1)],
                                            reported=[str(p1)], before=before_existing, require_change=False)
    assert res_untouched["files"][0]["freshness"] == "unchanged_unconfirmed"
    assert res_untouched["unchanged_unconfirmed_outputs"] == [str(p1)]
    assert res_untouched["verification"]["all_outputs_fresh"] is False

    res_untouched_strict = out_mod._export_outcome({}, native_ok=True, expected=[str(p1)],
                                                   reported=[str(p1)], before=before_existing, require_change=True)
    assert res_untouched_strict["status"] == "partial_failure"
    assert res_untouched_strict["error"]["code"] == "output_write_unconfirmed"


# ===========================================================================
# 5. PNT-07: metadata & mesh_map read/no-op do NOT bump revision or kill refs
# ===========================================================================

def test_pnt07_metadata_and_mesh_map_read_noop_and_write(painter_env):
    state, sp, ctx, reg = painter_env
    proj_mod = importlib.import_module("painter_mcp_host.services.project")
    proj_mod.register(reg)

    state.metadata_store["author"] = {"artist": "alice"}
    ts = state.texture_sets[0]
    state.mesh_map_store[(ts.material_id, sp.textureset.MeshMapUsage.AO)] = sp.resource.ResourceID.from_url("project://ao_v1")

    def call(req_id, op, args):
        return reg.dispatch({"request_id": req_id, "operation": op, "args": args, "deadline": time.time() + 30})

    # Capture a session ref and baseline revision
    ts_res = call("r0", "painter_texture_sets", {})
    ts_ref = ts_res["data"]["texture_sets"][0]["ref"]
    rev0 = ctx.revision

    # 1. metadata read (no values) -> changes_applied=False, effect_scope="none", revision unchanged!
    m_read = call("r1", "painter_project_metadata", {"context": "author"})
    assert m_read["status"] == "success"
    assert m_read["changes_applied"] is False and m_read["effect_scope"] == "none"
    assert m_read["data"] == {"artist": "alice"}
    assert ctx.revision == rev0

    # 2. mesh_map read (no resource) -> changes_applied=False, effect_scope="none", revision unchanged!
    mm_read = call("r2", "painter_mesh_map", {"target": ts_ref, "usage": "AO"})
    assert mm_read["status"] == "success"
    assert mm_read["changes_applied"] is False and mm_read["effect_scope"] == "none"
    assert mm_read["data"] == {"resource": "project://ao_v1"}
    assert ctx.revision == rev0

    # 3. metadata writing identical value -> confirmed no-op (0 native sets, revision unchanged!)
    m_noop = call("r3", "painter_project_metadata", {"context": "author", "values": {"artist": "alice"}})
    assert m_noop["status"] == "success"
    assert m_noop["changes_applied"] is False and m_noop["effect_scope"] == "none"
    assert state.metadata_set_calls == 0 and ctx.revision == rev0

    # 4. mesh_map assigning identical URL -> confirmed no-op (0 native sets, revision unchanged!)
    mm_noop = call("r4", "painter_mesh_map", {"target": ts_ref, "usage": "AO", "resource": {"url": "project://ao_v1"}})
    assert mm_noop["status"] == "success"
    assert mm_noop["changes_applied"] is False and mm_noop["effect_scope"] == "none"
    assert state.mesh_map_set_calls == 0 and ctx.revision == rev0

    # 5. Early rejection (invalid resource object) -> error, changes_applied=False, revision unchanged!
    mm_bad = call("r5", "painter_mesh_map", {"target": ts_ref, "usage": "AO", "resource": {"url": ""}})
    assert mm_bad["status"] == "error" and mm_bad["changes_applied"] is False
    assert ctx.revision == rev0

    # 6. Surviving ref ts_ref is STILL valid for a real write!
    mm_write = call("r6", "painter_mesh_map", {"target": ts_ref, "usage": "AO", "resource": {"url": "project://ao_v2"}})
    assert mm_write["status"] == "success"
    assert mm_write["changes_applied"] is True and mm_write["effect_scope"] == "document"
    assert state.mesh_map_set_calls == 1
    assert ctx.revision == rev0 + 1

    # 7. Real metadata write bumps revision too
    m_write = call("r7", "painter_project_metadata", {"context": "author", "values": {"artist": "bob"}})
    assert m_write["status"] == "success"
    assert m_write["changes_applied"] is True and m_write["effect_scope"] == "document"
    assert state.metadata_set_calls == 1
    assert ctx.revision == rev0 + 2

    # 8. Old stale ts_ref (revision rev0) is now rejected on mutation!
    mm_stale = call("r8", "painter_mesh_map", {"target": ts_ref, "usage": "AO", "resource": {"url": "project://ao_v3"}})
    assert mm_stale["status"] == "error" and mm_stale["error"]["code"] == "revision_conflict"


# ===========================================================================
# 6. PNT-08 & P06: Host Version Manifest Single Source of Truth
# ===========================================================================

def test_pnt08_p06_host_version_manifest_and_preinput_rejection(painter_env):
    state, sp, ctx, reg = painter_env
    paint_mod = importlib.import_module("painter_mcp_host.services.paint")
    paint_mod.register(reg)

    # Track whether a paint handler was ever entered on unsupported version
    entered = []
    orig_desc, _ = reg.operations["painter_uv_calibrate"]
    reg.operations["painter_uv_calibrate"] = (orig_desc, lambda c, a: entered.append(1) or {})
    orig_mask_desc, _ = reg.operations["painter_uv_mask_calibrate"]
    reg.operations["painter_uv_mask_calibrate"] = (orig_mask_desc, lambda c, a: entered.append(1) or {})
    orig_stroke_desc, _ = reg.operations["painter_paint_stroke"]
    reg.operations["painter_paint_stroke"] = (orig_stroke_desc, lambda c, a: entered.append(1) or {})

    # 1. On 12.1.5 (nt): capabilities report profile_version_match (and verified_support=False)
    state.host_version = "12.1.5"
    caps_1215 = {op["id"]: op["host_compatibility"] for op in reg.capabilities(ctx, {})["operations"]}
    for op_id in ("painter_uv_calibrate", "painter_uv_mask_calibrate", "painter_paint_stroke",
                  "painter_paint_raster", "painter_paint_status"):
        assert caps_1215[op_id]["state"] == "profile_version_match"
        assert caps_1215[op_id]["verified_support"] is False

    # 1b. On 12.2.1 (nt): live-verified routes match; unverified/failing 12.1.5-only routes stay rejected!
    state.host_version = "12.2.1"
    caps_1221 = {op["id"]: op["host_compatibility"] for op in reg.capabilities(ctx, {})["operations"]}
    for op_id in ("painter_uv_calibrate", "painter_paint_stroke", "painter_paint_raster", "painter_paint_status"):
        assert caps_1221[op_id]["state"] == "profile_version_match"
        assert caps_1221[op_id]["supported_versions"] == ["12.1.5", "12.2.1"]
    for op_id in ("painter_uv_mask_calibrate", "painter_uv_frame", "painter_skew_stroke", "painter_paint_raster_history"):
        assert caps_1221[op_id]["state"] == "unsupported_host_version"
        assert caps_1221[op_id]["supported_versions"] == ["12.1.5"]
    r_mask_1221 = reg.dispatch({
        "request_id": "mask-1221", "operation": "painter_uv_mask_calibrate",
        "args": {"node": {"session": "s", "document": "d", "kind": "node", "handle": "h", "revision": 0},
                 "screen_points": [[10, 60], [100, 60], [10, 200], [100, 200]]},
        "deadline": time.time() + 30,
    })
    assert r_mask_1221["status"] == "error" and r_mask_1221["error"]["code"] == "unsupported_host_version"

    # 2. On unprobed versions (12.2.0 and 12.9.0): capabilities report unsupported_host_version AND dispatch rejects pre-input!
    for ver in ("12.2.0", "12.9.0"):
        state.host_version = ver
        caps = {op["id"]: op["host_compatibility"] for op in reg.capabilities(ctx, {})["operations"]}
        for op_id in ("painter_uv_calibrate", "painter_paint_stroke", "painter_paint_raster", "painter_paint_status"):
            assert caps[op_id]["state"] == "unsupported_host_version"
            assert caps[op_id]["supported_versions"] == ["12.1.5", "12.2.1"]
        for op_id in ("painter_uv_mask_calibrate", "painter_skew_stroke"):
            assert caps[op_id]["state"] == "unsupported_host_version"
            assert caps[op_id]["supported_versions"] == ["12.1.5"]

        # Pre-input rejection in Registry.dispatch -> 0 handler invocations!
        r_cal = reg.dispatch({
            "request_id": f"cal-{ver}", "operation": "painter_uv_calibrate",
            "args": {"screen_points": [[10, 60], [100, 60], [10, 200], [100, 200]]},
            "deadline": time.time() + 30,
        })
        assert r_cal["status"] == "error"
        assert r_cal["error"]["code"] == "unsupported_host_version"
        assert r_cal["changes_applied"] is False

        r_st = reg.dispatch({
            "request_id": f"pst-{ver}", "operation": "painter_paint_status",
            "args": {}, "deadline": time.time() + 30,
        })
        assert r_st["status"] == "error" and r_st["error"]["code"] == "unsupported_host_version"

    assert len(entered) == 0  # Handlers NEVER executed on unprobed versions!

    # 3. Non-Windows OS profile rejected cleanly
    compat_posix = host_versions.compatibility("12.1.5", "painter_uv_calibrate", current_os="posix")
    assert compat_posix["state"] == "unsupported_os_profile"
    with pytest.raises(PreconditionError) as exc_os:
        host_versions.require_supported("12.1.5", "painter_uv_calibrate", current_os="posix")
    assert exc_os.value.code == "unsupported_os_profile"

    # 4. not_declared does NOT claim verified compatibility
    compat_nd = host_versions.compatibility("12.2.1", "painter_project_info")
    assert compat_nd["state"] == "not_declared" and compat_nd["verified_support"] is False

    # 5. P06: path_warp_limits separates installed API baseline (12.2.1 / 0.3.8) and never claims permanent limit
    limits = host_versions.path_warp_limits()
    assert len(limits) == 2
    for lim in limits:
        assert lim["permanent_application_limit"] is False
        assert lim["documentation_baseline"]["host_version"] == "12.2.1"
        assert lim["documentation_baseline"]["python_api_version"] == "0.3.8"
        assert "12.2.1" in lim["observed_ui_profiles"]

    # 6. P06: preflight key separates installed API version from UI profile version & profile kinds
    pk = host_versions.ui_profile_preflight_key(
        app_build="12.1.5", api_version="0.3.5", dpr=1.0, viewport_size=(800, 600),
        foreground=True, occluded=False, ui_mode="Edition", active_stack="s1",
        profile_kind="observed_affine", target_part="mask",
    )
    assert pk["ui_profile_version"] == "12.1.5" and pk["installed_api_version"] == "0.3.5"
    assert pk["profile_kind"] == "observed_affine" and pk["target_part"] == "mask"


# ===========================================================================
# 7. P01: Mixed per-tile resolutions, memory budget preflight, missing tiles, cancel
# ===========================================================================

def test_p01_per_tile_resolutions_memory_budget_missing_and_cancel(tmp_path):
    # 1. Mixed 4K + 2K UDIM tiles accepted (no uniform 2048 cap!)
    mixed_specs = [
        paint_raster.RasterTileSpec(tile_id=1001, width=4096, height=4096, sample_type="uint8", channels=4, uv_tile=(0, 0)),
        paint_raster.RasterTileSpec(tile_id=1002, width=2048, height=2048, sample_type="uint8", channels=4, uv_tile=(1, 0)),
    ]
    plan = paint_raster.preflight_raster_memory_budget(mixed_specs, budget_bytes=200 * 1024 * 1024)
    assert plan["estimated_bytes"] <= 200 * 1024 * 1024
    assert plan["concurrent_tiles"] == 1  # Stepped down from 2 (240 MiB) to 1 tile (192 MiB) instead of downsampling!

    # 2. Single 8K RGBA16 tile (512 MiB raw -> 1.5 GiB whole-tile decode) exceeds 512 MiB budget BEFORE exporter!
    tile_8k = [paint_raster.RasterTileSpec(tile_id=1001, width=8192, height=8192, sample_type="uint16", channels=4)]
    exporter_called = 0
    def _never_export(target, specs, out_dir):
        nonlocal exporter_called
        exporter_called += 1
        return {}

    with pytest.raises(PreconditionError) as exc_mem:
        paint_raster.capture_tiles("target", tile_8k, tmp_path / "cap8k", exporter=_never_export)
    assert exc_mem.value.code == "raster_memory_budget_exceeded"
    assert exc_mem.value.data["downsample_forbidden"] is True
    assert exporter_called == 0  # Rejected BEFORE native input!

    # 3. Missing tile rejected (NEVER synthesizes blank 0 buffer!)
    specs_2 = [
        paint_raster.RasterTileSpec(tile_id=1001, width=4, height=4, sample_type="uint8", channels=4, uv_tile=(0, 0)),
        paint_raster.RasterTileSpec(tile_id=1002, width=2, height=2, sample_type="uint8", channels=4, uv_tile=(1, 0)),
    ]
    def _partial_exporter(target, specs, out_dir):
        p = out_dir / "tile.1001.png"
        paint_raster.encode_png_canonical(p, 4, 4, 4, "uint8", bytes([50, 60, 70, 255] * 16))
        return {1001: p}  # 1002 missing!

    with pytest.raises(PainterError) as exc_miss:
        paint_raster.capture_tiles("target", specs_2, tmp_path / "cap_miss", exporter=_partial_exporter)
    assert exc_miss.value.code == "missing_baseline_tile"

    # 4. Mixed-resolution capture succeeds and honors cancellation between tiles!
    def _mixed_small_exporter(target, specs, out_dir):
        p1 = out_dir / "tile.1001.png"
        p2 = out_dir / "tile.1002.png"
        paint_raster.encode_png_canonical(p1, 4, 4, 4, "uint8", bytes([10, 20, 30, 255] * 16))
        paint_raster.encode_png_canonical(p2, 2, 2, 4, "uint8", bytes([40, 50, 60, 255] * 4))
        return {1001: p1, 1002: p2}

    cap_ok = paint_raster.capture_tiles("target", specs_2, tmp_path / "cap_ok", exporter=_mixed_small_exporter)
    assert cap_ok.tiles[1001].width == 4 and cap_ok.tiles[1002].width == 2

    checks = [0]
    def _cancel_after_first():
        checks[0] += 1
        return checks[0] >= 3  # 1: before export, 2: before tile 1001, 3: before tile 1002
    with pytest.raises(PainterError) as exc_canc:
        paint_raster.capture_tiles("target", specs_2, tmp_path / "cap_canc",
                                   exporter=_mixed_small_exporter, cancel_check=_cancel_after_first)
    assert exc_canc.value.code == "raster_capture_cancelled"


# ===========================================================================
# 8. P02: Precision-preserving 16-bit 1-LSB, alpha=0 RGB, row padding & EXR
# ===========================================================================

def test_p02_precision_16bit_1lsb_alpha0_rgb_padding_and_exr(tmp_path):
    # 1. uint16 1000 -> 1001 (1-LSB difference!) preserved through PNG encode/decode + compare
    spec16 = paint_raster.RasterTileSpec(tile_id=1001, width=2, height=2, sample_type="uint16", channels=4, alpha="straight")
    px_before = struct.pack(">16H", 1000, 2000, 3000, 65535, 0, 0, 0, 65535, 0, 0, 0, 65535, 0, 0, 0, 65535)
    px_after = struct.pack(">16H", 1001, 2000, 3000, 65535, 0, 0, 0, 65535, 0, 0, 0, 65535, 0, 0, 0, 65535)
    p16_a = paint_raster.encode_png_canonical(tmp_path / "b16.png", 2, 2, 4, "uint16", px_before)
    p16_b = paint_raster.encode_png_canonical(tmp_path / "a16.png", 2, 2, 4, "uint16", px_after)
    buf16_a = paint_raster.open_pixel_reader(p16_a, spec16).read_buffer()
    buf16_b = paint_raster.open_pixel_reader(p16_b, spec16).read_buffer()

    diff16 = paint_raster.compare_canonical_samples(buf16_a, buf16_b)
    assert diff16["identical"] is False
    assert diff16["changed_pixels"] == 1
    assert diff16["first_diff"]["before"] == [1000, 2000, 3000, 65535]
    assert diff16["first_diff"]["after"] == [1001, 2000, 3000, 65535]
    assert diff16["precision_preserved"] is True

    # 2. Straight-alpha alpha=0 RGB difference (10,20,30,0) vs (11,20,30,0) preserved (NO premultiply!)
    spec8 = paint_raster.RasterTileSpec(tile_id=1001, width=2, height=2, sample_type="uint8", channels=4, alpha="straight")
    rgba_before = bytes([10, 20, 30, 0,  0, 0, 0, 255,  0, 0, 0, 255,  0, 0, 0, 255])
    rgba_after = bytes([11, 20, 30, 0,  0, 0, 0, 255,  0, 0, 0, 255,  0, 0, 0, 255])
    p8_a = paint_raster.encode_png_canonical(tmp_path / "b8_a0.png", 2, 2, 4, "uint8", rgba_before)
    p8_b = paint_raster.encode_png_canonical(tmp_path / "a8_a0.png", 2, 2, 4, "uint8", rgba_after)
    buf8_a = paint_raster.open_pixel_reader(p8_a, spec8).read_buffer()
    buf8_b = paint_raster.open_pixel_reader(p8_b, spec8).read_buffer()

    diff_a0 = paint_raster.compare_canonical_samples(buf8_a, buf8_b)
    assert diff_a0["identical"] is False and diff_a0["changed_pixels"] == 1
    assert diff_a0["first_diff"]["before"] == [10, 20, 30, 0]
    assert diff_a0["first_diff"]["after"] == [11, 20, 30, 0]

    # 3. Row padding excluded from canonical bytes and canonical_sha256
    tight = paint_raster.make_canonical_buffer(spec8, rgba_before)
    # Add 4 garbage padding bytes at the end of each 8-byte row (stride=12)
    padded_raw = rgba_before[:8] + b"\xDE\xAD\xBE\xEF" + rgba_before[8:] + b"\xCA\xFE\xBA\xBE"
    padded = paint_raster.make_canonical_buffer(spec8, padded_raw, stride_bytes=12)
    assert tight.canonical_sha256 == padded.canonical_sha256
    assert paint_raster.compare_canonical_samples(tight, padded)["identical"] is True

    # 4. EXR HALF/FLOAT file -> header verified, pixel_payload_verified=False, raises pixel_precision_reader_unavailable!
    exr_path = _make_minimal_exr_half(tmp_path / "height.exr", width=4, height=4)
    spec_f16 = paint_raster.RasterTileSpec(tile_id=1001, width=4, height=4, sample_type="float16", channels=4, alpha="straight")
    with pytest.raises(PainterError) as exc_exr:
        paint_raster.open_pixel_reader(exr_path, spec_f16)
    assert exc_exr.value.code == "pixel_precision_reader_unavailable"
    assert exc_exr.value.data["header_verified"] is True
    assert exc_exr.value.data["pixel_payload_verified"] is False


# ===========================================================================
# 9. P03: StrokeQualityContract & evaluate_stroke_quality
# ===========================================================================

def _solid_buf(tile_id, w, h, rgba, overrides=None):
    spec = paint_raster.RasterTileSpec(tile_id=tile_id, width=w, height=h, sample_type="uint8", channels=4, alpha="straight")
    data = bytearray(bytes(rgba) * (w * h))
    if overrides:
        for (x, y), val in overrides.items():
            off = (y * w + x) * 4
            data[off:off + 4] = bytes(val)
    return paint_raster.make_canonical_buffer(spec, bytes(data))


def test_p03_stroke_quality_contract_and_counterexamples():
    # Setup 4x4 tile 1001 + 4x4 tile 1002
    base_1001 = _solid_buf(1001, 4, 4, (10, 10, 10, 255))
    base_1002 = _solid_buf(1002, 4, 4, (10, 10, 10, 255))
    D = {(1, 1), (2, 1), (1, 2), (2, 2)}
    A = {(x, y) for y in range(4) for x in range(4) if (x, y) != (0, 0)}
    P = {(0, 0)}

    contract = paint_quality.StrokeQualityContract(
        channel_usages=("roughness",),
        protected_channels=("baseColor",),
        desired_region={1001: D},
        allowed_region={1001: A},
        protected_region={1001: P},
        min_goal_coverage=1.0,
        max_leakage=0,
        channel_goals={"roughness": {"expected": (200, 200, 200, 255), "tolerance": 5}},
        allow_noop=True,
    )

    # 1. Exact goal satisfied inside D, zero leakage, protected channel untouched -> goal_satisfied!
    after_good = _solid_buf(1001, 4, 4, (10, 10, 10, 255), {pt: (200, 200, 200, 255) for pt in D})
    res_good = paint_quality.evaluate_stroke_quality(
        {"roughness": {1001: base_1001, 1002: base_1002}, "baseColor": {1001: base_1001}},
        {"roughness": {1001: after_good, 1002: base_1002}, "baseColor": {1001: base_1001}},
        contract,
    )
    assert res_good["status"] == "goal_satisfied" and res_good["passed"] is True
    assert res_good["goal_coverage"] == 1.0 and res_good["leakage"] == 0
    assert res_good["brush_footprint_verified"] is False

    # 2. Only another tile (1002) changed -> leakage > 0 -> stroke_quality_mismatch!
    after_other_tile = _solid_buf(1002, 4, 4, (10, 10, 10, 255), {(1, 1): (200, 200, 200, 255)})
    res_tile_leak = paint_quality.evaluate_stroke_quality(
        {"roughness": {1001: base_1001, 1002: base_1002}, "baseColor": {1001: base_1001}},
        {"roughness": {1001: base_1001, 1002: after_other_tile}, "baseColor": {1001: base_1001}},
        contract,
    )
    assert res_tile_leak["status"] == "stroke_quality_mismatch" and res_tile_leak["passed"] is False
    assert res_tile_leak["leakage"] == 1

    # 3. Thin 1-pixel leakage into protected region P (0, 0) -> stroke_quality_mismatch!
    after_leak_p = _solid_buf(1001, 4, 4, (10, 10, 10, 255), {**{pt: (200, 200, 200, 255) for pt in D}, (0, 0): (200, 200, 200, 255)})
    res_leak_p = paint_quality.evaluate_stroke_quality(
        {"roughness": {1001: base_1001}, "baseColor": {1001: base_1001}},
        {"roughness": {1001: after_leak_p}, "baseColor": {1001: base_1001}},
        contract,
    )
    assert res_leak_p["status"] == "stroke_quality_mismatch" and res_leak_p["leakage"] == 1

    # 4. Roughness requested, protected channel baseColor changed by 1 pixel -> stroke_quality_mismatch!
    base_color_dirty = _solid_buf(1001, 4, 4, (10, 10, 10, 255), {(2, 2): (11, 10, 10, 255)})
    res_pch_leak = paint_quality.evaluate_stroke_quality(
        {"roughness": {1001: base_1001}, "baseColor": {1001: base_1001}},
        {"roughness": {1001: after_good}, "baseColor": {1001: base_color_dirty}},
        contract,
    )
    assert res_pch_leak["status"] == "stroke_quality_mismatch"
    assert res_pch_leak["protected_channel_changes"]["baseColor"] == 1

    # 5. Missing protected channel raises protected_channel_unobserved!
    with pytest.raises(PreconditionError) as exc_pch:
        paint_quality.evaluate_stroke_quality({"roughness": {1001: base_1001}}, {"roughness": {1001: after_good}}, contract)
    assert exc_pch.value.code == "protected_channel_unobserved"

    # 6. 100% of D changed to WRONG color -> changed_pixels == 4, goal_coverage == 0.0 -> stroke_quality_mismatch!
    after_wrong_color = _solid_buf(1001, 4, 4, (10, 10, 10, 255), {pt: (50, 50, 50, 255) for pt in D})
    res_wrong = paint_quality.evaluate_stroke_quality(
        {"roughness": {1001: base_1001}, "baseColor": {1001: base_1001}},
        {"roughness": {1001: after_wrong_color}, "baseColor": {1001: base_1001}},
        contract,
    )
    assert res_wrong["changed_pixels"] == 4 and res_wrong["goal_coverage"] == 0.0
    assert res_wrong["status"] == "stroke_quality_mismatch" and res_wrong["passed"] is False

    # 7. Already satisfied before & after, 0 pixels changed, allow_noop=True -> no_op_validated!
    res_noop = paint_quality.evaluate_stroke_quality(
        {"roughness": {1001: after_good}, "baseColor": {1001: base_1001}},
        {"roughness": {1001: after_good}, "baseColor": {1001: base_1001}},
        contract,
    )
    assert res_noop["status"] == "no_op_validated" and res_noop["passed"] is True and res_noop["no_op_validated"] is True

    # 8. 0 pixels changed when NOT already satisfied -> FAILS even with allow_noop=True!
    res_empty_fail = paint_quality.evaluate_stroke_quality(
        {"roughness": {1001: base_1001}, "baseColor": {1001: base_1001}},
        {"roughness": {1001: base_1001}, "baseColor": {1001: base_1001}},
        contract,
    )
    assert res_empty_fail["passed"] is False and res_empty_fail["no_op_validated"] is False

    # 9. Invalid contract where D overflows A -> PreconditionError
    bad_contract = paint_quality.StrokeQualityContract(
        channel_usages=("roughness",), desired_region={1001: {(0, 0)}}, allowed_region={1001: {(1, 1)}},
    )
    with pytest.raises(PreconditionError) as exc_bad:
        paint_quality.evaluate_stroke_quality({"roughness": {1001: base_1001}}, {"roughness": {1001: base_1001}}, bad_contract)
    assert exc_bad.value.code == "stroke_contract_invalid"


# ===========================================================================
# 10. P04: MeshGeometryIndex BVH (100k tris + 20 pts), seams, islands, cancel
# ===========================================================================

def _make_grid_mesh(nx: int, ny: int, material="Mat") -> obj_geometry.Mesh:
    """Build a triangulated nx*ny grid mesh directly (2*nx*ny triangles)."""
    tris = []
    face_idx = 0
    for iy in range(ny):
        v0 = iy / ny
        v1 = (iy + 1) / ny
        for ix in range(nx):
            u0 = ix / nx
            u1 = (ix + 1) / nx
            p00 = (u0, v0, 0.0)
            p10 = (u1, v0, 0.0)
            p11 = (u1, v1, 0.0)
            p01 = (u0, v1, 0.0)
            tris.append(obj_geometry.Triangle((p00, p10, p11), ((u0, v0), (u1, v0), (u1, v1)), material, face_idx, 0))
            tris.append(obj_geometry.Triangle((p00, p11, p01), ((u0, v0), (u1, v1), (u0, v1)), material, face_idx, 1))
            face_idx += 1
    return obj_geometry.Mesh(tuple(tris), ((0.0, 0.0, 0.0), (1.0, 1.0, 0.0)))


def test_p04_bvh_100k_triangles_cache_binding_and_path_splitting():
    # 1. 224x224 grid = 100,352 triangles + 20 queries (exceeds old naive 2,000,000 cap!)
    dense_mesh = _make_grid_mesh(224, 224, material="Hero")
    assert len(dense_mesh.triangles) == 100_352
    assert len(dense_mesh.triangles) * 20 > 2_000_000

    idx = obj_geometry.MeshGeometryIndex(
        dense_mesh, mesh_digest="sha-v1", document="doc-1", stack="stack-1", topology_key=("Hero", None, 1.0),
    )
    assert idx.matches_binding(mesh_digest="sha-v1", document="doc-1", stack="stack-1", topology_key=("Hero", None, 1.0)) is True
    assert idx.matches_binding(mesh_digest="sha-v2", document="doc-1", stack="stack-1", topology_key=("Hero", None, 1.0)) is False
    assert idx.matches_binding(mesh_digest="sha-v1", document="doc-2", stack="stack-1", topology_key=("Hero", None, 1.0)) is False

    # 20 UV lookups + 20 ray hits via BVH
    t0 = time.monotonic()
    for i in range(20):
        u = 0.05 + i * 0.045
        v = 0.05 + i * 0.045
        uv_hits = idx.geometry_at_uv((u, v), "Hero")
        assert len(uv_hits) >= 1
        pos = uv_hits[0]["position"]
        rh = idx.ray_hits((pos[0], pos[1], 2.0), (0.0, 0.0, -1.0))
        assert len(rh) >= 1 and math.isclose(rh[0]["distance"], 2.0, abs_tol=1e-5)
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0  # BVH queries finish in milliseconds!

    # 2. Concave U-shaped UV island: straight line across the bay splits with "island_gap"!
    #    Three connected quads forming a U: left arm [0..0.2, 0..0.8], bottom [0.2..0.8, 0..0.2], right arm [0.8..1.0, 0..0.8]
    def _quad(x0, y0, x1, y1, u0, v0, u1, v1, fid, mat="M", mirror_uv=False, flip_normal=False):
        p00, p10, p11, p01 = (x0, y0, 0.0), (x1, y0, 0.0), (x1, y1, 0.0), (x0, y1, 0.0)
        t00, t10, t11, t01 = (u0, v0), (u1, v0), (u1, v1), (u0, v1)
        if mirror_uv:
            t00, t10, t11, t01 = (u1, v0), (u0, v0), (u0, v1), (u1, v1)
        if flip_normal:
            return [
                obj_geometry.Triangle((p00, p11, p10), (t00, t11, t10), mat, fid, 0),
                obj_geometry.Triangle((p00, p01, p11), (t00, t01, t11), mat, fid, 1),
            ]
        return [
            obj_geometry.Triangle((p00, p10, p11), (t00, t10, t11), mat, fid, 0),
            obj_geometry.Triangle((p00, p11, p01), (t00, t11, t01), mat, fid, 1),
        ]

    u_tris = (
        _quad(0.0, 0.0, 0.2, 0.2, 0.0, 0.0, 0.2, 0.2, 0) +
        _quad(0.0, 0.2, 0.2, 0.8, 0.0, 0.2, 0.2, 0.8, 1) +
        _quad(0.2, 0.0, 0.8, 0.2, 0.2, 0.0, 0.8, 0.2, 2) +
        _quad(0.8, 0.0, 1.0, 0.2, 0.8, 0.0, 1.0, 0.2, 3) +
        _quad(0.8, 0.2, 1.0, 0.8, 0.8, 0.2, 1.0, 0.8, 4)
    )
    u_mesh = obj_geometry.Mesh(tuple(u_tris), ((0.0, 0.0, 0.0), (1.0, 0.8, 0.0)))
    u_idx = obj_geometry.MeshGeometryIndex(u_mesh)
    assert len(u_idx.uv_islands("M")) == 1  # Single concave U-shaped island
    split_u = u_idx.split_stroke_path([[0.1, 0.7], [0.9, 0.7]], "M")
    assert len(split_u["segments"]) == 2
    assert "island_gap" in split_u["split_reasons"]
    assert split_u["native_footprint_verified"] is False

    # 3. UV seam & mirrored UV across shared 3D edge -> splits with "uv_seam" / "mirrored_uv"!
    seam_tris = (
        _quad(0.0, 0.0, 0.5, 0.5, 0.0, 0.0, 0.4, 0.5, 0) +   # left half UV [0..0.4]
        _quad(0.5, 0.0, 1.0, 0.5, 0.4, 0.0, 0.8, 0.5, 1, mirror_uv=True)  # shared 3D edge at x=0.5, mirrored UV!
    )
    seam_mesh = obj_geometry.Mesh(tuple(seam_tris), ((0.0, 0.0, 0.0), (1.0, 0.5, 0.0)))
    seam_idx = obj_geometry.MeshGeometryIndex(seam_mesh)
    split_mir = seam_idx.split_stroke_path([[0.2, 0.25, 0.0], [0.8, 0.25, 0.0]], "M", coordinate_space="mesh_position")
    assert "mirrored_uv" in split_mir["split_reasons"]

    # 4. Separate islands + protected polygon + backface splitting
    multi_tris = (
        _quad(0.0, 0.0, 0.3, 0.3, 0.0, 0.0, 0.3, 0.3, 0) +  # island 0, front-facing (+Z)
        _quad(0.3, 0.0, 0.6, 0.3, 0.3, 0.0, 0.6, 0.3, 1) +  # protected face 1
        _quad(0.6, 0.0, 0.9, 0.3, 0.6, 0.0, 0.9, 0.3, 2, flip_normal=True)  # back-facing (-Z)
    )
    multi_mesh = obj_geometry.Mesh(tuple(multi_tris), ((0.0, 0.0, 0.0), (0.9, 0.3, 0.0)))
    multi_idx = obj_geometry.MeshGeometryIndex(multi_mesh)
    split_prot = multi_idx.split_stroke_path(
        [[0.15, 0.15], [0.75, 0.15]], "M",
        protected_faces={1}, camera_forward=(0.0, 0.0, -1.0),
    )
    assert "protected_polygon" in split_prot["split_reasons"]
    assert "backface" in split_prot["split_reasons"]

    # 5. Budget overflow returns recommended_point_range before input; cancel stops cleanly
    over = u_idx.split_stroke_path([[0.1, 0.1], [0.1, 0.7]], "M", max_samples=5)
    assert over["budget_exceeded"] is True and "recommended_point_range" in over

    with pytest.raises(obj_geometry.GeometryOperationCancelled):
        idx.split_stroke_path([[0.1, 0.1], [0.9, 0.9]], "Hero", cancel_check=lambda: True)


# ===========================================================================
# 11. P05: compile_recipe, bind_step_arguments, validate_bound_arguments, cleanup
# ===========================================================================

def test_p05_recipe_compile_binding_validation_and_cleanup(painter_env):
    state, sp, ctx, reg = painter_env
    recipe_mod = importlib.import_module("painter_mcp_host.services.recipe")
    from painter_mcp_contract import layers as layers_contract, assets as assets_contract

    catalog = {d["name"]: d for d in layers_contract.TOOLS + assets_contract.TOOLS}
    valid_ref = {"session": ctx.session_id, "document": ctx.document_id, "kind": "stack", "handle": "h1", "revision": ctx.revision}

    # 1. Negative list index rejected AT COMPILE TIME before step 1!
    neg_recipe = {
        "steps": [
            {"id": "s1", "operation": "painter_layer_create",
             "args": {"kind": "paint", "position": {"stack": valid_ref, "where": "top"}}},
            {"id": "s2", "operation": "painter_mask_add",
             "args": {"node": {"$result": {"step": "s1", "path": ["nodes", -1, "ref"]}}, "background": "black"}},
        ]
    }
    with pytest.raises(PreconditionError) as exc_neg:
        recipe_mod.compile_recipe(neg_recipe, catalog)
    assert exc_neg.value.code == "invalid_recipe_reference"

    # 2. Numeric indexing into scalar string explicitly rejected in bind_step_arguments!
    scalar_recipe = {
        "steps": [
            {"id": "s1", "operation": "painter_layer_create",
             "args": {"kind": "paint", "position": {"stack": valid_ref, "where": "top"}}},
            {"id": "s2", "operation": "painter_layer_update",
             "args": {
                 "node": {"$result": {"step": "s1", "path": ["nodes", 0, "ref"]}},
                 "properties": {"name": {"$result": {"step": "s1", "path": ["scalar_str", 0]}}},
             }},
        ]
    }
    comp_scalar = recipe_mod.compile_recipe(scalar_recipe, catalog)
    with pytest.raises(PainterError) as exc_sc:
        recipe_mod.bind_step_arguments(
            comp_scalar.steps[1],
            {"s1": {"nodes": [{"ref": valid_ref}], "scalar_str": "hello"}},
        )
    assert exc_sc.value.code == "invalid_recipe_reference"
    assert "scalar" in str(exc_sc.value).lower()

    # 3. Literal enum error in step 2/3 AND literal error beside $result (including inside oneOf!) rejected BEFORE step 1 runs!
    bad_enum_recipe = {
        "steps": [
            {"id": "s1", "operation": "painter_layer_create",
             "args": {"kind": "paint", "position": {"stack": valid_ref, "where": "top"}}},
            {"id": "s2", "operation": "painter_effect_create",
             "args": {
                 "kind": "INVALID_EFFECT_KIND",
                 "position": {"node": {"$result": {"step": "s1", "path": ["nodes", 0, "ref"]}}, "where": "inside", "node_stack": "Content"},
             }},
        ]
    }
    with pytest.raises(PreconditionError) as exc_enum:
        recipe_mod.compile_recipe(bad_enum_recipe, catalog)
    assert exc_enum.value.code == "invalid_arguments"

    # Also test invalid literal inside oneOf sibling of $result (node_stack enum invalid!)
    bad_oneof_recipe = {
        "steps": [
            {"id": "s1", "operation": "painter_layer_create",
             "args": {"kind": "group", "position": {"stack": valid_ref, "where": "top"}}},
            {"id": "s2", "operation": "painter_layer_create",
             "args": {
                 "kind": "fill",
                 "position": {"node": {"$result": {"step": "s1", "path": ["nodes", 0, "ref"]}}, "where": "inside", "node_stack": "BOGUS_STACK"},
             }},
        ]
    }
    with pytest.raises(PreconditionError) as exc_oneof:
        recipe_mod.compile_recipe(bad_oneof_recipe, catalog)
    assert exc_oneof.value.code == "invalid_arguments"

    # 4. Duplicate step ID and forward reference rejected AT COMPILE TIME
    dup_recipe = {
        "steps": [
            {"id": "s1", "operation": "painter_layer_create", "args": {"kind": "paint", "position": {"stack": valid_ref, "where": "top"}}},
            {"id": "s1", "operation": "painter_layer_create", "args": {"kind": "fill", "position": {"stack": valid_ref, "where": "top"}}},
        ]
    }
    with pytest.raises(PreconditionError):
        recipe_mod.compile_recipe(dup_recipe, catalog)

    fwd_recipe = {
        "steps": [
            {"id": "s1", "operation": "painter_mask_add",
             "args": {"node": {"$result": {"step": "s2", "path": ["nodes", 0, "ref"]}}, "background": "black"}},
            {"id": "s2", "operation": "painter_layer_create",
             "args": {"kind": "paint", "position": {"stack": valid_ref, "where": "top"}}},
        ]
    }
    with pytest.raises(PreconditionError) as exc_fwd:
        recipe_mod.compile_recipe(fwd_recipe, catalog)
    assert exc_fwd.value.code == "invalid_recipe_reference"

    # 5. Unknown literal resource rejected when resource_catalog supplied
    res_recipe = {
        "steps": [
            {"id": "s1", "operation": "painter_smart_material_insert",
             "args": {"resource": "shelf://does_not_exist", "position": {"stack": valid_ref, "where": "top"}}},
        ]
    }
    with pytest.raises(PreconditionError) as exc_res:
        recipe_mod.compile_recipe(res_recipe, catalog, resource_catalog={"shelf://steel_rust"})
    assert exc_res.value.code == "unknown_recipe_resource"

    # 6. Runtime bound argument validation catches missing required field from prior $result!
    valid_two = {
        "steps": [
            {"id": "s1", "operation": "painter_layer_create",
             "args": {"kind": "paint", "position": {"stack": valid_ref, "where": "top"}}},
            {"id": "s2", "operation": "painter_mask_add",
             "args": {"node": {"$result": {"step": "s1", "path": ["nodes", 0, "ref"]}}, "background": "black"}},
        ]
    }
    compiled = recipe_mod.compile_recipe(valid_two, catalog)
    assert compiled.deferred_count == 1
    bound_bad = recipe_mod.bind_step_arguments(compiled.steps[1], {"s1": {"nodes": [{"ref": {"incomplete": True}}]}})
    with pytest.raises(PreconditionError) as exc_bound:
        recipe_mod.validate_bound_arguments(compiled.steps[1].descriptor, bound_bad)
    assert exc_bound.value.code == "invalid_arguments"

    # 7. Full layer_recipe execution: compile error executes step 1 ZERO times (changes_applied=False);
    #    mid-recipe failure cleans up newly created node while PRESERVING pre-existing caller layer!
    recipe_mod.register(reg)
    layers_mod = importlib.import_module("painter_mcp_host.services.layers")
    stack = state.active_stack
    preexisting = sp.layerstack.PaintLayerNode(100, "CallerLayer", stack=stack)
    state.nodes_by_uid[100] = preexisting
    ctx.sync_document()
    stack_ref = ctx.refs.put(stack, "stack", stack.stack_id)

    step1_runs = 0
    def _mock_layer_create(c, a):
        nonlocal step1_runs
        step1_runs += 1
        node = sp.layerstack.PaintLayerNode(200 + step1_runs, "RecipeNew", stack=stack)
        state.nodes_by_uid[node.uid()] = node
        return {"nodes": [{"uid": node.uid(), "ref": c.refs.put(node, "node", node.uid())}]}

    def _mock_mask_add_fail(c, a):
        raise PainterError("native_mask_failed", "Simulated mid-recipe failure")

    def _mock_layer_delete(c, a):
        node = c.refs.resolve(a["node"], "node")
        state.nodes_by_uid.pop(node.uid(), None)
        return {"deleted": node.uid()}

    reg.add(catalog["painter_layer_create"], _mock_layer_create)
    reg.add(catalog["painter_mask_add"], _mock_mask_add_fail)
    layers_mod.layer_delete = _mock_layer_delete

    # Step 2 has compile-time enum error -> step 1 runs 0 times!
    r_compile_err = reg.dispatch({
        "request_id": "rec-compile-err", "operation": "painter_layer_recipe",
        "args": {
            "steps": [
                {"id": "s1", "operation": "painter_layer_create",
                 "args": {"kind": "paint", "position": {"stack": stack_ref, "where": "top"}}},
                {"id": "s2", "operation": "painter_layer_create",
                 "args": {"kind": "INVALID_LAYER_KIND",
                          "position": {"node": {"$result": {"step": "s1", "path": ["nodes", 0, "ref"]}}, "where": "above"}}},
            ]
        },
        "deadline": time.time() + 30,
    })
    assert r_compile_err["status"] == "error" and r_compile_err["changes_applied"] is False
    assert r_compile_err["error"]["code"] == "invalid_arguments"
    assert step1_runs == 0

    # Valid recipe fails mid-execution at step 2 -> step 1's created node 201 is deleted, caller layer 100 PRESERVED!
    r_mid_fail = reg.dispatch({
        "request_id": "rec-mid-fail", "operation": "painter_layer_recipe",
        "args": {
            "steps": [
                {"id": "s1", "operation": "painter_layer_create",
                 "args": {"kind": "paint", "position": {"stack": stack_ref, "where": "top"}}},
                {"id": "s2", "operation": "painter_mask_add",
                 "args": {"node": {"$result": {"step": "s1", "path": ["nodes", 0, "ref"]}}, "background": "black"}},
            ]
        },
        "deadline": time.time() + 30,
    })
    assert r_mid_fail["status"] == "partial_failure"
    assert step1_runs == 1
    assert 201 not in state.nodes_by_uid  # Newly created node cleaned up!
    assert 100 in state.nodes_by_uid      # Pre-existing caller layer preserved!
    assert 201 in r_mid_fail["data"]["cleanup"]["deleted_uids"]


# ===========================================================================
# 12. P07: painter_mcp/workflows.py end-to-end, source preservation & resume
# ===========================================================================

class MockPainterWorkflowClient:
    def __init__(self, *, fail_on_op=None):
        self.fail_on_op = fail_on_op
        self.fail_once_done = False
        self.calls = []
        self.current_path = None
        self.dirty = False
        self.jobs = {}
        self.layer_nodes = []
        self._job_counter = 0

    def _make_job(self, data):
        self._job_counter += 1
        jid = f"job-{self._job_counter}"
        self.jobs[jid] = {"job_id": jid, "state": "succeeded", "data": data}
        return {"status": "accepted", "job_id": jid}

    def call(self, op, args, *, request_id=None):
        self.calls.append((op, dict(args)))
        if self.fail_on_op == op and not self.fail_once_done:
            self.fail_once_done = True
            return {"status": "error", "changes_applied": False,
                    "error": {"code": "injected_failure", "message": f"Injected failure on {op}"}}
        if op == "painter_status":
            return {"status": "success", "data": {"session": "sess-wf-1", "project_open": self.current_path is not None,
                                                  "path": self.current_path, "dirty": self.dirty}}
        if op == "painter_job_get":
            return {"status": "success", "data": self.jobs[args["job_id"]]}
        if op == "painter_project_close":
            self.current_path = None
            return {"status": "success", "data": {"closed": True}}
        if op == "painter_project_open":
            self.current_path = args["path"]
            self.dirty = False
            return self._make_job({"path": self.current_path, "project_open": True, "editable": True, "dirty": False})
        if op == "painter_resource_import":
            return {"status": "success", "data": {"ref": {"handle": "res-1"}, "url": "project://imported_grunge"}}
        if op == "painter_resource_get":
            return {"status": "success", "data": {"ref": args["resource"], "url": "project://imported_grunge"}}
        if op == "painter_texture_sets":
            return {"status": "success", "data": {
                "texture_sets": [{
                    "name": "Body", "ref": {"handle": "ts-body"},
                    "stacks": [{"name": "", "ref": {"handle": "stack-body"}}],
                }]
            }}
        if op == "painter_bake_start":
            return self._make_job({
                "phase": "completed",
                "all_requested_maps_available": True,
                "outputs": [{"map": "Normal", "available": True}, {"map": "AO", "available": True}],
            })
        if op == "painter_layer_recipe":
            group_name = args["steps"][0]["args"]["properties"]["name"]
            self.layer_nodes = [{"uid": 500, "name": group_name}]
            self.dirty = True
            return {"status": "success", "data": {"completed": [{"id": s["id"]} for s in args["steps"]], "created_nodes": self.layer_nodes}}
        if op == "painter_layer_tree":
            return {"status": "success", "data": {"nodes": list(self.layer_nodes)}}
        if op == "painter_export_textures":
            stage = Path(args["config"]["exportPath"])
            p_base = stage / "Body_BaseColor.png"
            p_rough = stage / "Body_Roughness.png"
            paint_raster.encode_png_canonical(p_base, 4, 4, 4, "uint8", bytes([120, 80, 40, 255] * 16))
            paint_raster.encode_png_canonical(p_rough, 4, 4, 1, "uint16", struct.pack(">16H", *([32000] * 16)))
            return self._make_job({"exported_file_count": 2, "files": [str(p_base), str(p_rough)]})
        if op == "painter_project_save":
            dst = Path(args["path"])
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(b"SAVED_SPP_WITH_MATERIAL_V2")
            self.current_path = str(dst)
            self.dirty = False
            return self._make_job({"path": str(dst), "project_path": str(dst), "dirty": False})
        if op == "painter_project_info":
            return {"status": "success", "data": {"uuid": "uuid-saved", "path": self.current_path, "dirty": self.dirty}}
        return {"status": "error", "error": {"code": "unexpected_op", "message": op}}


def test_p07_material_workflow_end_to_end_source_protection_and_resume(tmp_path):
    source_spp = tmp_path / "original_asset.spp"
    source_bytes = b"ORIGINAL_IMMUTABLE_SOURCE_SPP_BYTES_DO_NOT_TOUCH"
    source_spp.write_bytes(source_bytes)
    source_sha = hashlib.sha256(source_bytes).hexdigest()

    output_spec = normalize_output_spec({
        "product": "painter",
        "entries": [
            {"key": "base", "relative_path": "Body_BaseColor.png", "width": 4, "height": 4, "bit_depth": 8, "channels": 4},
            {"key": "rough", "relative_path": "Body_Roughness.png", "width": 4, "height": 4, "bit_depth": 16, "channels": 1},
        ],
    })
    template = MaterialRecipeTemplate(
        name="PaintedSteel",
        style="weathered_metal",
        texture_set="Body",
        palette=((0.4, 0.45, 0.5),),
        physical_scale_cm=50.0,
        macro_variation={"scale": 1.0},
        meso_variation={"scale": 4.0},
        micro_variation={"scale": 16.0},
        roughness_range=(0.25, 0.65),
        normal_height_range=(-0.2, 0.2),
        directionality="gravity",
        wear_edge_dirt_masks={"edge": {"resource": "shelf://metal_edge_wear"}},
        seed=42,
        resources=("shelf://metal_edge_wear",),
    )

    # 1. Refuses saving over original source .spp!
    bad_cfg = PainterMaterialWorkflowConfig(
        source_project_path=str(source_spp),
        work_dir=str(tmp_path / "work"),
        save_as_path=str(source_spp),  # forbidden!
        output_dir=str(tmp_path / "out"),
        output_spec=output_spec,
        recipe_template=template,
        catalog_resources=frozenset({"shelf://metal_edge_wear"}),
    )
    with pytest.raises(CommonPreconditionError) as exc_mut:
        bad_cfg.normalized()
    assert exc_mut.value.code == "source_project_mutation_forbidden"

    # 2. Refuses unknown catalog resource (never invents resource names!)
    bad_res_cfg = PainterMaterialWorkflowConfig(
        source_project_path=str(source_spp),
        work_dir=str(tmp_path / "work"),
        save_as_path=str(tmp_path / "saved" / "painted.spp"),
        output_dir=str(tmp_path / "out"),
        output_spec=output_spec,
        recipe_template=template,
        catalog_resources=frozenset({"shelf://other_only"}),
    )
    with pytest.raises(CommonPreconditionError) as exc_cat:
        bad_res_cfg.normalized()
    assert exc_cat.value.code == "unknown_catalog_resource"

    # 3. Full end-to-end workflow execution
    store = WorkflowStore(tmp_path / "wf.sqlite")
    cfg = PainterMaterialWorkflowConfig(
        source_project_path=str(source_spp),
        work_dir=str(tmp_path / "work"),
        save_as_path=str(tmp_path / "saved" / "painted_v1.spp"),
        output_dir=str(tmp_path / "published_maps"),
        preview_dir=str(tmp_path / "previews"),
        output_spec=output_spec,
        recipe_template=template,
        import_resources=({"file_path": str(tmp_path / "grunge.png")},),
        bake_request={"maps": ["Normal", "AO"]},
        catalog_resources=frozenset({"shelf://metal_edge_wear"}),
    )
    client = MockPainterWorkflowClient()
    summary = run_material_workflow(store, client, cfg, poll_interval=0.0)
    assert summary["state"] == "succeeded"
    assert summary["source_project_untouched"] is True
    assert hashlib.sha256(source_spp.read_bytes()).hexdigest() == source_sha
    assert Path(summary["editable_source_path"]).is_file()
    assert (tmp_path / "published_maps" / "Body_BaseColor.png").is_file()
    assert (tmp_path / "published_maps" / "Body_Roughness.png").is_file()
    assert summary["reproducibility_receipt"]["seed"] == 42
    assert summary["reproducibility_receipt"]["resource_ids"] == ["shelf://metal_edge_wear"]

    # 4. Mid-workflow failure -> durable checkpoint resume skips already completed stages!
    cfg2 = PainterMaterialWorkflowConfig(
        source_project_path=str(source_spp),
        work_dir=str(tmp_path / "work2"),
        save_as_path=str(tmp_path / "saved2" / "painted_v2.spp"),
        output_dir=str(tmp_path / "published_maps2"),
        output_spec=output_spec,
        recipe_template=template,
        bake_request={"maps": ["Normal", "AO"]},
        catalog_resources=frozenset({"shelf://metal_edge_wear"}),
    )
    failing_client = MockPainterWorkflowClient(fail_on_op="painter_layer_recipe")
    part = run_material_workflow(store, failing_client, cfg2, poll_interval=0.0)
    assert part["state"] == "failed"
    bakes_before_resume = sum(1 for op, _ in failing_client.calls if op == "painter_bake_start")
    opens_before_resume = sum(1 for op, _ in failing_client.calls if op == "painter_project_open")
    assert bakes_before_resume == 1 and opens_before_resume == 1

    # Resume with same client (now healthy) -> skips clone, open_clone, bake_mesh_maps!
    resumed = resume_material_workflow(store, failing_client, part["run_id"], cfg2, poll_interval=0.0)
    assert resumed["state"] == "succeeded"
    assert resumed["source_project_untouched"] is True
    skipped_ids = [s["stage_id"] for s in resumed["stages"] if s["state"] == "skipped"]
    assert skipped_ids == ["clone_source", "open_clone", "bake_mesh_maps"]
    # Bake was NEVER re-executed on resume!
    bakes_after_resume = sum(1 for op, _ in failing_client.calls if op == "painter_bake_start")
    assert bakes_after_resume == 1

    # 5. Changing inputs before resume raises workflow_inputs_changed!
    drifted_cfg = PainterMaterialWorkflowConfig(
        source_project_path=str(source_spp),
        work_dir=str(tmp_path / "work2"),
        save_as_path=str(tmp_path / "saved2" / "different_name.spp"),
        output_dir=str(tmp_path / "published_maps2"),
        output_spec=output_spec,
        recipe_template=template,
        bake_request={"maps": ["Normal", "AO"]},
        catalog_resources=frozenset({"shelf://metal_edge_wear"}),
    )
    with pytest.raises(CommonPreconditionError) as exc_drift:
        resume_material_workflow(store, failing_client, part["run_id"], drifted_cfg, poll_interval=0.0)
    assert exc_drift.value.code == "workflow_inputs_changed"

    # 6. Verify build_owned_material_recipe emits 100% real-contract-valid recipe steps!
    from painter_mcp.workflows import build_owned_material_recipe
    from painter_mcp_contract import layers as layers_contract, assets as assets_contract
    from painter_mcp_host.services import recipe as recipe_mod
    real_catalog = {d["name"]: d for d in layers_contract.TOOLS + assets_contract.TOOLS}
    sample_stack_ref = {"session": "s1", "document": "d1", "kind": "stack", "handle": "st-1", "revision": 0}
    built_recipe, built_receipt = build_owned_material_recipe(template, sample_stack_ref, catalog={"shelf://metal_edge_wear"})
    compiled_wf_recipe = recipe_mod.compile_recipe(built_recipe, real_catalog, resource_catalog={"shelf://metal_edge_wear"})
    assert len(compiled_wf_recipe.steps) == built_receipt["step_count"]
    assert compiled_wf_recipe.deferred_count >= 1

    # 7. Unresolved committed intent blocks safely on resume without auto-replaying!
    from painter_mcp.workflows import prepare_material_workflow
    cfg3 = PainterMaterialWorkflowConfig(
        source_project_path=str(source_spp),
        work_dir=str(tmp_path / "work3"),
        save_as_path=str(tmp_path / "saved3" / "painted_v3.spp"),
        output_dir=str(tmp_path / "published_maps3"),
        output_spec=output_spec,
        recipe_template=template,
        catalog_resources=frozenset({"shelf://metal_edge_wear"}),
    )
    prep = prepare_material_workflow(store, cfg3)
    att = store.claim_stage(prep["run_id"], "clone_source", "crash-owner")
    store.record_intent(att["attempt_id"], "req-lost-1", "dig-lost", {"clone": True}, native_session="s-old")

    class _UnknownClient(MockPainterWorkflowClient):
        def call(self, op, args, *, request_id=None):
            if op == "painter_request_get":
                return {"status": "error", "error": {"code": "request_not_observed", "message": "unknown"}}
            return super().call(op, args, request_id=request_id)

    unk_client = _UnknownClient()
    blocked = resume_material_workflow(store, unk_client, prep["run_id"], cfg3, poll_interval=0.0)
    assert blocked["state"] == "blocked_unknown"
    # Never auto-replayed open/recipe/export/save!
    assert not any(op in {"painter_project_open", "painter_layer_recipe", "painter_project_save"} for op, _ in unk_client.calls)
    store.close()


def test_p01_p04_host_service_prerequisites_and_mesh_cache(painter_env, tmp_path):
    state, sp, ctx, reg = painter_env
    plr = importlib.import_module("painter_mcp_host.services.paint_layer_raster")
    plh = importlib.import_module("painter_mcp_host.services.paint_layer_history")
    mc = importlib.import_module("painter_mcp_host.services.mesh_coordinates")
    mc.invalidate_geometry_index()

    # 1. paint_layer_raster.prerequisites accepts mixed 4K + 2K UDIM tiles, rejects 8K RGBA16 before native input!
    class _FakeTile:
        def __init__(self, u, v, w, h):
            self.u, self.v = u, v
            self._res = sp.textureset.Resolution(w, h)
        def get_resolution(self):
            return self._res

    class _FakeMat:
        def __init__(self, tiles):
            self.original_name = "Hero"
            self._tiles = tiles
        def has_uv_tiles(self):
            return True
        def all_uv_tiles(self):
            return list(self._tiles)

    class _FakeTarget:
        def __init__(self, tiles):
            self.part = "mask"
            self._mat = _FakeMat(tiles)
            self._stack = types.SimpleNamespace(material=lambda: self._mat, stack_id="st-udim")
        def owner(self):
            return types.SimpleNamespace(get_stack=lambda: self._stack)

    mixed_target = _FakeTarget([_FakeTile(0, 0, 4096, 4096), _FakeTile(1, 0, 2048, 2048)])
    tiles_ok = plr.prerequisites(mixed_target, resolution=None, sample_type="uint8", channels=4)
    assert tiles_ok[1001]["resolution"] == [4096, 4096]
    assert tiles_ok[1002]["resolution"] == [2048, 2048]

    huge_target = _FakeTarget([_FakeTile(0, 0, 8192, 8192)])
    with pytest.raises(PreconditionError) as exc_8k:
        plr.prerequisites(huge_target, resolution=None, sample_type="uint16", channels=4)
    assert exc_8k.value.code == "raster_memory_budget_exceeded"

    # 2. paint_layer_history._raster_tiles preserves per-tile dimensions & precision metadata
    info_mixed = {
        "tiles": [
            {"udim": 1001, "uv_tile": [0, 0], "native_channel_name": "mask", "sha256": "aaa",
             "width": 4096, "height": 4096, "sample_type": "uint16", "channels": 1, "alpha": "none"},
            {"udim": 1002, "uv_tile": [1, 0], "native_channel_name": "mask", "sha256": "bbb",
             "width": 2048, "height": 2048, "sample_type": "uint16", "channels": 1, "alpha": "none"},
        ]
    }
    rt = plh._raster_tiles(info_mixed)
    assert rt[0][4:] == (4096, 4096, "uint16", 1, "none")
    assert rt[1][4:] == (2048, 2048, "uint16", 1, "none")

    # 3. mesh_coordinates.get_geometry_index caches across repeated calls and invalidates on topology change!
    export_calls = [0]
    obj_text = (
        "usemtl Hero\n"
        "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\n"
        "vt 0 0\nvt 1 0\nvt 1 1\nvt 0 1\n"
        "f 1/1 2/2 3/3\nf 1/1 3/3 4/4\n"
    )
    def _fake_export_mesh(path, opt):
        export_calls[0] += 1
        Path(path).write_text(obj_text, encoding="utf-8")
        return types.SimpleNamespace(status=sp.export.ExportStatus.Success, message="")

    state.export_mesh_fn = _fake_export_mesh
    stack = types.SimpleNamespace(stack_id="st-cache", material=lambda: _FakeMat([_FakeTile(0, 0, 1024, 1024)]))
    idx1, snap1, hit1 = mc.get_geometry_index(ctx, stack)
    idx2, snap2, hit2 = mc.get_geometry_index(ctx, stack)
    assert hit1 is False and hit2 is True and idx1 is idx2 and export_calls[0] == 1

    # Change UV tile set -> topology_key changes -> cache invalidates and rebuilds!
    stack_changed = types.SimpleNamespace(
        stack_id="st-cache",
        material=lambda: _FakeMat([_FakeTile(0, 0, 1024, 1024), _FakeTile(1, 0, 1024, 1024)]),
    )
    idx3, snap3, hit3 = mc.get_geometry_index(ctx, stack_changed)
    assert hit3 is False and idx3 is not idx1 and export_calls[0] == 2
