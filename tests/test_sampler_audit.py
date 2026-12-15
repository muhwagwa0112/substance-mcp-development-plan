"""Isolated audit remediation test suite for Sampler MCP (SAM-001..005, SAM-A01..A06, S01..S08)."""
import enum
from pathlib import Path
import struct
import sys
import types
import zipfile
import zlib

import pytest

from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.protocol import core_tools
from substance_mcp_common.runtime import Context, Registry
from substance_mcp_common.validation import audit_schema_keywords
from substance_mcp_common.workflow_store import WorkflowStore


# ---------------------------------------------------------------------------
# Helpers: Real PNG builder (no Pillow required) + Fake Qt / Sampler SDK
# ---------------------------------------------------------------------------


def make_png_bytes(width, height, rgb=(128, 64, 32)):
    """Create a valid uncompressed/zlib-compressed 8-bit RGB PNG."""
    def chunk(ctype, data):
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    r, g, b = rgb
    row = b"\x00" + bytes([r, g, b]) * width
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def write_png(path, width=8, height=8, rgb=(200, 100, 50)):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(make_png_bytes(width, height, rgb))
    return p


def write_valid_zip(path, members=None):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, content in (members or {"project.json": b"{}"}).items():
            zf.writestr(name, content)
    return p


class FakeSignal:
    def __init__(self):
        self._slots = []

    def connect(self, fn, *args, **kwargs):
        self._slots.append(fn)

    def disconnect(self, fn=None):
        if fn is None:
            self._slots.clear()
        elif fn in self._slots:
            self._slots.remove(fn)

    def emit(self, *args, **kwargs):
        for fn in list(self._slots):
            fn(*args, **kwargs)


class FakeTimer:
    def __init__(self, parent=None):
        self.parent = parent
        self.single_shot = False
        self.interval = 0
        self.started = False
        self.stopped = False
        self.deleted = False
        self.timeout = FakeSignal()

    def setSingleShot(self, val):
        self.single_shot = bool(val)

    def setInterval(self, ms):
        self.interval = ms

    def start(self, ms=None):
        if ms is not None:
            self.interval = ms
        self.started = True
        self.stopped = False

    def stop(self):
        self.started = False
        self.stopped = True

    def deleteLater(self):
        self.deleted = True

    def fire(self):
        if not self.started:
            return
        if self.single_shot:
            self.started = False
        self.timeout.emit()


class FakeQObject:
    def __init__(self, parent=None):
        self._parent = parent

    def deleteLater(self):
        pass


class FakeApp:
    _instance = None
    _thread = object()

    def __init__(self, version="6.0.4"):
        self._version = version
        FakeApp._instance = self

    def applicationVersion(self):
        return self._version

    def thread(self):
        return self._thread

    @classmethod
    def instance(cls):
        return cls._instance

    @classmethod
    def closingDown(cls):
        return False

    @classmethod
    def translate(cls, ctx, text):
        return text


class FakeQThread:
    @classmethod
    def currentThread(cls):
        return FakeApp._thread


def install_fake_pyside6(monkeypatch, version="6.0.4"):
    app = FakeApp(version=version)
    created_timers = []

    def timer_ctor(parent=None):
        t = FakeTimer(parent)
        created_timers.append(t)
        return t

    qt_core = types.ModuleType("PySide6.QtCore")
    qt_core.QObject = FakeQObject
    qt_core.Signal = lambda *a, **kw: FakeSignal()
    qt_core.Slot = lambda *a, **kw: (lambda fn: fn)
    qt_core.Qt = types.SimpleNamespace(ConnectionType=types.SimpleNamespace(QueuedConnection=1, DirectConnection=2))
    qt_core.QCoreApplication = FakeApp
    qt_core.QThread = FakeQThread
    qt_core.QTimer = timer_ctor
    single_shots = []
    qt_core.QTimer.singleShot = staticmethod(lambda ms, cb: single_shots.append(cb))
    qt_core.qVersion = lambda: "6.5.0"
    qt_core.QMetaObject = types.SimpleNamespace()
    qt_core.Q_ARG = lambda *a: a

    class FakeQGuiApp(FakeApp):
        @classmethod
        def topLevelWindows(cls):
            return []

        @classmethod
        def primaryScreen(cls):
            return None

    qt_gui = types.ModuleType("PySide6.QtGui")
    qt_gui.QGuiApplication = FakeQGuiApp

    pyside6 = types.ModuleType("PySide6")
    pyside6.__path__ = []
    pyside6.QtCore = qt_core
    pyside6.QtGui = qt_gui

    monkeypatch.setitem(sys.modules, "PySide6", pyside6)
    monkeypatch.setitem(sys.modules, "PySide6.QtCore", qt_core)
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", qt_gui)
    return app, created_timers


class FakeType(enum.Enum):
    float = "float"
    float2 = "float2"
    float4 = "float4"
    integer = "integer"
    integer2 = "integer2"
    string = "string"
    image = "image"


class FakeWidget(enum.Enum):
    slider = "slider"
    toggle_button = "toggle_button"
    combobox = "combobox"
    color = "color"
    text = "text"


class FakeLayerType(enum.Enum):
    layer_filter = "layer_filter"
    layer_material = "layer_material"
    layer_image_import = "layer_image_import"


class FakeBlendMode(enum.Enum):
    normal = "normal"
    multiply = "multiply"
    add = "add"


class FakeAssetType(enum.Enum):
    material = "material"


class FakeImageImportOption(enum.Enum):
    image_to_material_AI_powered = "image_to_material_AI_powered"
    image_to_material_B2M = "image_to_material_B2M"


class FakeMaterialModel(enum.Enum):
    openpbr = "openpbr"
    asm = "asm"


class FakePredefinedPreset(enum.Enum):
    base_material = "base_material"


class FakeMaterialExportFormat(enum.Enum):
    sbsar = "sbsar"
    sbs = "sbs"
    png = "png"
    jpg = "jpg"
    tga = "tga"
    tif = "tif"
    exr = "exr"


class FakeMaterialType(enum.Enum):
    standard = "standard"


class FakeResPolicy(enum.Enum):
    forced = "forced"
    as_input = "as_input"


class FakeWaitStatus(enum.Enum):
    ok = "ok"


class FakeUsage:
    def __init__(self, uid, label=None):
        self.id = uid
        self.label = label or uid

    def __eq__(self, other):
        return isinstance(other, FakeUsage) and self.id == other.id

    def __hash__(self):
        return hash(self.id)


class FakeResource:
    def __init__(self, name, resource_id=None, **extra):
        self.name = name
        self.resource_id = resource_id or name
        for k, v in extra.items():
            setattr(self, k, v)


class FakeMetadata:
    def __init__(self, name):
        self.name = name
        self.author = ""
        self.category = ""
        self.description = ""
        self.tags = []
        self.custom_metadata = {}
        self.physical_size = (10.0, 10.0, 0.0)


class FakeParameter:
    def __init__(self, identifier, ptype, value, *, widget=FakeWidget.slider, min_value=0.0, max_value=1.0,
                 enum_map=None, clamp_to=None, ignore_write=False, write_only=False, step=None, label=None):
        self.identifier = identifier
        self.label = label or identifier
        self.type = ptype
        self.widget_type = widget
        self.visible = True
        self.min_value = min_value
        self.max_value = max_value
        self.default_value = value
        self._value = value
        self._enum_map = enum_map or {}
        self._clamp_to = clamp_to
        self._ignore_write = ignore_write
        self.write_only = write_only
        self.step = step
        self.texture_generator_parameters = []

    @property
    def value(self):
        if self.write_only:
            raise AttributeError("write_only parameter")
        return self._value

    @value.setter
    def value(self, val):
        if self._ignore_write:
            return
        if self._clamp_to is not None:
            self._value = self._clamp_to
        else:
            self._value = val

    def enum_values(self):
        return dict(self._enum_map)

    def value_labels(self):
        return []

    def expose(self, label, group="", for_quick_action=False):
        return f"exposed_{self.identifier}"

    def unexpose(self, for_quick_action=False):
        pass

    def reset(self):
        self._value = self.default_value
        return True


class FakeLayer:
    def __init__(self, name, position, ltype=FakeLayerType.layer_filter, *, blend_mode=None,
                 presets=None, image_names=None, output_usages=None, parameters=None,
                 blend_parameters=None, resource_id=None, asset=None):
        self.name = name
        self.position = position
        self.type = ltype
        self.blend_mode = blend_mode
        self.presets = list(presets or [name])
        self.image_names = list(image_names or [])
        self.output_usages = [u if isinstance(u, FakeUsage) else FakeUsage(u) for u in (output_usages or ["basecolor", "roughness"])]
        self.applied_channels = [FakeUsage("basecolor")]
        self.blend_applied_channels = []
        self.parameters = list(parameters or [])
        self.blend_parameters = list(blend_parameters or [])
        self.resource_id = resource_id or name
        self._asset = asset
        self.replace_behavior = "succeed"  # succeed | return_false | return_none_noop | return_true_noop | wrong_type
        self.usage_update_behavior = "ok"  # ok | return_false | swap_bug
        self.usage_calls = []

    def replace_by_filter(self, resource):
        if self.replace_behavior == "return_false":
            return False
        if self.replace_behavior == "return_none_noop":
            return None
        if self.replace_behavior == "return_true_noop":
            return True
        if self.replace_behavior == "wrong_type":
            new = FakeLayer(resource.name, self.position, FakeLayerType.layer_material,
                            blend_mode=FakeBlendMode.normal, presets=[resource.name],
                            resource_id=resource.resource_id, asset=self._asset)
            self._swap_in_asset(new)
            return True
        new = FakeLayer(resource.name, self.position, FakeLayerType.layer_filter,
                        presets=[resource.name], resource_id=resource.resource_id, asset=self._asset)
        self._swap_in_asset(new)
        return True

    def replace_by_material(self, resource, blend):
        if self.replace_behavior == "return_false":
            return False
        if self.replace_behavior == "return_none_noop":
            return None
        if self.replace_behavior == "return_true_noop":
            return True
        if self.replace_behavior == "wrong_blend":
            new = FakeLayer(resource.name, self.position, FakeLayerType.layer_material,
                            blend_mode=FakeBlendMode.add, presets=[resource.name],
                            resource_id=resource.resource_id, asset=self._asset)
            self._swap_in_asset(new)
            return True
        new = FakeLayer(resource.name, self.position, FakeLayerType.layer_material,
                        blend_mode=blend, presets=[resource.name],
                        resource_id=resource.resource_id, asset=self._asset)
        self._swap_in_asset(new)
        return True

    def _swap_in_asset(self, new_layer):
        if self._asset is not None:
            for idx, item in enumerate(self._asset._layers):
                if item.position == self.position:
                    self._asset._layers[idx] = new_layer
                    break

    def update_image_output_usage(self, image_name, usage):
        self.usage_calls.append((image_name, usage))
        if self.usage_update_behavior == "return_false":
            return False
        if not any(u.id == usage for u in self.output_usages):
            self.output_usages.append(FakeUsage(usage))
        return True

    def applies_to(self, usages):
        self.applied_channels = list(usages)
        return True

    def blend_applies_to(self, usages):
        self.blend_applied_channels = list(usages)
        return True

    def flatten(self):
        if self._asset is not None:
            above = [l for l in self._asset._layers if l.position > self.position]
            flat = FakeLayer("Flattened", 0, FakeLayerType.layer_image_import,
                             presets=["Flattened"], image_names=["baked"], asset=self._asset)
            reindexed = [flat]
            for i, l in enumerate(sorted(above, key=lambda x: x.position), 1):
                l.position = i
                reindexed.append(l)
            self._asset._layers = reindexed


class FakeAsset:
    def __init__(self, name, *, model=FakeMaterialModel.openpbr, layers=None, uid=None):
        self.name = name
        self.type = FakeAssetType.material
        self.material_model = model
        self.document_resolution = [2048, 2048]
        self.metadata = FakeMetadata(name)
        self.uid = uid or f"uid_{name}_{id(self)}"
        self._layers = []
        for l in (layers or []):
            l._asset = self
            self._layers.append(l)
        self.export_handler = None
        self.export_calls = []
        self.activated_channels = []
        self.deactivated_channels = []
        self.last_import_kwargs = None

    def get_layers(self):
        return list(self._layers)

    def insert_filter(self, resource, position, insert_above):
        pos = position + 1 if insert_above and self._layers else position
        for l in self._layers:
            if l.position >= pos:
                l.position += 1
        layer = FakeLayer(resource.name, pos, FakeLayerType.layer_filter, presets=[resource.name],
                          resource_id=resource.resource_id, asset=self)
        self._layers.append(layer)
        self._layers.sort(key=lambda x: x.position)
        return layer

    def insert_material(self, resource, position, blend, insert_above):
        pos = position + 1 if insert_above and self._layers else position
        for l in self._layers:
            if l.position >= pos:
                l.position += 1
        layer = FakeLayer(resource.name, pos, FakeLayerType.layer_material, blend_mode=blend,
                          presets=[resource.name], resource_id=resource.resource_id, asset=self)
        self._layers.append(layer)
        self._layers.sort(key=lambda x: x.position)
        return layer

    def remove_layer(self, native_index):
        # Match 6.0.4 top-to-bottom inverted index!
        sorted_layers = sorted(self._layers, key=lambda x: x.position)
        bottom_pos = len(sorted_layers) - 1 - native_index
        remaining = [l for l in sorted_layers if l.position != bottom_pos]
        for idx, l in enumerate(remaining):
            l.position = idx
        self._layers = remaining

    def flatten(self):
        flat = FakeLayer("Flattened", 0, FakeLayerType.layer_image_import,
                         presets=["Flattened"], image_names=["baked"], asset=self)
        self._layers = [flat]

    def activate_channels(self, channels):
        self.activated_channels.extend(channels)

    def deactivate_channels(self, channels):
        self.deactivated_channels.extend(channels)

    def import_images(self, files, **kwargs):
        self.last_import_kwargs = kwargs
        names = [Path(f).stem for f in files]
        layer = FakeLayer("ImageImport", 0, FakeLayerType.layer_image_import,
                          image_names=names, output_usages=["basecolor", "roughness"], asset=self)
        self._layers.append(layer)
        return layer

    def import_textures(self, files, **kwargs):
        self.last_import_kwargs = kwargs
        names = [Path(f).stem for f in files.values()]
        layer = FakeLayer("TextureImport", 0, FakeLayerType.layer_image_import,
                          image_names=names, output_usages=[], asset=self)
        self._layers.append(layer)
        return layer

    def export_material(self, controller=None, **kwargs):
        self.export_calls.append({"controller": controller, "kwargs": dict(kwargs)})
        if self.export_handler is not None:
            return self.export_handler(controller, kwargs)
        return kwargs["path"]


class FakeExportController:
    def __init__(self):
        self.cancel_calls = 0
        self.cancel_behavior = "silent"  # silent | callback_canceled | raise

    def cancel(self):
        self.cancel_calls += 1
        if self.cancel_behavior == "raise":
            raise RuntimeError("native cancel exploded")
        if self.cancel_behavior == "callback_canceled":
            self.on_canceled()

    def on_finished(self):
        pass

    def on_failed(self):
        pass

    def on_canceled(self):
        pass


class FakeImageResolutionOptions:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class FakeSamplerAPI:
    Type = FakeType
    Widget = FakeWidget
    LayerType = FakeLayerType
    BlendMode = FakeBlendMode
    AssetType = FakeAssetType
    ImageImportOption = FakeImageImportOption
    MaterialModel = FakeMaterialModel
    PredefinedPreset = FakePredefinedPreset
    MaterialExportFormat = FakeMaterialExportFormat
    MaterialType = FakeMaterialType
    ImageImportResolutionPolicy = FakeResPolicy
    WaitStatus = FakeWaitStatus
    Usage = FakeUsage
    Resource = FakeResource
    Layer = FakeLayer
    Asset = FakeAsset
    ExportController = FakeExportController
    ImageResolutionOptions = FakeImageResolutionOptions

    def __init__(self, project_path=""):
        self.project_path = project_path
        self.assets = []
        self.selected_asset = None
        self.select_behavior = "succeed"  # succeed | return_false_keep_prev | return_none_keep_prev | return_none_clear | change_path
        self.select_calls = 0
        self.filters = [FakeResource("Blur"), FakeResource("Sharpen"), FakeResource("Grain", resource_id="grain_v2")]
        self.materials = [FakeResource("Steel"), FakeResource("Wood")]
        self.export_presets = [FakeResource("OpaquePreset")]
        self.save_handler = None

    def get_project_path(self):
        return self.project_path

    def get_project_assets(self):
        return list(self.assets)

    def get_selected_asset(self):
        return self.selected_asset

    def select_asset(self, asset):
        self.select_calls += 1
        if self.select_behavior == "return_false_keep_prev":
            return False
        if self.select_behavior == "return_none_keep_prev":
            return None
        if self.select_behavior == "return_none_clear":
            self.selected_asset = None
            return None
        if self.select_behavior == "change_path":
            self.project_path = self.project_path + ".switched.ssa"
            self.selected_asset = asset
            return True
        self.selected_asset = asset
        return True

    def create_asset(self, name, select_asset=True, **kwargs):
        a = FakeAsset(name, model=kwargs.get("model", FakeMaterialModel.openpbr))
        self.assets.append(a)
        if select_asset:
            self.selected_asset = a
        return a

    def delete_asset(self, asset):
        self.assets = [a for a in self.assets if a is not asset]
        if self.selected_asset is asset:
            self.selected_asset = None

    def get_filters(self, search=""):
        return [r for r in self.filters if search in r.name]

    def get_materials(self, search=""):
        return [r for r in self.materials if search in r.name]

    def get_texture_generators(self, search=""):
        return []

    def get_export_presets(self, search=""):
        return [r for r in self.export_presets if search in r.name]

    def get_preset(self, model, name):
        return FakeResource(name)

    def clear_render_cache(self):
        pass

    def save_project(self):
        if self.save_handler:
            return self.save_handler(self.project_path)
        return None

    def save_project_as(self, path):
        if self.save_handler:
            return self.save_handler(path)
        self.project_path = path
        return None


@pytest.fixture
def sampler_env(monkeypatch, tmp_path):
    """Build a real Sampler Adapter + Context + Registry backed by FakeSamplerAPI & FakeTimer."""
    app, timers = install_fake_pyside6(monkeypatch, version="6.0.4")
    proj_file = write_valid_zip(tmp_path / "demo.ssa")
    api = FakeSamplerAPI(project_path=str(proj_file))
    monkeypatch.setitem(sys.modules, "substance_sampler", api)

    # Ensure fresh imports pick up our fake modules and keep phase logs inside tmp_path.
    from sampler_mcp_host import phases
    monkeypatch.setattr(phases, "_root", tmp_path)
    from sampler_mcp_host.adapter import Adapter

    adapter = Adapter(api=api)
    # Use direct synchronous defer queue controlled by tests (or flushable queue)
    deferred = []
    adapter.defer = lambda cb: deferred.append(cb)
    adapter.callback = lambda cb: (lambda *a, **kw: cb(*a, **kw))

    # Stub UI witnesses cleanly (headless by default unless test overrides)
    ui_state = {"dirty": None, "witness_mode": "unavailable", "displayed_name": None}

    def fake_doc_state(ctx, args):
        return {"dirty": ui_state["dirty"], "dirty_state": "mock"}

    def fake_asset_witness(expected_name):
        if ui_state["witness_mode"] == "unavailable":
            raise PreconditionError("main_window_unconfirmed", "No GUI window in unit test.")
        disp = ui_state["displayed_name"]
        return {
            "confirmed": disp == expected_name,
            "expected_name": expected_name,
            "displayed_name": disp,
            "partial": False,
            "truncated": False,
        }

    adapter.ui.document_state = fake_doc_state
    adapter.ui.asset_witness = fake_asset_witness

    ctx = Context("sampler", adapter, "test-session-1")
    adapter.transport_ready()
    ctx.sync_document(fingerprint=False)
    registry = Registry(ctx)

    def flush():
        while deferred:
            cb = deferred.pop(0)
            cb()

    def dispatch(op, args=None, req_id=None):
        import time, uuid
        return registry.dispatch({
            "request_id": req_id or str(uuid.uuid4()),
            "operation": op,
            "args": args or {},
            "deadline": time.time() + 60,
        })

    return types.SimpleNamespace(
        app=app,
        api=api,
        adapter=adapter,
        ctx=ctx,
        registry=registry,
        timers=timers,
        deferred=deferred,
        flush=flush,
        dispatch=dispatch,
        ui_state=ui_state,
        proj_file=proj_file,
        tmp_path=tmp_path,
    )


# ---------------------------------------------------------------------------
# Golden Test: 94/94 Contract <-> Handler Parity & Schema Audit
# ---------------------------------------------------------------------------


def test_golden_94_contract_handler_parity_and_schema_audit(sampler_env):
    from sampler_mcp_contract import tools
    domain_tools = tools()
    assert len(domain_tools) == 94
    contract_names = {t["name"] for t in domain_tools}
    handler_names = set(sampler_env.adapter.handlers.keys())
    assert contract_names == handler_names
    assert len(contract_names) == 94

    # Audit every single domain + core schema keyword against SUPPORTED_SCHEMA_KEYWORDS
    all_tools = list(domain_tools) + list(core_tools("sampler"))
    assert len(all_tools) == 104
    for desc in all_tools:
        unsupported = audit_schema_keywords(desc["inputSchema"])
        assert unsupported == [], f"Unsupported schema keywords in {desc['name']}: {unsupported}"

    # Verify capabilities route classification separates stable Python vs version-specific Qt UI
    caps = sampler_env.dispatch("sampler_capabilities")["data"]
    rc = caps["route_classification"]
    assert rc["total_domain_tools"] == 94
    assert rc["ui_enabled_is_not_verified_support"] is True
    assert "sampler_export" in rc["stable_python_api_routes"]
    assert "sampler_ui_usd_export" in rc["version_specific_qt_ui_routes"]
    assert not (set(rc["stable_python_api_routes"]) & set(rc["version_specific_qt_ui_routes"]))


# ---------------------------------------------------------------------------
# SAM-001 / S02: Finite Timeouts, Cancel Grace, Native Operation Fence, Races
# ---------------------------------------------------------------------------


def test_sam001_timeout_cancel_grace_fence_and_late_callback(sampler_env, tmp_path):
    env = sampler_env
    asset = FakeAsset("Brick")
    env.api.assets.append(asset)
    env.api.selected_asset = asset
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # Default timeouts verified
    assert env.adapter.output.default_export_timeout == 1800.0
    assert env.adapter.output.default_compute_timeout == 600.0
    assert env.adapter.output.default_cancel_grace == 15.0

    # Launch export; controller ignores cancel() (sends NO terminal callback)
    captured_stage = {}

    def handler(ctrl, kwargs):
        captured_stage["path"] = Path(kwargs["path"])
        return kwargs["path"]

    asset.export_handler = handler
    asset_ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    resp = env.dispatch("sampler_export", {
        "asset": asset_ref,
        "options": {"path": str(out_dir), "name": "Brick", "format": "sbsar",
                    "timeout_seconds": 5, "cancel_grace_seconds": 2},
    })
    assert resp["status"] == "accepted"
    job_id = resp["job_id"]
    assert resp["data"]["timeout_seconds"] == 5.0
    assert resp["data"]["cancel_grace_seconds"] == 2.0

    # Fire main timeout timer -> sends cancel() once, arms grace timer, job still running
    timeout_timer = env.timers[0]
    assert timeout_timer.interval == 5000
    timeout_timer.fire()
    ctrl = asset.export_calls[0]["controller"]
    assert ctrl.cancel_calls == 1
    assert len(env.timers) == 2
    grace_timer = env.timers[1]
    assert grace_timer.interval == 2000
    assert env.dispatch("sampler_job_get", {"job_id": job_id})["data"]["state"] == "running"

    # Fire grace timer -> job transitions to outcome_unknown EXACTLY ONCE, fence active!
    grace_timer.fire()
    snap = env.dispatch("sampler_job_get", {"job_id": job_id})["data"]
    assert snap["state"] == "outcome_unknown"
    assert snap["error"]["code"] == "export_cancel_grace_expired"
    assert env.adapter.output.has_active_fence() is True
    assert captured_stage["path"].exists()  # Staging NOT prematurely destroyed!

    # Read-only status/diagnostics KEEP WORKING while fenced
    st = env.dispatch("sampler_status")
    assert st["status"] == "success"
    assert st["data"]["busy"] is True
    assert st["data"]["native_operation_fence"]["active"] is True
    diag = env.dispatch("sampler_diagnostics")
    assert diag["status"] == "success"

    # Subsequent mutating operations are BLOCKED while fenced
    blocked = env.dispatch("sampler_asset_create", {"name": "NewOne", "creation": {"mode": "default"}})
    assert blocked["status"] == "error"
    assert blocked["error"]["code"] in ("native_operation_fence_active", "resync_required")

    # Late-success callback arrives AFTER grace expiry -> must NOT publish or change job state,
    # MUST release fence and stage dir!
    (captured_stage["path"] / "Brick.sbsar").write_bytes(b"FAKE_SBSAR_DATA_0123456789")
    ctrl.on_finished()
    env.flush()

    # Double-callback guard: second callback is safely ignored
    ctrl.on_finished()
    ctrl.on_failed()
    env.flush()

    assert env.adapter.output.has_active_fence() is False
    assert not (out_dir / "Brick.sbsar").exists()  # Never published after outcome_unknown!
    assert not captured_stage["path"].exists()  # Cleaned up after real native termination
    assert env.dispatch("sampler_job_get", {"job_id": job_id})["data"]["state"] == "outcome_unknown"
    assert len(env.adapter.output.late_reconciliations) == 1


def test_sam001_cancel_throws_document_change_and_compute_barrier_timeout(sampler_env, tmp_path):
    env = sampler_env
    asset = FakeAsset("Stone")
    env.api.assets.append(asset)
    env.api.selected_asset = asset
    out_dir = tmp_path / "out2"
    out_dir.mkdir()

    # 1. Cancel throws race
    def throw_cancel_handler(ctrl, kwargs):
        ctrl.cancel_behavior = "raise"
        return kwargs["path"]

    asset.export_handler = throw_cancel_handler
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    resp = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "Stone", "format": "sbsar", "timeout_seconds": 3},
    })
    job_id = resp["job_id"]
    env.timers[-1].fire()  # timeout -> cancel() throws -> immediate outcome_unknown + fence!
    snap = env.dispatch("sampler_job_get", {"job_id": job_id})["data"]
    assert snap["state"] == "outcome_unknown"
    assert snap["error"]["code"] == "export_cancel_outcome_unknown"
    assert env.adapter.output.has_active_fence() is True

    # Reconciling without verified_host_recovery is rejected
    op_id = env.adapter.output.fence_status()["operations"][0]["operation_id"]
    with pytest.raises(PreconditionError) as exc_info:
        env.adapter.output.reconcile_fence(op_id, verified_host_recovery=False)
    assert exc_info.value.code == "fence_recovery_unverified"
    # Reconciling with verified_host_recovery releases fence
    rec = env.adapter.output.reconcile_fence(op_id, verified_host_recovery=True, reason="process_restart_verified")
    assert rec["released"] is True
    assert env.adapter.output.has_active_fence() is False

    # Clear resync_required via status
    env.dispatch("sampler_status")

    # 2. Compute barrier has finite default 600s timeout and grace timer
    asset.export_handler = lambda ctrl, kwargs: kwargs["path"]
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    c_resp = env.dispatch("sampler_compute", {"asset": ref})
    assert c_resp["status"] == "accepted"
    assert c_resp["data"]["timeout_seconds"] == 600.0
    assert c_resp["data"]["cancel_grace_seconds"] == 15.0
    c_job = c_resp["job_id"]
    # Fire barrier timeout -> fires grace -> outcome_unknown
    env.timers[-1].fire()
    env.timers[-1].fire()
    assert env.dispatch("sampler_job_get", {"job_id": c_job})["data"]["state"] == "outcome_unknown"
    # Late callback clears fence
    asset.export_calls[-1]["controller"].on_canceled()
    env.flush()
    assert env.adapter.output.has_active_fence() is False
    env.dispatch("sampler_status")

    # 3. Document-change race during active export
    stage_box = {}
    def doc_race_handler(ctrl, kwargs):
        stage_box["dir"] = Path(kwargs["path"])
        return kwargs["path"]
    asset.export_handler = doc_race_handler
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    r3 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "DocRace", "format": "sbsar"},
    })
    j3 = r3["job_id"]
    ctrl3 = asset.export_calls[-1]["controller"]
    # Simulate external document change
    other_ssa = write_valid_zip(tmp_path / "other.ssa")
    env.api.project_path = str(other_ssa)
    env.ctx.sync_document(fingerprint=False)
    assert env.dispatch("sampler_job_get", {"job_id": j3})["data"]["state"] == "outcome_unknown"
    assert env.adapter.output.has_active_fence() is True
    # Late finish must NOT publish DocRace.sbsar and must clear fence
    (stage_box["dir"] / "DocRace.sbsar").write_bytes(b"FAKE_SBSAR_DATA_0123456789")
    ctrl3.on_finished()
    env.flush()
    assert not (out_dir / "DocRace.sbsar").exists()
    assert env.adapter.output.has_active_fence() is False


# ---------------------------------------------------------------------------
# SAM-002 / S01: Export Ownership, Manifest Verification, Atomic Publish
# ---------------------------------------------------------------------------


def test_sam002_rejects_unrelated_file_partial_set_empty_wrong_header_and_verifies_publish(sampler_env, tmp_path):
    env = sampler_env
    asset = FakeAsset("MatA", layers=[FakeLayer("Base", 0, output_usages=["basecolor", "roughness"])])
    env.api.assets.append(asset)
    env.api.selected_asset = asset
    out_dir = tmp_path / "export_out"
    out_dir.mkdir()

    # Case 1: Unrelated Other.png created in shared out_dir, nothing written to stage -> MUST FAIL!
    def unrelated_handler(ctrl, kwargs):
        write_png(out_dir / "Other.png")
        return kwargs["path"]

    asset.export_handler = unrelated_handler
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    r1 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "A", "format": "png", "channels": ["basecolor"]},
    })
    asset.export_calls[-1]["controller"].on_finished()
    env.flush()
    s1 = env.dispatch("sampler_job_get", {"job_id": r1["job_id"]})["data"]
    assert s1["state"] == "failed"
    assert s1["error"]["code"] == "export_output_verification_failed"
    assert "A_basecolor.png" in s1["data"]["missing_required"]

    # Case 2: Requested 2 channels, only 1 written (partial set) -> FAILS, nothing published!
    def partial_handler(ctrl, kwargs):
        write_png(Path(kwargs["path"]) / "A_basecolor.png", 16, 16)
        return kwargs["path"]

    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    asset.export_handler = partial_handler
    r2 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "A", "format": "png", "channels": ["basecolor", "roughness"]},
    })
    asset.export_calls[-1]["controller"].on_finished()
    env.flush()
    s2 = env.dispatch("sampler_job_get", {"job_id": r2["job_id"]})["data"]
    assert s2["state"] == "failed"
    assert "A_roughness.png" in s2["data"]["missing_required"]
    assert not (out_dir / "A_basecolor.png").exists()

    # Case 2b: Unexpected extra file written inside stage -> FAILS and does not publish!
    def extra_file_handler(ctrl, kwargs):
        write_png(Path(kwargs["path"]) / "A_basecolor.png", 16, 16)
        write_png(Path(kwargs["path"]) / "Other.png", 16, 16)
        return kwargs["path"]

    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    asset.export_handler = extra_file_handler
    r2b = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "A", "format": "png", "channels": ["basecolor"]},
    })
    asset.export_calls[-1]["controller"].on_finished()
    env.flush()
    s2b = env.dispatch("sampler_job_get", {"job_id": r2b["job_id"]})["data"]
    assert s2b["state"] == "failed"
    assert "Other.png" in s2b["data"]["unexpected"]
    assert not (out_dir / "A_basecolor.png").exists()

    # Case 3: JPG extension containing PNG magic bytes -> format_mismatch!
    def wrong_fmt_handler(ctrl, kwargs):
        write_png(Path(kwargs["path"]) / "A_basecolor.jpg", 16, 16)
        return kwargs["path"]

    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    asset.export_handler = wrong_fmt_handler
    r3 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "A", "format": "jpg", "channels": ["basecolor"]},
    })
    asset.export_calls[-1]["controller"].on_finished()
    env.flush()
    s3 = env.dispatch("sampler_job_get", {"job_id": r3["job_id"]})["data"]
    assert s3["state"] == "failed"
    assert any(m["reason"] == "format_mismatch" for m in s3["data"]["spec_mismatches"])

    # Case 4: Empty file -> FAILS!
    def empty_handler(ctrl, kwargs):
        (Path(kwargs["path"]) / "A_basecolor.png").write_bytes(b"")
        return kwargs["path"]

    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    asset.export_handler = empty_handler
    r4 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "A", "format": "png", "channels": ["basecolor"]},
    })
    asset.export_calls[-1]["controller"].on_finished()
    env.flush()
    assert env.dispatch("sampler_job_get", {"job_id": r4["job_id"]})["data"]["state"] == "failed"

    # Case 5: Valid subfolder=True export -> verifies header & dimensions, publishes atomically,
    # separates file_existence_and_signature vs resolution_channel_colorspace_verified vs asset_handoff_verified!
    def good_sub_handler(ctrl, kwargs):
        sub = Path(kwargs["path"]) / kwargs["name"]
        write_png(sub / "A_basecolor.png", 32, 16)
        write_png(sub / "A_roughness.png", 32, 16)
        return kwargs["path"]

    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    asset.export_handler = good_sub_handler
    r5 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {
            "path": str(out_dir), "name": "A", "format": "png", "subfolder": True,
            "channels": ["basecolor", "roughness"],
            "resolution": {"width": 32, "height": 16},
        },
    })
    asset.export_calls[-1]["controller"].on_finished()
    env.flush()
    s5 = env.dispatch("sampler_job_get", {"job_id": r5["job_id"]})["data"]
    assert s5["state"] == "succeeded"
    assert s5["data"]["file_existence_and_signature"] is True
    assert s5["data"]["resolution_channel_colorspace_verified"]["resolution_verified"] is True
    assert s5["data"]["resolution_channel_colorspace_verified"]["colorspace_verified"] is False
    assert s5["data"]["asset_handoff_verified"] is False
    assert (out_dir / "A" / "A_basecolor.png").is_file()
    assert (out_dir / "A" / "A_roughness.png").is_file()

    # Case 6: Overwrite=False blocks existing destination in preflight!
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    r6 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {
            "path": str(out_dir), "name": "A", "format": "png", "subfolder": True,
            "channels": ["basecolor"], "overwrite": False,
        },
    })
    assert r6["status"] == "error"
    assert r6["error"]["code"] == "overwrite_required"

    # Case 7: Disabled channel requested in preset -> rejected in preflight!
    disabled_preset = FakeResource("NoNormalPreset", disabled_channels=["normal"])
    env.api.export_presets.append(disabled_preset)
    presets = env.dispatch("sampler_catalog", {"kind": "export_presets"})["data"]["resources"]
    no_norm_ref = next(p["ref"] for p in presets if p["name"] == "NoNormalPreset")
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    r7 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "B", "format": "png", "channels": ["normal"], "preset": no_norm_ref},
    })
    assert r7["status"] == "error"
    assert r7["error"]["code"] == "export_disabled_channel_requested"

    # Case 8: Opaque preset without output_spec -> runs in isolated stage, refuses to claim success!
    opaque_ref = next(p["ref"] for p in presets if p["name"] == "OpaquePreset")
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    asset.export_handler = lambda ctrl, kwargs: (write_png(Path(kwargs["path"]) / "Mystery.png"), kwargs["path"])[1]
    r8 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "OpaqueOut", "format": "png", "preset": opaque_ref},
    })
    asset.export_calls[-1]["controller"].on_finished()
    env.flush()
    s8 = env.dispatch("sampler_job_get", {"job_id": r8["job_id"]})["data"]
    assert s8["state"] == "outcome_unknown"
    assert s8["error"]["code"] == "export_manifest_unverified"
    assert not (out_dir / "Mystery.png").exists()

    # Case 9: Non-isolated mode rejects non-empty directory
    env.dispatch("sampler_status")
    ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    r9 = env.dispatch("sampler_export", {
        "asset": ref,
        "options": {"path": str(out_dir), "name": "C", "format": "sbsar", "isolate_stage": False},
    })
    assert r9["status"] == "error"
    assert r9["error"]["code"] == "dedicated_empty_output_dir_required"


# ---------------------------------------------------------------------------
# SAM-003 & SAM-A03: Layer Replace Return/Witness, Ambiguity Guard, Flatten
# ---------------------------------------------------------------------------


def test_sam003_and_sam_a03_layer_replace_remove_flatten(sampler_env):
    env = sampler_env
    l0 = FakeLayer("Base", 0, FakeLayerType.layer_filter, presets=["Base"],
                   parameters=[FakeParameter("seed", FakeType.integer, 1)])
    l1 = FakeLayer("Grain", 1, FakeLayerType.layer_filter, presets=["Grain"], resource_id="grain_v1",
                   parameters=[FakeParameter("intensity", FakeType.float, 0.5)])
    asset = FakeAsset("Metal", layers=[l0, l1])
    env.api.assets.append(asset)
    env.api.selected_asset = asset

    asset_ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    layers = env.dispatch("sampler_layers_list", {"asset": asset_ref})["data"]
    grain_ref = layers[1]["ref"]
    gen_before = layers[1]["stack_generation"]
    filters = env.dispatch("sampler_catalog", {"kind": "filters"})["data"]["resources"]
    blur_ref = next(r["ref"] for r in filters if r["name"] == "Blur")
    grain_v2_ref = next(r["ref"] for r in filters if r["name"] == "Grain")

    # 1. replace_by_filter returns False + unchanged layer -> explicit no_change, handle preserved!
    l1.replace_behavior = "return_false"
    res_false = env.dispatch("sampler_layer_replace", {"layer": grain_ref, "kind": "filter", "resource": blur_ref})
    assert res_false["status"] == "error"
    assert res_false["changes_applied"] is False
    assert res_false["error"]["code"] == "layer_replace_no_change"
    assert res_false["data"]["original_handle_preserved"] is True
    assert res_false["data"]["stack_generation"] == gen_before
    # Original handle STILL works!
    still_ok = env.dispatch("sampler_layer_get", {"layer": grain_ref})
    assert still_ok["status"] == "success"
    assert still_ok["data"]["name"] == "Grain"

    # 2. replace_by_filter returns None + unchanged layer -> outcome_unknown, handle invalidated, resync required!
    l1.replace_behavior = "return_none_noop"
    res_none = env.dispatch("sampler_layer_replace", {"layer": grain_ref, "kind": "filter", "resource": blur_ref})
    assert res_none["status"] == "outcome_unknown"
    assert res_none["changes_applied"] == "unknown"
    assert res_none["error"]["code"] == "layer_replace_outcome_unknown"
    assert env.ctx.resync_required is True
    env.dispatch("sampler_status")  # resync

    # 3. Same-name different resource succeeds cleanly when witness proves new resource_id!
    asset_ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    grain_ref = env.dispatch("sampler_layers_list", {"asset": asset_ref})["data"][1]["ref"]
    filters = env.dispatch("sampler_catalog", {"kind": "filters"})["data"]["resources"]
    blur_ref = next(r["ref"] for r in filters if r["name"] == "Blur")
    grain_v2_ref = next(r["ref"] for r in filters if r["name"] == "Grain")
    l1.replace_behavior = "succeed"
    res_same_name = env.dispatch("sampler_layer_replace", {"layer": grain_ref, "kind": "filter", "resource": grain_v2_ref})
    assert res_same_name["status"] == "success"
    assert res_same_name["data"]["replacement_verified"] is True
    assert res_same_name["data"]["previous_handle_invalidated"] is True

    # 4. Material replace with wrong blend observed -> outcome_unknown!
    materials = env.dispatch("sampler_catalog", {"kind": "materials"})["data"]["resources"]
    steel_ref = next(r["ref"] for r in materials if r["name"] == "Steel")
    cur_l1 = asset._layers[1]
    cur_l1.replace_behavior = "wrong_blend"
    asset_ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    l1_ref = env.dispatch("sampler_layers_list", {"asset": asset_ref})["data"][1]["ref"]
    res_wrong = env.dispatch("sampler_layer_replace", {
        "layer": l1_ref, "kind": "material", "resource": steel_ref, "blend_mode": "multiply",
    })
    assert res_wrong["status"] == "outcome_unknown"
    assert res_wrong["error"]["code"] == "layer_replace_target_mismatch"
    env.dispatch("sampler_status")

    # 5. SAM-A03: Identical structural+parameter signature layers rejected BEFORE mutating in remove/replace/flatten!
    dup_a = FakeLayer("Dup", 0, FakeLayerType.layer_filter, presets=["Dup"],
                      parameters=[FakeParameter("amt", FakeType.float, 0.25)])
    dup_b = FakeLayer("Dup", 1, FakeLayerType.layer_filter, presets=["Dup"],
                      parameters=[FakeParameter("amt", FakeType.float, 0.25)])
    dup_asset = FakeAsset("DupAsset", layers=[dup_a, dup_b])
    env.api.assets.append(dup_asset)
    dup_asset_ref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "DupAsset")
    dup_layers = env.dispatch("sampler_layers_list", {"asset": dup_asset_ref})["data"]
    filters = env.dispatch("sampler_catalog", {"kind": "filters"})["data"]["resources"]
    blur_ref = next(r["ref"] for r in filters if r["name"] == "Blur")

    rem_amb = env.dispatch("sampler_layer_remove", {"layer": dup_layers[0]["ref"]})
    assert rem_amb["status"] == "error"
    assert rem_amb["error"]["code"] == "ambiguous_layer_target"
    assert len(dup_asset._layers) == 2  # Never mutated!

    rep_amb = env.dispatch("sampler_layer_replace", {"layer": dup_layers[0]["ref"], "kind": "filter", "resource": blur_ref})
    assert rep_amb["status"] == "error"
    assert rep_amb["error"]["code"] == "ambiguous_layer_target"

    flat_amb = env.dispatch("sampler_flatten", {"layer": dup_layers[0]["ref"], "confirm_destructive": True})
    assert flat_amb["status"] == "error"
    assert flat_amb["error"]["code"] == "ambiguous_layer_target"

    # 6. Same-name layers with DIFFERENT parameter values ARE disambiguated and safely removed!
    dup_b.parameters[0].value = 0.75
    dup_layers = env.dispatch("sampler_layers_list", {"asset": dup_asset_ref})["data"]
    rem_ok = env.dispatch("sampler_layer_remove", {"layer": dup_layers[0]["ref"]})
    assert rem_ok["status"] == "success"
    assert rem_ok["data"]["remaining_structure_verified"] is True
    assert len(dup_asset._layers) == 1
    assert dup_asset._layers[0].parameters[0].value == 0.75

    # 7. Flatten separates structure_readback_verified vs pixel_bake_verified=False
    top_f = FakeLayer("Top", 1, FakeLayerType.layer_filter, presets=["Top"])
    top_f._asset = dup_asset
    dup_asset._layers.append(top_f)
    dup_asset_ref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "DupAsset")
    flat_ok = env.dispatch("sampler_flatten", {"asset": dup_asset_ref, "confirm_destructive": True})
    assert flat_ok["status"] == "success"
    assert flat_ok["data"]["structure_readback_verified"] is True
    assert flat_ok["data"]["pixel_bake_verified"] is False
    assert flat_ok["data"]["reopen_persistence_verified"] is False


# ---------------------------------------------------------------------------
# SAM-004: Asset Selection Independent Verification & Protection
# ---------------------------------------------------------------------------


def test_sam004_asset_select_never_returns_previous_and_protects_followup_edits(sampler_env):
    env = sampler_env
    a1 = FakeAsset("Alpha")
    a2 = FakeAsset("Beta")
    env.api.assets.extend([a1, a2])
    env.api.selected_asset = a1

    assets = env.dispatch("sampler_assets_list")["data"]
    beta_ref = next(a["ref"] for a in assets if a["name"] == "Beta")

    # 1. select_asset returns False and stays on Alpha -> explicit error, never returns Alpha as success!
    env.api.select_behavior = "return_false_keep_prev"
    r1 = env.dispatch("sampler_asset_select", {"asset": beta_ref})
    assert r1["status"] == "error"
    assert r1["changes_applied"] is False
    assert r1["error"]["code"] == "asset_select_rejected"
    assert r1["data"]["observed_sdk_asset"] == "Alpha"
    assert env.api.select_calls == 1  # No auto-reclick!

    # 2. select_asset returns None and stays on Alpha -> outcome_unknown & blocks subsequent mutating edit!
    env.api.select_behavior = "return_none_keep_prev"
    r2 = env.dispatch("sampler_asset_select", {"asset": beta_ref})
    assert r2["status"] == "outcome_unknown"
    assert r2["changes_applied"] == "unknown"
    assert r2["error"]["code"] == "asset_select_mismatch"
    assert env.ctx.resync_required is True
    # Subsequent edit is blocked by resync_required so it cannot hit Alpha!
    edit_blocked = env.dispatch("sampler_asset_update", {"asset": beta_ref, "name": "BetaRenamed"})
    assert edit_blocked["status"] == "error"
    assert edit_blocked["error"]["code"] == "resync_required"
    env.dispatch("sampler_status")

    # 3. Selection becomes None -> outcome_unknown
    env.api.select_behavior = "return_none_clear"
    beta_ref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "Beta")
    r3 = env.dispatch("sampler_asset_select", {"asset": beta_ref})
    assert r3["status"] == "outcome_unknown"
    assert r3["error"]["code"] == "asset_select_mismatch"
    env.dispatch("sampler_status")

    # 4. SDK matches Beta, but UI viewport header shows Alpha -> ui_sdk_mismatch!
    env.api.select_behavior = "succeed"
    env.ui_state["witness_mode"] = "active"
    env.ui_state["displayed_name"] = "Alpha"
    beta_ref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "Beta")
    r4 = env.dispatch("sampler_asset_select", {"asset": beta_ref})
    assert r4["status"] == "outcome_unknown"
    assert r4["error"]["code"] == "asset_select_ui_sdk_mismatch"
    env.dispatch("sampler_status")

    # 5. Both SDK and UI witness agree -> verified success!
    env.ui_state["displayed_name"] = "Beta"
    beta_ref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "Beta")
    r5 = env.dispatch("sampler_asset_select", {"asset": beta_ref})
    assert r5["status"] == "success"
    assert r5["data"]["name"] == "Beta"
    assert r5["data"]["selection_verified"] is True
    assert r5["data"]["sdk_selection_verified"] is True
    assert r5["data"]["ui_witness_verified"] is True


# ---------------------------------------------------------------------------
# SAM-005: Aggregate vs Per-Image Usage Verification & Pixel Probe
# ---------------------------------------------------------------------------


def test_sam005_usage_verification_separation_and_pixel_probe(sampler_env, tmp_path):
    from sampler_mcp_host.assets import verify_channel_pixel_probe

    env = sampler_env
    asset = FakeAsset("PbrTex")
    env.api.assets.append(asset)
    env.api.selected_asset = asset

    col_png = write_png(tmp_path / "albedo.png", 16, 16, rgb=(240, 20, 10))
    rough_png = write_png(tmp_path / "rough.png", 16, 16, rgb=(30, 220, 40))

    asset_ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    r1 = env.dispatch("sampler_textures_import", {
        "asset": asset_ref,
        "textures": {"basecolor": str(col_png), "roughness": str(rough_png)},
    })
    assert r1["status"] == "success"
    binding = r1["data"]["texture_usage_binding"]
    assert binding["verified_aggregate"] is True
    assert binding["per_image_verified"] is False
    assert binding["verified"] is False
    assert binding["verification_scope"] == "aggregate_channel_set_only"

    # Mock False return from update_image_output_usage -> partial failure with no retry / no rollback!
    asset2 = FakeAsset("PbrFail")
    def fail_import(files, **kwargs):
        layer = FakeLayer("TexFail", 0, FakeLayerType.layer_image_import,
                          image_names=[Path(p).stem for p in files.values()],
                          output_usages=["basecolor", "roughness"], asset=asset2)
        layer.usage_update_behavior = "return_false"
        asset2._layers.append(layer)
        return layer
    asset2.import_textures = fail_import
    env.api.assets.append(asset2)
    ref2 = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "PbrFail")
    r2 = env.dispatch("sampler_textures_import", {
        "asset": ref2,
        "textures": {"basecolor": str(col_png), "roughness": str(rough_png)},
    })
    assert r2["status"] == "partial_failure"
    assert r2["error"]["code"] == "texture_usage_binding_partial_failure"
    assert r2["error"]["data"]["rollback_performed"] is False
    assert r2["error"]["data"]["automatic_retry_performed"] is False
    assert r2["error"]["data"]["cause"]["code"] == "texture_usage_native_rejected"
    env.dispatch("sampler_status")

    # Pixel probe catches swapped channels!
    swapped_probe = verify_channel_pixel_probe(
        {"basecolor": rough_png, "roughness": col_png},
        {"basecolor": {"rgb": (240, 20, 10)}, "roughness": {"rgb": (30, 220, 40)}},
    )
    assert swapped_probe["per_image_verified"] is False
    assert len(swapped_probe["swaps_detected"]) == 2

    # Pixel probe verifies correctly mapped channels!
    good_probe = verify_channel_pixel_probe(
        {"basecolor": col_png, "roughness": rough_png},
        {"basecolor": {"rgb": (240, 20, 10)}, "roughness": {"rgb": (30, 220, 40)}},
    )
    assert good_probe["per_image_verified"] is True
    assert good_probe["verification_scope"] == "channel_pixel_probe_verified"
    assert good_probe["swaps_detected"] == []

    # Direct sampler_image_output_usage inspects False return and separates aggregate vs per-image
    asset_ref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "PbrTex")
    img_layer_ref = env.dispatch("sampler_layers_list", {"asset": asset_ref})["data"][0]["ref"]
    asset._layers[0].usage_update_behavior = "return_false"
    r_iu_false = env.dispatch("sampler_image_output_usage", {
        "layer": img_layer_ref, "image_name": "albedo", "usage": "normal",
    })
    assert r_iu_false["status"] == "error"
    assert r_iu_false["changes_applied"] is False
    assert r_iu_false["error"]["code"] == "image_output_usage_rejected"
    assert r_iu_false["data"]["per_image_verified"] is False


# ---------------------------------------------------------------------------
# SAM-A01 / S05: SaveObservation, No-Op Save, Save Fence, Reopen Verification
# ---------------------------------------------------------------------------


def test_sam_a01_save_observation_noop_timeout_fence_and_reopen(sampler_env, tmp_path, monkeypatch):
    from sampler_mcp_host.project import verify_reopen_comparison

    env = sampler_env
    # 1. Clean no-op save (dirty_before=False, dirty_after=False, unchanged mtime/size) succeeds!
    env.ui_state["dirty"] = False
    r_noop = env.dispatch("sampler_project_save")
    assert r_noop["status"] == "accepted"
    j_noop = r_noop["job_id"]
    save_timer = env.timers[-1]
    save_timer.fire()
    save_timer.fire()
    s_noop = env.dispatch("sampler_job_get", {"job_id": j_noop})["data"]
    assert s_noop["state"] == "succeeded"
    assert s_noop["data"]["no_op_save_observed"] is True
    assert s_noop["data"]["file_stable_observed"] is True
    assert s_noop["data"]["durability"] == "unknown"
    assert s_noop["data"]["production_persistence_verified"] is False
    assert s_noop["data"]["create_vs_replace"] == "replace"
    assert s_noop["data"]["ssa_structure_checked"] is True

    # 2. Save-as create new file with dirty=None -> file_stable_observed=True, native_save_completed="unknown",
    # persistence_verified=False!
    new_ssa = tmp_path / "brand_new.ssa"
    env.ui_state["dirty"] = None

    def write_ssa(dest):
        write_valid_zip(dest, {"doc.json": b'{"v":1}'})
        env.api.project_path = dest

    env.api.save_handler = write_ssa
    r_save_as = env.dispatch("sampler_project_save_as", {"path": str(new_ssa)})
    assert r_save_as["status"] == "accepted"
    j_sa = r_save_as["job_id"]
    t_sa = env.timers[-1]
    t_sa.fire()
    t_sa.fire()
    t_sa.fire()
    s_sa = env.dispatch("sampler_job_get", {"job_id": j_sa})["data"]
    assert s_sa["state"] == "succeeded"
    assert s_sa["data"]["create_vs_replace"] == "create"
    assert s_sa["data"]["file_stable_observed"] is True
    assert s_sa["data"]["native_save_completed"] == "unknown"
    assert s_sa["data"]["durability"] == "unknown"
    assert s_sa["data"]["persistence_verified"] is False
    assert s_sa["data"]["production_persistence_verified"] is False
    assert s_sa["data"]["ssa_signature"]["container"] == "zip_archive"
    assert s_sa["data"]["ssa_signature"]["internal_ssa_schema_verified"] is False

    # 3. Save timeout -> outcome_unknown (NOT saved:False!), fences conflicting open/save while allowing reads!
    env.api.save_handler = lambda dest: None  # never writes
    env.adapter.project.save_timeout_seconds = 0.0
    r_to = env.dispatch("sampler_project_save")
    j_to = r_to["job_id"]
    env.timers[-1].fire()
    s_to = env.dispatch("sampler_job_get", {"job_id": j_to})["data"]
    assert s_to["state"] == "outcome_unknown"
    assert s_to["data"]["saved"] == "unknown"
    assert s_to["data"]["save_fence_active"] is True
    assert env.adapter.project.has_uncertain_save_fence() is True

    # Read-only status & project_get still allowed!
    assert env.dispatch("sampler_status")["status"] == "success"
    assert env.dispatch("sampler_project_get")["status"] == "success"

    # Conflicting follow-up open/save is blocked by save fence!
    blocked_open = env.dispatch("sampler_project_open", {"path": str(env.proj_file), "discard_current": True})
    assert blocked_open["status"] == "error"
    assert blocked_open["error"]["code"] == "save_outcome_fence_active"

    # Explicit verified reconciliation clears save fence
    env.adapter.project.reconcile_save_fence(verified=True, reason="manual_check")
    assert env.adapter.project.has_uncertain_save_fence() is False

    # 4. Reopen comparison helper promotes persistence_verified ONLY when snapshots match
    snap_a = {"assets": [{"name": "Wood", "material_model": "openpbr", "layers": ["Base"], "metadata": {}, "parameters": {"r": 0.5}}]}
    snap_b = {"assets": [{"name": "Wood", "material_model": "openpbr", "layers": ["Base"], "metadata": {}, "parameters": {"r": 0.5}}]}
    snap_diff = {"assets": [{"name": "Wood", "material_model": "openpbr", "layers": ["Base"], "metadata": {}, "parameters": {"r": 0.9}}]}
    assert verify_reopen_comparison(snap_a, snap_b)["production_persistence_verified"] is True
    assert verify_reopen_comparison(snap_a, snap_diff)["production_persistence_verified"] is False


# ---------------------------------------------------------------------------
# SAM-A02 / S04 / S07: Batch Collisions, Durable WorkflowStore Resume, S07 Barrier Skip
# ---------------------------------------------------------------------------


def test_sam_a02_s04_s07_batch_collisions_durable_resume_and_barrier_skip(sampler_env, tmp_path):
    env = sampler_env
    img1 = write_png(tmp_path / "wood.png", 32, 16)
    img2 = write_png(tmp_path / "stone.png", 32, 16)
    out_dir = tmp_path / "batch_out"
    out_dir.mkdir()

    # 1. SAM-A02: Preflight collision matrix rejects BEFORE starting item 0!
    # 1a. Duplicate asset_name
    r_dup_name = env.dispatch("sampler_batch_materials", {
        "items": [
            {"asset_name": "Same", "images": [str(img1)]},
            {"asset_name": "Same", "images": [str(img2)]},
        ],
    })
    assert r_dup_name["status"] == "error"
    assert r_dup_name["error"]["code"] == "batch_preflight_collision"
    assert len(env.api.assets) == 0  # Item 0 was NEVER created!

    # 1b. metadata.name rename collision + export footprint collision + save_path collision
    save_ssa = tmp_path / "shared_save.ssa"
    r_coll = env.dispatch("sampler_batch_materials", {
        "items": [
            {
                "asset_name": "Item1", "images": [str(img1)],
                "metadata": {"name": "Renamed"},
                "save_path": str(save_ssa),
                "exports": [{"path": str(out_dir), "name": "SharedOut", "format": "sbsar"}],
            },
            {
                "asset_name": "Item2", "images": [str(img2)],
                "metadata": {"name": "Renamed"},
                "save_path": str(save_ssa),
                "exports": [{"path": str(out_dir), "name": "SharedOut", "format": "sbsar"}],
            },
        ],
    })
    assert r_coll["status"] == "error"
    assert r_coll["error"]["code"] == "batch_preflight_collision"
    kinds = {c["kind"] for c in r_coll["error"]["data"]["collisions"]}
    assert {"metadata_rename_collision", "save_path_collision", "export_file_collision"}.issubset(kinds)
    assert len(env.api.assets) == 0

    # 2. S07: Final verified native export skips redundant intermediate PNG compute barrier!
    def auto_sbsar_create(name, select_asset=True, **kwargs):
        a = FakeAsset(name, model=kwargs.get("model", FakeMaterialModel.openpbr))
        def exp(ctrl, kw):
            (Path(kw["path"]) / f"{kw['name']}.sbsar").write_bytes(b"VALID_SBSAR_ARCHIVE_1234567890")
            ctrl.on_finished()
            return kw["path"]
        a.export_handler = exp
        env.api.assets.append(a)
        env.api.selected_asset = a
        return a

    env.api.create_asset = auto_sbsar_create
    r_s07 = env.dispatch("sampler_material_from_images", {
        "asset_name": "FastMat",
        "images": [str(img1)],
        "exports": [{"path": str(out_dir), "name": "FastMat", "format": "sbsar"}],
    })
    assert r_s07["status"] == "accepted"
    assert r_s07["data"]["intermediate_png_barrier_skipped"] is True
    env.flush()
    j_s07 = env.dispatch("sampler_job_get", {"job_id": r_s07["job_id"]})["data"]
    assert j_s07["state"] == "succeeded"
    assert j_s07["data"]["intermediate_png_barrier_skipped"] is True
    assert j_s07["data"]["compute_barrier_mode"] == "subsumed_by_verified_native_export"
    fast_asset = next(a for a in env.api.assets if a.name == "FastMat")
    # Only ONE export_material call (the final sbsar export), ZERO temporary PNG barrier calls!
    assert len(fast_asset.export_calls) == 1
    assert fast_asset.export_calls[0]["kwargs"]["format"] == FakeMaterialExportFormat.sbsar

    # Compute-only (no exports) STILL runs temporary PNG compute barrier!
    def auto_png_create(name, select_asset=True, **kwargs):
        a = FakeAsset(name, model=kwargs.get("model", FakeMaterialModel.openpbr))
        def exp(ctrl, kw):
            write_png(Path(kw["path"]) / f"{kw['name']}.png", 8, 8)
            ctrl.on_finished()
            return kw["path"]
        a.export_handler = exp
        env.api.assets.append(a)
        env.api.selected_asset = a
        return a

    env.api.create_asset = auto_png_create
    r_co = env.dispatch("sampler_material_from_images", {"asset_name": "ComputeOnly", "images": [str(img1)]})
    env.flush()
    j_co = env.dispatch("sampler_job_get", {"job_id": r_co["job_id"]})["data"]
    assert j_co["state"] == "succeeded"
    assert j_co["data"]["intermediate_png_barrier_skipped"] is False
    assert j_co["data"]["compute_barrier_mode"] == "temporary_png_export_barrier"

    # 3. S04: Durable WorkflowStore batch persistence & restart-safe resume!
    journal = tmp_path / "batch_journal.sqlite"
    img3 = write_png(tmp_path / "brick.png", 16, 16)
    call_count = {"n": 0}

    def batch_create(name, select_asset=True, **kwargs):
        a = FakeAsset(name, model=kwargs.get("model", FakeMaterialModel.openpbr))
        call_count["n"] += 1
        def exp(ctrl, kw):
            if name == "BatchFail2":
                ctrl.on_failed()
                return kw["path"]
            (Path(kw["path"]) / f"{kw['name']}.sbsar").write_bytes(b"VALID_SBSAR_ARCHIVE_1234567890")
            ctrl.on_finished()
            return kw["path"]
        a.export_handler = exp
        env.api.assets.append(a)
        env.api.selected_asset = a
        return a

    env.api.create_asset = batch_create
    r_b = env.dispatch("sampler_batch_materials", {
        "journal_path": str(journal),
        "on_error": "stop",
        "items": [
            {"asset_name": "BatchOk1", "images": [str(img1)], "exports": [{"path": str(out_dir), "name": "BatchOk1", "format": "sbsar"}]},
            {"asset_name": "BatchFail2", "images": [str(img2)], "exports": [{"path": str(out_dir), "name": "BatchFail2", "format": "sbsar"}]},
            {"asset_name": "BatchPending3", "images": [str(img3)], "exports": [{"path": str(out_dir), "name": "BatchPending3", "format": "sbsar"}]},
        ],
    })
    assert r_b["status"] == "accepted"
    batch_id = r_b["data"]["batch_id"]
    env.flush()
    b_state = env.dispatch("sampler_batch_get", {"batch_id": batch_id})["data"]
    assert b_state["state"] == "partial_failure"
    assert [it["state"] for it in b_state["items"]] == ["succeeded", "failed", "not_started"]

    # Simulate restart by clearing in-memory batches completely!
    env.adapter.workflows.batches.clear()
    env.adapter.workflows.batch_inputs.clear()

    # Modifying input file on disk invalidates durable resume!
    img3_orig = img3.read_bytes()
    img3.write_bytes(make_png_bytes(16, 16, rgb=(1, 2, 3)))
    r_changed = env.dispatch("sampler_batch_resume", {"batch_id": batch_id, "journal_path": str(journal)})
    assert r_changed["status"] == "error"
    assert r_changed["error"]["code"] == "workflow_inputs_changed"

    # Restore input file; attempting to resume failed item 1 is rejected!
    img3.write_bytes(img3_orig)
    r_bad_idx = env.dispatch("sampler_batch_resume", {
        "batch_id": batch_id, "journal_path": str(journal), "indices": [1],
    })
    assert r_bad_idx["status"] == "error"
    assert r_bad_idx["error"]["code"] == "batch_resume_item_ineligible"

    # Default durable resume runs ONLY never-started item 2 (BatchPending3), never duplicating BatchOk1!
    r_resumed = env.dispatch("sampler_batch_resume", {"batch_id": batch_id, "journal_path": str(journal)})
    assert r_resumed["status"] == "accepted"
    assert r_resumed["data"]["resumed_from"]["indices"] == [2]
    assert r_resumed["data"]["resumed_from"]["mode"] == "durable_journal"
    env.flush()
    assert (out_dir / "BatchPending3.sbsar").is_file()
    assert sum(1 for a in env.api.assets if a.name == "BatchOk1") == 1

    # Durable batch with an unresolved blocked_unknown stage refuses resume (never resets unknown -> not_started!)
    unknown_journal = tmp_path / "unknown_journal.sqlite"
    u_store = WorkflowStore(unknown_journal)
    try:
        u_items = [{"asset_name": "Unk1", "images": [str(img1)]}, {"asset_name": "Unk2", "images": [str(img2)]}]
        from sampler_mcp_host.workflows import _normalize_durable_item, _compute_spec_digest
        u_store.prepare_run(
            "sampler",
            {"items": [_normalize_durable_item(i) for i in u_items], "raw_items": u_items},
            _compute_spec_digest(u_items),
            [{"stage_id": "item_0", "kind": "material_item"}, {"stage_id": "item_1", "kind": "material_item"}],
            run_id="run-unknown-1",
        )
        att = u_store.claim_stage("run-unknown-1", "item_0", "sampler_batch")
        u_store.record_intent(att["attempt_id"], "req-0", "digest-0", {"asset_name": "Unk1"})
        u_store.record_receipt(att["attempt_id"], {"status": "outcome_unknown", "changes_applied": "unknown"}, terminal=True, state="blocked_unknown")
    finally:
        u_store.close()
    r_unk = env.dispatch("sampler_batch_resume", {"batch_id": "run-unknown-1", "journal_path": str(unknown_journal)})
    assert r_unk["status"] == "error"
    assert r_unk["error"]["code"] == "batch_recovery_required"


# ---------------------------------------------------------------------------
# SAM-A04 / S03: Parameters Readback, Resolution/Units, Tiling/Clone/Crop Evidence Layers
# ---------------------------------------------------------------------------


def test_sam_a04_s03_parameters_units_resolution_and_evidence_layers(sampler_env, tmp_path):
    from sampler_mcp_host.native import normalize_physical_size_meters, physical_size, resolution_options

    env = sampler_env
    # 1. Parameters: silent clamp detected, write-only applied_unverified, workflow consumes it!
    p_clamp = FakeParameter("roughness", FakeType.float, 0.5, clamp_to=0.2, min_value=0.0, max_value=1.0)
    p_wo = FakeParameter("secret_seed", FakeType.integer, 7, write_only=True, min_value=0, max_value=100)
    p_ok = FakeParameter("scale", FakeType.float, 1.0, min_value=0.0, max_value=10.0)
    layer = FakeLayer("FilterA", 0, FakeLayerType.layer_filter, parameters=[p_clamp, p_wo, p_ok])
    asset = FakeAsset("ParamMat", layers=[layer])
    env.api.assets.append(asset)
    env.api.selected_asset = asset

    asset_ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    layer_ref = env.dispatch("sampler_layers_list", {"asset": asset_ref})["data"][0]["ref"]

    # Exact float succeeds
    r_ok = env.dispatch("sampler_parameter_set", {
        "layer": layer_ref, "path": ["scale"], "value": {"kind": "float", "value": 2.5},
    })
    assert r_ok["status"] == "success"
    assert r_ok["data"]["value_verified"] is True
    assert r_ok["data"]["applied_unverified"] is False

    # Silent clamp fails with parameter_value_mismatch!
    layer_ref = env.dispatch("sampler_layers_list", {"asset": env.dispatch("sampler_assets_list")["data"][0]["ref"]})["data"][0]["ref"]
    r_clamp = env.dispatch("sampler_parameter_set", {
        "layer": layer_ref, "path": ["roughness"], "value": {"kind": "float", "value": 0.8},
    })
    assert r_clamp["status"] == "partial_failure"
    assert r_clamp["error"]["code"] == "parameter_value_mismatch"
    assert r_clamp["error"]["data"]["expected"] == 0.8
    assert r_clamp["error"]["data"]["actual"] == 0.2
    env.dispatch("sampler_status")

    # Workflow consumes parameter_value_mismatch on silent clamp!
    clamp_img = write_png(tmp_path / "clamp_src.png", 16, 16)
    def clamp_create(name, select_asset=True, **kwargs):
        a = FakeAsset(name, model=kwargs.get("model", FakeMaterialModel.openpbr))
        def imp(files, **kw):
            l = FakeLayer("Img", 0, FakeLayerType.layer_image_import, image_names=["clamp_src"],
                          parameters=[FakeParameter("roughness", FakeType.float, 0.5, clamp_to=0.1)], asset=a)
            a._layers.append(l)
            return l
        a.import_images = imp
        env.api.assets.append(a)
        env.api.selected_asset = a
        return a
    orig_create = env.api.create_asset
    env.api.create_asset = clamp_create
    r_wf_clamp = env.dispatch("sampler_material_from_images", {
        "asset_name": "ClampWf",
        "images": [str(clamp_img)],
        "parameters": [{"path": ["roughness"], "value": {"kind": "float", "value": 0.9}}],
    })
    env.flush()
    s_wf_clamp = env.dispatch("sampler_job_get", {"job_id": r_wf_clamp["job_id"]})["data"]
    assert s_wf_clamp["state"] == "failed"
    assert s_wf_clamp["error"]["code"] == "parameter_value_mismatch"
    env.api.create_asset = orig_create

    # Write-only non-required returns applied_unverified=True
    layer_ref = env.dispatch("sampler_layers_list", {"asset": env.dispatch("sampler_assets_list")["data"][0]["ref"]})["data"][0]["ref"]
    r_wo = env.dispatch("sampler_parameter_set", {
        "layer": layer_ref, "path": ["secret_seed"], "value": {"kind": "int", "value": 42},
    })
    assert r_wo["status"] == "success"
    assert r_wo["data"]["applied_unverified"] is True
    assert r_wo["data"]["value_verified"] is False

    # Write-only required parameter raises parameter_applied_unverified
    with pytest.raises(HostError) as wo_err:
        env.adapter.parameters.assign_verified(env.ctx, layer, {
            "path": ["secret_seed"], "value": {"kind": "int", "value": 42}, "required": True,
        })
    assert wo_err.value.code == "parameter_applied_unverified"

    # 2. Physical size normalization (m / cm / mm / in -> meters -> native cm) & unitless rejected
    assert normalize_physical_size_meters({"width": 100, "height": 50, "unit": "cm"}) == (1.0, 0.5, 0.0)
    assert physical_size({"width": 1000, "height": 500, "unit": "mm"}) == (100.0, 50.0, 0.0)
    assert physical_size({"width": 10, "height": 5, "unit": "in"}) == (25.4, 12.7, 0.0)
    assert physical_size({"width": 1.5, "height": 2.0, "unit": "m"}) == (150.0, 200.0, 0.0)
    with pytest.raises(PreconditionError) as unit_err:
        physical_size({"width": 10, "height": 10})
    assert unit_err.value.code == "physical_size_unit"

    # 3. Rectangular source image preserves aspect ratio instead of forcing 2048x2048!
    rect_png = write_png(tmp_path / "rect.png", width=1024, height=512)
    _, import_kw = env.adapter.assets.prepare_import({"images": [str(rect_png)], "import_mode": "image_to_material_AI_powered"})
    assert import_kw["resolution_options"].document_resolution == (1024, 512)
    # Output spec overrides default 2K square
    ro_spec = resolution_options(env.api, output_spec={"entries": [{"key": "c", "relative_path": "c.png", "width": 4096, "height": 2048}]})
    assert ro_spec.document_resolution == (4096, 2048)

    # 4. Tiling / ClonePatch / Crop expose separated evidence layers & reject unprobed host version
    tiling_layer = FakeLayer("Tiling", 0, FakeLayerType.layer_filter, presets=["Tiling"],
                             output_usages=["basecolor", "normal", "height"],
                             parameters=[
                                 FakeParameter("matrix", FakeType.float4, (1.0, 0.0, 0.0, 1.0), min_value=0.0, max_value=2.0),
                                 FakeParameter("offset", FakeType.float2, (0.0, 0.0), min_value=0.0, max_value=1.0),
                                 FakeParameter("edge_threshold", FakeType.float, 0.5, min_value=0.0, max_value=1.0),
                                 FakeParameter("edge_blur", FakeType.float, 0.1, min_value=0.0, max_value=2.0),
                                 FakeParameter("edge_smoothness", FakeType.float, 0.2, min_value=0.0, max_value=2.0),
                                 FakeParameter("edge_use_threshold_per_channel", FakeType.integer, 0, widget=FakeWidget.toggle_button),
                                 FakeParameter("detect_edges", FakeType.integer, 1, widget=FakeWidget.toggle_button),
                             ])
    t_asset = FakeAsset("TilingAsset", layers=[tiling_layer])
    env.api.assets.append(t_asset)
    t_aref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "TilingAsset")
    t_lref = env.dispatch("sampler_layers_list", {"asset": t_aref})["data"][0]["ref"]
    t_get = env.dispatch("sampler_tiling_get", {"layer": t_lref})["data"]
    assert t_get["evidence_layers"] == {
        "settings_readback_verified": True,
        "native_ui_commit_verified": False,
        "pointer_event_delivered": False,
        "render_pixel_parity_verified": False,
        "save_reopen_verified": False,
    }

    crop_layer = FakeLayer("Crop", 0, FakeLayerType.layer_filter, presets=["Crop"],
                           output_usages=["output_resolution"],
                           parameters=[
                               FakeParameter("matrix", FakeType.float4, (1.0, 0.0, 0.0, 1.0)),
                               FakeParameter("offset", FakeType.float2, (0.0, 0.0)),
                               FakeParameter("filtering", FakeType.integer, 0, enum_map={"Bilinear": 0, "Nearest": 1}),
                               FakeParameter("advanced", FakeType.integer, 0, widget=FakeWidget.toggle_button),
                           ])
    c_asset = FakeAsset("CropAsset", layers=[crop_layer])
    env.api.assets.append(c_asset)
    c_aref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "CropAsset")
    c_lref = env.dispatch("sampler_layers_list", {"asset": c_aref})["data"][0]["ref"]
    c_get = env.dispatch("sampler_crop_get", {"layer": c_lref})["data"]
    assert c_get["settings_readback_verified"] is True
    assert c_get["render_pixel_parity_verified"] is False
    assert c_get["save_reopen_verified"] is False

    # ClonePatch & CloneBrushUI evidence layers verified
    from sampler_mcp_host.clone_patch import ClonePatchService
    from sampler_mcp_host.ui_clone_patch import CloneBrushUIService
    cp_res = ClonePatchService.result({"src_position": [0.1, 0.1]})
    assert cp_res["evidence_layers"]["settings_readback_verified"] is True
    assert cp_res["evidence_layers"]["render_pixel_parity_verified"] is False
    assert cp_res["evidence_layers"]["save_reopen_verified"] is False
    cb_scope = CloneBrushUIService.scope(settings_readback=True, pointer_delivered=True)
    assert cb_scope["evidence_layers"]["pointer_event_delivered"] is True
    assert cb_scope["evidence_layers"]["render_pixel_parity_verified"] is False
    assert cb_scope["evidence_layers"]["save_reopen_verified"] is False

    # Live-verified Sampler 6.1.0 / 6.1.0.0 profile is allowed (including 6.1.0.0 empty output_usages),
    # while unprobed versions (e.g. 6.2.0 / 6.9.0) remain strictly rejected before any mutation!
    env.app._version = "6.1.0.0"
    tiling_layer.output_usages = []
    crop_layer.output_usages = []
    assert env.dispatch("sampler_tiling_get", {"layer": t_lref})["status"] == "success"
    assert env.dispatch("sampler_crop_get", {"layer": c_lref})["status"] == "success"
    # Even on 6.1.0.0, ImageAutoTiling (has scan1) and legacy Crop (missing matrix/offset) stay rejected!
    tiling_layer.parameters.append(FakeParameter("scan1", FakeType.float, 0.0))
    assert env.dispatch("sampler_tiling_get", {"layer": t_lref})["error"]["code"] == "tiling_parameter_profile"
    tiling_layer.parameters.pop()

    env.app._version = "6.2.0"
    t_unprobed = env.dispatch("sampler_tiling_get", {"layer": t_lref})
    assert t_unprobed["status"] == "error"
    assert t_unprobed["error"]["code"] == "tiling_host_version_unprobed"
    c_unprobed = env.dispatch("sampler_crop_get", {"layer": c_lref})
    assert c_unprobed["status"] == "error"
    assert c_unprobed["error"]["code"] == "crop_host_version_unprobed"


# ---------------------------------------------------------------------------
# SAM-A05 / S06: USD OS Profile Preflight & USD/USDA/USDZ Artifact Inspection
# ---------------------------------------------------------------------------


def test_sam_a05_s06_usd_os_preflight_and_artifact_inspection(sampler_env, tmp_path, monkeypatch):
    from sampler_mcp_host import ui_export

    env = sampler_env

    # 1. S06: Non-Windows rejected BEFORE clicking any control!
    with pytest.raises(PreconditionError) as os_err:
        ui_export.check_ui_export_os_profile("posix")
    assert os_err.value.code == "unsupported_ui_profile"
    assert os_err.value.data["ui_clicked"] is False

    # Also verified via ExportUIService.submit() directly when os.name is posix
    monkeypatch.setattr(ui_export.os, "name", "posix")
    with pytest.raises(PreconditionError) as submit_err:
        env.adapter.ui.exports.submit(env.ctx, {
            "asset": {}, "control": {}, "format": "usda", "name": "Test", "path": str(tmp_path),
        })
    assert submit_err.value.code == "unsupported_ui_profile"
    monkeypatch.setattr(ui_export.os, "name", "nt")

    # 2. SAM-A05: Empty USDA rejected
    empty_usda = tmp_path / "empty.usda"
    empty_usda.write_bytes(b"")
    res_empty = ui_export.inspect_usd_artifact(empty_usda)
    assert res_empty["valid"] is False
    assert "empty_file" in res_empty["errors"]

    # 3. Valid USDA with texture dependency, colorspace, UsdShade material, and valid binding
    write_png(tmp_path / "wood_basecolor.png", 8, 8)
    valid_usda = tmp_path / "wood.usda"
    valid_usda.write_text(
        '#usda 1.0\n'
        'def Xform "Root" {\n'
        '    def Mesh "Quad" {\n'
        '        rel material:binding = </Root/Materials/WoodMat>\n'
        '    }\n'
        '    def Scope "Materials" {\n'
        '        def Material "WoodMat" {\n'
        '            token outputs:surface.connect = </Root/Materials/WoodMat/Surface.outputs:surface>\n'
        '            def Shader "Surface" {\n'
        '                uniform token info:id = "UsdPreviewSurface"\n'
        '            }\n'
        '            def Shader "DiffuseTex" {\n'
        '                uniform token info:id = "UsdUVTexture"\n'
        '                asset inputs:file = @./wood_basecolor.png@ (\n'
        '                    colorSpace = "sRGB"\n'
        '                )\n'
        '            }\n'
        '        }\n'
        '    }\n'
        '}\n',
        encoding="utf-8",
    )
    res_ok = ui_export.inspect_usd_artifact(valid_usda)
    assert res_ok["valid"] is True
    assert res_ok["signature_verified"] is True
    assert res_ok["dependencies_verified"] is True
    assert res_ok["material_semantics_verified"] is True
    assert res_ok["colorspaces_declared"] == ["sRGB"]
    assert "/Root/Materials/WoodMat" in res_ok["usd_shade_materials"]
    assert res_ok["broken_material_bindings"] == []

    # 4. USDA with missing dependency & broken material binding -> flagged honestly!
    broken_usda = tmp_path / "broken.usda"
    broken_usda.write_text(
        '#usda 1.0\n'
        'def Mesh "Quad" {\n'
        '    rel material:binding = </Does/Not/Exist>\n'
        '}\n'
        'def Material "RealMat" {\n'
        '    def Shader "Tex" {\n'
        '        uniform token info:id = "UsdUVTexture"\n'
        '        asset inputs:file = @./missing_roughness.png@\n'
        '    }\n'
        '}\n',
        encoding="utf-8",
    )
    res_broken = ui_export.inspect_usd_artifact(broken_usda)
    assert res_broken["valid"] is False
    assert res_broken["dependencies_verified"] is False
    assert "./missing_roughness.png" in res_broken["missing_dependencies"]
    assert "/Does/Not/Exist" in res_broken["broken_material_bindings"]
    assert res_broken["material_semantics_verified"] is False

    # 5. USDZ with stored USDA + embedded texture passes; USDZ missing embedded texture fails!
    good_usdz = tmp_path / "good.usdz"
    write_valid_zip(good_usdz, {
        "wood.usda": valid_usda.read_bytes(),
        "wood_basecolor.png": make_png_bytes(8, 8),
    })
    res_usdz_ok = ui_export.inspect_usd_artifact(good_usdz)
    assert res_usdz_ok["valid"] is True
    assert res_usdz_ok["dependencies_verified"] is True
    assert res_usdz_ok["material_semantics_verified"] is True

    bad_usdz = tmp_path / "bad.usdz"
    write_valid_zip(bad_usdz, {"wood.usda": valid_usda.read_bytes()})
    res_usdz_bad = ui_export.inspect_usd_artifact(bad_usdz)
    assert res_usdz_bad["valid"] is False
    assert "./wood_basecolor.png" in res_usdz_bad["missing_dependencies"]

    # 6. Binary USDC: valid container signature, honestly sets material_semantics_verified=False!
    usdc_file = tmp_path / "binary.usd"
    usdc_file.write_bytes(b"PXR-USDC" + b"\x00" * 64)
    res_usdc = ui_export.inspect_usd_artifact(usdc_file)
    assert res_usdc["signature"] == "usdc"
    assert res_usdc["signature_verified"] is True
    assert res_usdc["material_semantics_verified"] is False
    assert res_usdc["semantic_inspection_mode"] == "binary_header_only"


# ---------------------------------------------------------------------------
# SAM-A06 / S08: Reference Ambiguity (Delete-Recreate, Same-Sig) & UI Version Gates
# ---------------------------------------------------------------------------


def test_sam_a06_s08_reference_ambiguity_and_ui_version_gates(sampler_env):
    env = sampler_env

    # 1. Deleted asset handle NEVER inherits a newly created asset with the same name!
    a1 = FakeAsset("Marble", model=FakeMaterialModel.asm, uid="uid_1")
    env.api.assets.append(a1)
    env.api.selected_asset = a1
    old_ref = env.dispatch("sampler_assets_list")["data"][0]["ref"]
    rec1 = env.adapter.refs.asset(a1)

    del_res = env.dispatch("sampler_asset_delete", {"asset": old_ref})
    assert del_res["status"] == "success"

    # Recreate a brand-new asset with the exact same name "Marble"
    a2 = FakeAsset("Marble", model=FakeMaterialModel.asm, uid="uid_2")
    env.api.assets.append(a2)
    with pytest.raises(PreconditionError) as del_err:
        env.adapter.refs.validate(rec1, "sampler_asset")
    assert del_err.value.code == "asset_removed"
    rec2 = env.adapter.refs.asset(a2)
    assert rec2.token != rec1.token

    # 2. External same-name delete-recreate (different UID/model) is held as reference_ambiguous!
    a2_replaced = FakeAsset("Marble", model=FakeMaterialModel.openpbr, uid="uid_3")
    env.api.assets = [a2_replaced]
    with pytest.raises(PreconditionError) as amb_err:
        env.adapter.refs.validate(rec2, "sampler_asset")
    assert amb_err.value.code == "reference_ambiguous"

    # 3. Identical-signature layer ambiguity when wrapper identity is not preserved -> reference_ambiguous!
    class RewrappedAsset(FakeAsset):
        def get_layers(self):
            # Returns fresh wrappers every time (simulating pybind11 rewrapping)
            return [
                FakeLayer("Noise", 0, FakeLayerType.layer_filter, presets=["Noise"], asset=self),
                FakeLayer("Noise", 1, FakeLayerType.layer_filter, presets=["Noise"], asset=self),
            ]

    rw = RewrappedAsset("Rewrap", uid="uid_rw")
    env.api.assets = [rw]
    rw_rec = env.adapter.refs.asset(rw)
    initial_layers = env.adapter.refs.observe_stack(rw_rec)
    l_rec = env.adapter.refs.layer(rw_rec, initial_layers[0])
    with pytest.raises(PreconditionError) as l_amb:
        env.adapter.refs.validate(l_rec, "sampler_layer")
    assert l_amb.value.code == "reference_ambiguous"

    # 4. S08: Version-specific Qt UI routes refuse unprobed/unverified host versions BEFORE clicking/dispatching!
    for ver in ("6.1.0.0", "6.2.0"):
        env.app._version = ver
        with pytest.raises(PreconditionError) as pc_err:
            env.adapter.ui.project_creation.begin(env.ctx, {"control": {}, "name": "P", "path": str(env.tmp_path)})
        assert pc_err.value.code == "project_creation_ui_version_unprobed"

        with pytest.raises(PreconditionError) as lm_err:
            env.adapter.ui.layer_move.move(env.ctx, {
                "source_layer": {}, "anchor_layer": {}, "source_control": {}, "target_control": {}, "relation": "above",
            })
        assert lm_err.value.code == "layer_move_ui_version_unprobed"


def test_sampler_6_1_0_direct_layer_remove_qt_fallback_and_snapshot(sampler_env, tmp_path, monkeypatch):
    """Verify Sampler 6.1.0.0 adaptations: direct bottom-to-top remove_layer, QtGui input fallback,
    RequestSnapshot Qt-pumping getter clearing, and plugin-external phase log routing."""
    from sampler_mcp_host import phases, qt_input
    from sampler_mcp_host.request_snapshot import RequestSnapshot

    env = sampler_env

    # 1. Sampler 6.1.0.0 uses direct bottom-to-top remove_layer(position) (live-verified on 6.1.0.0).
    class DirectRemoveAsset(FakeAsset):
        def remove_layer(self, native_index):
            sorted_layers = sorted(self._layers, key=lambda x: x.position)
            remaining = [l for l in sorted_layers if l.position != native_index]
            for idx, l in enumerate(remaining):
                l.position = idx
            self._layers = remaining

    env.app._version = "6.1.0.0"
    a610 = DirectRemoveAsset("Mat610", layers=[
        FakeLayer("Plaster", 0, FakeLayerType.layer_material),
        FakeLayer("Blur", 1, FakeLayerType.layer_filter, presets=["Blur"]),
        FakeLayer("Tiling", 2, FakeLayerType.layer_filter, presets=["Tiling"]),
        FakeLayer("Clone Stamp", 3, FakeLayerType.layer_filter, presets=["Clone Stamp"]),
    ])
    env.api.assets.append(a610)
    aref = next(a["ref"] for a in env.dispatch("sampler_assets_list")["data"] if a["name"] == "Mat610")
    layers = env.dispatch("sampler_layers_list", {"asset": aref})["data"]
    blur_ref = next(l["ref"] for l in layers if l["name"] == "Blur")
    rem = env.dispatch("sampler_layer_remove", {"layer": blur_ref})
    assert rem["status"] == "success"
    assert rem["data"]["native_remove_index"] == 1
    assert [l.name for l in a610._layers] == ["Plaster", "Tiling", "Clone Stamp"]

    # Unprobed 6.2.0 still refuses remove_layer before mutating!
    env.app._version = "6.2.0"
    layers_after = env.dispatch("sampler_layers_list", {"asset": aref})["data"]
    rem_unprobed = env.dispatch("sampler_layer_remove", {"layer": layers_after[1]["ref"]})
    assert rem_unprobed["status"] == "error"
    assert rem_unprobed["error"]["code"] == "layer_remove_index_unprobed"
    assert len(a610._layers) == 3

    # 2. Public create_project remains refused pre-mutation on 6.1.0.0!
    env.app._version = "6.1.0.0"
    cr = env.dispatch("sampler_project_create", {"name": "New610", "path": str(tmp_path), "discard_current": True})
    assert cr["status"] == "error"
    assert cr["error"]["code"] == "native_project_create_unsafe"

    # 3. qt_input.qtest() transparently falls back to _QtGuiInputFallback when PySide6.QtTest is absent (6.1.0.0).
    monkeypatch.delitem(sys.modules, "PySide6.QtTest", raising=False)
    assert qt_input.qtest() is qt_input._QtGuiInputFallback

    # 4. RequestSnapshot on 6.1.0.0 clears cached values on singleShot(0) without fatally poisoning
    # an uninterrupted request, while nested begin() STILL expires outer scopes immediately!
    single_shots = []
    monkeypatch.setattr(sys.modules["PySide6.QtCore"].QTimer, "singleShot", staticmethod(lambda ms, cb: single_shots.append(cb)))
    snap = RequestSnapshot()
    env.app._version = "6.1.0.0"
    s_outer = snap.begin()
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        return ["A"]

    assert snap.get("ep1", fetch) == ["A"]
    assert len(single_shots) == 1
    single_shots.pop()()  # Simulate Qt pump inside read-only 6.1.0.0 C++ getter
    assert s_outer.values is None
    assert s_outer.expired is False
    assert snap.get("ep1", fetch) == ["A"]
    assert calls["n"] == 2

    # Nested request/callback STILL expires outer scope fatally!
    s_nested = snap.begin()
    assert s_outer.expired is True
    assert s_outer.reason == "nested_request_or_callback"
    snap.end(s_nested)
    with pytest.raises(PreconditionError) as exp_err:
        snap.get("ep1", fetch)
    assert exp_err.value.code == "asset_snapshot_turn_expired"
    snap.end(s_outer)

    # 5. phases.configure routes plugin-folder installs outside Sampler's watched plugins/ directory.
    fake_local = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    phases.configure(tmp_path / "Documents" / "Adobe" / "plugins" / "MCPNext")
    assert Path(phases.log_path()).parent == (fake_local / "SubstanceSamplerMCPNext" / "logs").resolve()
    phases.configure(tmp_path / "non_plugin_dir")
    assert Path(phases.log_path()).parent == (tmp_path / "non_plugin_dir").resolve()
