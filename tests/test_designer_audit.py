"""Comprehensive isolated audit test suite for Designer MCP (DS-01..DS-09, D01..D08).

Runs purely in Python without live Designer/Qt GUI, verifying:
- Exact 133/133 contract <-> Adapter op_* parity & schema keyword audit
- DS-01: Atomic preset_write(apply=True), merge semantics, unified rollback & readback verification
- DS-02: File write lifecycle (pending -> written -> verified), decoupled metadata & post-process errors
- DS-03 & DS-06: Pre-computed expected outputs, mismatch rejection, atomic no-clobber hardlink publish
- DS-04: Lossless full-stream cli_info parsing (>1 MiB, UTF-8 chunk split, truncation guard)
- DS-05: Strict finite JSON (1e999/NaN/Inf), non-bool numeric option validation, plan digest pinning
- DS-07: Deletion preflight (nested fn/FX graphs, metadata URLs, folders, unreadable pkg) & SBS backup check
- DS-08: Interop history keyed by (pkg_id, load_gen, digest, target, req_id) & repeated last_error handling
- DS-09: Fingerprint-keyed CLI probe cache, async probe, single overall deadline timer & single terminal state
- D01 & D02: Exact graph restoration + canonical diff & sequential ShadowGraph patch compiler
- D03: Isolated staged baker plan copy preserving caller plan & relative input semantics
- D04 & D05: Per-entry/per-output sbsrender typed options, header/depth verification, no-op & SBSAR inventory check
- D06: PreviewReceipt separating live_graph vs exported_material & catching graph A vs B mismatch
- D07 & D08: Event-invalidated selective fingerprint caching & standalone Qt-free SAT runner
"""
from __future__ import annotations

import enum
import hashlib
import importlib
import json
import os
from pathlib import Path
import struct
import sys
import threading
import time
import types
import zlib

import pytest

from designer_mcp_contract import tools as designer_tools
from designer_mcp_contract.sat_plans import (
    build_designer_render_argv,
    encode_render_set_values,
    parse_archive_inventory,
    resolve_designer_baker_plan,
    validate_baker_option,
)
from substance_mcp_common.errors import HostError, PreconditionError
from substance_mcp_common.runtime import Context, Registry
from substance_mcp_common.sat import SatCommand, strict_json_loads, validate_finite_tree
from substance_mcp_common.validation import audit_schema_keywords


# ---------------------------------------------------------------------------
# Minimal PNG builder (valid 8-bit or 16-bit PNGs for header verification)
# ---------------------------------------------------------------------------
def make_png_bytes(width: int = 4, height: int = 4, bit_depth: int = 8, color_type: int = 2) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[color_type]
    bpc = 1 if bit_depth == 8 else 2
    row = b"\x00" + (b"\x7f" * (width * channels * bpc))
    idat = zlib.compress(row * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def make_jpeg_bytes(width: int = 4, height: int = 4) -> bytes:
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    return b"\xff\xd8" + sof0 + b"\xff\xd9"


def write_png(path: Path, width: int = 4, height: int = 4, bit_depth: int = 8, color_type: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(make_png_bytes(width, height, bit_depth, color_type))
    return path


# ---------------------------------------------------------------------------
# Comprehensive Fake Designer SDK (`sd.api.*`) & Fake Qt (`PySide6`) Harness
# ---------------------------------------------------------------------------
class _FakeErrorCode(enum.Enum):
    NotSupported = 1
    DataIsFunctionOnly = 2
    NotImplemented = 3
    ItemNotFound = 4
    InvalidValue = 5


class FakeAPIException(Exception):
    def __init__(self, message: str, code: _FakeErrorCode | None = None):
        super().__init__(message)
        self.mErrorCode = code


class FakePropCat(enum.Enum):
    Input = 0
    Output = 1
    Annotation = 2


class FakeInheritance(enum.Enum):
    Absolute = 0
    RelativeToInput = 1
    RelativeToParent = 2


class FakeEmbedMethod(enum.Enum):
    Linked = 0
    CopiedAndLinked = 1
    BinaryEmbedded = 2


class FakeCompressionMode(enum.Enum):
    Auto = 0
    Best = 1
    NoCompression = 2


class FakeAppPath(enum.Enum):
    DefaultResourcesDir = 0
    InstallationDir = 1


class FakePixelFormat(enum.Enum):
    RGBA8 = 0
    RGBA16 = 1
    L16 = 2


class FakeTypeModifier(enum.Enum):
    Auto = 0


class _FakeVec:
    _fields_: list[tuple[str, type]] = []

    def __init__(self, *args):
        for (name, _), val in zip(self._fields_, args):
            setattr(self, name, val)


class FakeInt2(_FakeVec):
    _fields_ = [("x", int), ("y", int)]


class FakeFloat2(_FakeVec):
    _fields_ = [("x", float), ("y", float)]


class FakeColorRGBA(_FakeVec):
    _fields_ = [("r", float), ("g", float), ("b", float), ("a", float)]


class FakeColorRGB(_FakeVec):
    _fields_ = [("r", float), ("g", float), ("b", float)]


class FakeSDType:
    def __init__(self, tid: str, cls: str):
        self._id = tid
        self._cls = cls

    def getId(self):
        return self._id

    def getClassName(self):
        return self._cls

    def getModifier(self):
        return FakeTypeModifier.Auto


class FakeSDTypeFloat(FakeSDType):
    def __init__(self):
        super().__init__("float", "SDTypeFloat")

    @classmethod
    def sNew(cls):
        return cls()


class FakeSDTypeInt(FakeSDType):
    def __init__(self):
        super().__init__("int", "SDTypeInt")

    @classmethod
    def sNew(cls):
        return cls()


class FakeSDTypeString(FakeSDType):
    def __init__(self):
        super().__init__("string", "SDTypeString")

    @classmethod
    def sNew(cls):
        return cls()


class FakeSDTypeBool(FakeSDType):
    def __init__(self):
        super().__init__("bool", "SDTypeBool")

    @classmethod
    def sNew(cls):
        return cls()


class FakeSDTypeDouble(FakeSDType):
    def __init__(self):
        super().__init__("double", "SDTypeDouble")

    @classmethod
    def sNew(cls):
        return cls()


class FakeSDTypeTexture(FakeSDType):
    def __init__(self):
        super().__init__("texture", "SDTypeTexture")

    @classmethod
    def sNew(cls):
        return cls()


class FakeSDValue:
    def __init__(self, val, sd_type: FakeSDType, cls_n: str):
        self._val = val
        self._type = sd_type
        self._cls = cls_n

    def get(self):
        return self._val

    def getType(self):
        return self._type

    def getClassName(self):
        return self._cls


class FakeSDValueFloat(FakeSDValue):
    def __init__(self, v):
        super().__init__(float(v), FakeSDTypeFloat(), "SDValueFloat")

    @classmethod
    def sNew(cls, v):
        return cls(v)


class FakeSDValueInt(FakeSDValue):
    def __init__(self, v):
        super().__init__(int(v), FakeSDTypeInt(), "SDValueInt")

    @classmethod
    def sNew(cls, v):
        return cls(v)


class FakeSDValueString(FakeSDValue):
    def __init__(self, v):
        super().__init__(str(v), FakeSDTypeString(), "SDValueString")

    @classmethod
    def sNew(cls, v):
        return cls(v)


class FakeSDValueBool(FakeSDValue):
    def __init__(self, v):
        super().__init__(bool(v), FakeSDTypeBool(), "SDValueBool")

    @classmethod
    def sNew(cls, v):
        return cls(v)


class FakeSDValueDouble(FakeSDValue):
    def __init__(self, v):
        super().__init__(float(v), FakeSDTypeDouble(), "SDValueDouble")

    @classmethod
    def sNew(cls, v):
        return cls(v)


class FakeSDValueTexture(FakeSDValue):
    def __init__(self, tex):
        super().__init__(tex, FakeSDTypeTexture(), "SDValueTexture")

    @classmethod
    def sNew(cls, tex):
        return cls(tex)


class FakeSDTexture:
    def __init__(self, width=4, height=4, pixel_format=FakePixelFormat.RGBA16, bit_depth_written=8,
                 save_hook=None, info_error=None):
        self._w = width
        self._h = height
        self._pf = pixel_format
        self._bit_depth_written = bit_depth_written
        self._save_hook = save_hook
        self._info_error = info_error

    def getClassName(self):
        return "SDTexture"

    def getSize(self):
        if self._info_error:
            raise self._info_error
        return FakeInt2(self._w, self._h)

    def getPixelFormat(self):
        if self._info_error:
            raise self._info_error
        return self._pf

    def getBytesPerPixel(self):
        if self._info_error:
            raise self._info_error
        return 8 if self._pf == FakePixelFormat.RGBA16 else 4

    def save(self, path: str, color_space: str = ""):
        if self._save_hook is not None:
            return self._save_hook(path, color_space)
        write_png(Path(path), self._w, self._h, bit_depth=self._bit_depth_written, color_type=2)


class FakeSDProperty:
    def __init__(
        self,
        pid: str,
        category: FakePropCat = FakePropCat.Input,
        sd_type: FakeSDType | None = None,
        *,
        read_only: bool = False,
        connectable: bool = True,
        variadic: bool = False,
        primary: bool = False,
        function_only: bool = False,
        default=None,
    ):
        self._id = pid
        self._cat = category
        self._type = sd_type or FakeSDTypeFloat()
        self._ro = read_only
        self._conn = connectable
        self._var = variadic
        self._pri = primary
        self._fn_only = function_only
        self._default = default

    def getId(self):
        return self._id

    def getCategory(self):
        return self._cat

    def getLabel(self):
        return self._id

    def getDescription(self):
        return ""

    def getType(self):
        return self._type

    def getTypes(self):
        return [self._type]

    def isReadOnly(self):
        return self._ro

    def isConnectable(self):
        return self._conn

    def isVariadic(self):
        return self._var

    def isPrimary(self):
        return self._pri

    def isFunctionOnly(self):
        return self._fn_only

    def getDefaultValue(self):
        return self._default


class FakeMetadataDict:
    def __init__(self, initial: dict | None = None):
        self._props: dict[str, tuple[FakeSDProperty, FakeSDValue]] = {}
        for k, v in (initial or {}).items():
            self.setPropertyValueFromId(k, v)

    def getProperties(self):
        return [p for p, _ in self._props.values()]

    def getPropertyFromId(self, key: str):
        entry = self._props.get(key)
        return entry[0] if entry else None

    def getPropertyValue(self, prop: FakeSDProperty):
        entry = self._props.get(prop.getId())
        return entry[1] if entry else None

    def setPropertyValueFromId(self, key: str, value: FakeSDValue):
        p = FakeSDProperty(key, FakePropCat.Annotation, value.getType())
        self._props[key] = (p, value)

    def setPropertyURLFromResource(self, key: str, resource):
        self.setPropertyValueFromId(key, FakeSDValueString(resource.getUrl()))

    def deleteProperty(self, prop: FakeSDProperty):
        self._props.pop(prop.getId(), None)


class FakeSDConnection:
    def __init__(self, src_node, out_prop, dst_node, in_prop):
        self._src = src_node
        self._out = out_prop
        self._dst = dst_node
        self._in = in_prop

    def getOutputPropertyNode(self):
        return self._src

    def getOutputProperty(self):
        return self._out

    def getInputPropertyNode(self):
        return self._dst

    def getInputProperty(self):
        return self._in

    def disconnect(self):
        self._src._out_conns.get(self._out.getId(), []).remove(self)
        self._dst._in_conns.get(self._in.getId(), []).remove(self)


class FakeSDDefinition:
    def __init__(self, def_id: str, props: list[FakeSDProperty] | None = None):
        self._id = def_id
        self._props = list(props or [
            FakeSDProperty("in_a", FakePropCat.Input, FakeSDTypeTexture(), connectable=True),
            FakeSDProperty("out", FakePropCat.Output, FakeSDTypeTexture(), connectable=True, read_only=True),
            FakeSDProperty("intensity", FakePropCat.Input, FakeSDTypeFloat(), connectable=False),
        ])

    def getId(self):
        return self._id

    def getLabel(self):
        return self._id

    def getDescription(self):
        return ""

    def getProperties(self, category):
        return [p for p in self._props if p.getCategory() == category]

    def getPropertyFromId(self, pid, category):
        return next((p for p in self._props if p.getId() == pid and p.getCategory() == category), None)


class FakeSDNode:
    def __init__(self, nid: str, definition: FakeSDDefinition, referenced=None):
        self._id = nid
        self._def = definition
        self._pos = FakeFloat2(0.0, 0.0)
        self._referenced = referenced
        self._props: dict[tuple[FakePropCat, str], FakeSDProperty] = {}
        self._values: dict[tuple[FakePropCat, str], FakeSDValue] = {}
        self._prop_graphs: dict[str, object] = {}
        self._out_conns: dict[str, list[FakeSDConnection]] = {}
        self._in_conns: dict[str, list[FakeSDConnection]] = {}
        self._fail_annotation_read = False
        self._fail_id_read = False
        for p in definition._props:
            self._props[(p.getCategory(), p.getId())] = p
            if p.getCategory() == FakePropCat.Input and not p.isConnectable():
                self._values[(p.getCategory(), p.getId())] = FakeSDValueFloat(0.5)

    def getClassName(self):
        return "SDSBSCompNode"

    def getIdentifier(self):
        if self._fail_id_read:
            raise FakeAPIException("getIdentifier injected failure")
        return self._id

    def getDefinition(self):
        return self._def

    def getPosition(self):
        return self._pos

    def setPosition(self, pos):
        self._pos = pos

    def getReferencedResource(self):
        return self._referenced

    def getProperties(self, category):
        if category == FakePropCat.Annotation and self._fail_annotation_read:
            raise FakeAPIException("annotation readback injected failure")
        return [p for (c, _), p in self._props.items() if c == category]

    def getPropertyFromId(self, pid, category):
        return self._props.get((category, pid))

    def getPropertyValue(self, prop):
        return self._values.get((prop.getCategory(), prop.getId()))

    def setPropertyValue(self, prop, value):
        self._values[(prop.getCategory(), prop.getId())] = value

    def getPropertyGraph(self, prop):
        return self._prop_graphs.get(prop.getId())

    def getPropertyInheritanceMethod(self, prop):
        raise FakeAPIException("no inheritance", _FakeErrorCode.ItemNotFound)

    def getPropertyConnections(self, prop):
        if prop.getCategory() == FakePropCat.Output:
            return list(self._out_conns.get(prop.getId(), []))
        return list(self._in_conns.get(prop.getId(), []))

    def deletePropertyConnections(self, prop):
        for edge in list(self._in_conns.get(prop.getId(), [])):
            edge.disconnect()

    def newPropertyConnection(self, out_prop, dst_node, in_prop):
        edge = FakeSDConnection(self, out_prop, dst_node, in_prop)
        self._out_conns.setdefault(out_prop.getId(), []).append(edge)
        dst_node._in_conns.setdefault(in_prop.getId(), []).append(edge)
        return edge

    def newProperty(self, pid, sd_type, category):
        p = FakeSDProperty(pid, category, sd_type)
        self._props[(category, pid)] = p
        return p


class FakePresetInput:
    def __init__(self, identifier: str, value: FakeSDValue):
        self._id = identifier
        self._val = value

    def getIdentifier(self):
        return self._id

    def getValue(self):
        return self._val


class FakePreset:
    def __init__(self, label: str, tags: str = "", inputs: dict[str, FakeSDValue] | None = None):
        self._label = label
        self._tags = tags
        self._inputs: dict[str, FakeSDValue] = dict(inputs or {})

    def getLabel(self):
        return self._label

    def getUserTags(self):
        return self._tags

    def setUserTags(self, tags: str):
        self._tags = tags

    def addInput(self, key: str, value: FakeSDValue):
        self._inputs[key] = value

    def getInputs(self):
        return [FakePresetInput(k, v) for k, v in self._inputs.items()]


class FakeSDResource:
    def __init__(self, package, identifier: str, url: str | None = None, file_path: str = "", cls_n: str = "SDResourceBitmap"):
        self._package = package
        self._id = identifier
        self._url = url or f"pkg:///{identifier}"
        self._file_path = file_path
        self._cls = cls_n
        self._meta = FakeMetadataDict()
        self._props: dict[tuple[FakePropCat, str], FakeSDProperty] = {}
        self._prop_metas: dict[tuple[FakePropCat, str], FakeMetadataDict] = {}
        self.deleted = False

    def getClassName(self):
        return self._cls

    def getPackage(self):
        return self._package

    def getIdentifier(self):
        return self._id

    def setIdentifier(self, ident: str):
        self._id = ident

    def getUrl(self):
        return self._url

    def getFilePath(self):
        return self._file_path

    def getEmbedMethod(self):
        return FakeEmbedMethod.Linked

    def getMetadataDict(self):
        return self._meta

    def getProperties(self, category):
        return [p for (c, _), p in self._props.items() if c == category]

    def getPropertyMetadataDictFromId(self, pid, category):
        return self._prop_metas.get((category, pid))

    def delete(self):
        self.deleted = True
        if self in self._package._resources:
            self._package._resources.remove(self)


class FakeSDResourceFolder(FakeSDResource):
    def __init__(self, package, identifier: str, children=None):
        super().__init__(package, identifier, url=f"pkg:///{identifier}", cls_n="SDResourceFolder")
        self._children = list(children or [])

    def getChildren(self, recursive=True):
        result = []
        for ch in self._children:
            result.append(ch)
            if recursive and isinstance(ch, FakeSDResourceFolder):
                result.extend(ch.getChildren(True))
        return result


class FakeSDGraph(FakeSDResource):
    def __init__(self, package, identifier: str, cls_n: str = "SDSBSCompGraph", defs=None):
        super().__init__(package, identifier, url=f"pkg:///{identifier}", cls_n=cls_n)
        self._nodes: list[FakeSDNode] = []
        self._outputs: list[FakeSDNode] = []
        self._objects: list = []
        self._presets: dict[str, FakePreset] = {}
        self._values: dict[tuple[FakePropCat, str], FakeSDValue] = {}
        self._annotations: dict[str, dict[str, FakeSDValue]] = {}
        self._defs = list(defs or [
            FakeSDDefinition("sbs::compositing::blend"),
            FakeSDDefinition("sbs::compositing::uniform"),
            FakeSDDefinition("sbs::compositing::output"),
        ])
        self._graph_type = "standard"
        self._parent_size = FakeInt2(512, 512)
        self._exposed_in_sbsar = True
        self._next_node_seq = 1
        self._input_order: list[str] = []
        self._output_order: list[str] = []
        self._fail_set_keys: dict[str, Exception] = {}
        self._fail_get_keys: dict[str, Exception] = {}
        self._fail_delete_prop_ids: set[str] = set()
        self.compute_calls = 0

        # Built-in system input $outputsize
        p_out = FakeSDProperty("$outputsize", FakePropCat.Input, FakeSDTypeInt(), read_only=False, connectable=False)
        self._props[(FakePropCat.Input, "$outputsize")] = p_out
        self._values[(FakePropCat.Input, "$outputsize")] = FakeSDValueInt(9)

    def getNodeDefinitions(self):
        return list(self._defs)

    def getNodes(self):
        return list(self._nodes)

    def getNodeFromId(self, nid: str):
        return next((n for n in self._nodes if n.getIdentifier() == nid), None)

    def newNode(self, def_id: str):
        defn = next((d for d in self._defs if d.getId() == def_id), None)
        if defn is None:
            return None
        nid = f"n{self._next_node_seq}"
        self._next_node_seq += 1
        node = FakeSDNode(nid, defn)
        self._nodes.append(node)
        return node

    def newInstanceNode(self, resource):
        nid = f"inst{self._next_node_seq}"
        self._next_node_seq += 1
        node = FakeSDNode(nid, FakeSDDefinition("instance"), referenced=resource)
        self._nodes.append(node)
        return node

    def deleteNode(self, node):
        for p in node.getProperties(FakePropCat.Output):
            for e in list(node.getPropertyConnections(p)):
                e.disconnect()
        for p in node.getProperties(FakePropCat.Input):
            for e in list(node.getPropertyConnections(p)):
                e.disconnect()
        if node in self._nodes:
            self._nodes.remove(node)
        if node in self._outputs:
            self._outputs.remove(node)

    def getOutputNodes(self):
        return list(self._outputs)

    def setOutputNode(self, node, enabled: bool):
        if enabled and node not in self._outputs:
            self._outputs.append(node)
        elif not enabled and node in self._outputs:
            self._outputs.remove(node)

    def getGraphObjects(self):
        return list(self._objects)

    def deleteGraphObject(self, obj):
        if obj in self._objects:
            self._objects.remove(obj)

    def getPropertyFromId(self, pid, category):
        return self._props.get((category, pid))

    def newProperty(self, pid, sd_type, category):
        p = FakeSDProperty(pid, category, sd_type, connectable=False)
        self._props[(category, pid)] = p
        if category == FakePropCat.Input and pid not in self._input_order and not pid.startswith("$"):
            self._input_order.append(pid)
        return p

    def deleteProperty(self, prop):
        if prop.getId() in self._fail_delete_prop_ids:
            # Simulate native ignoring/refusing delete silently (to test D01 canonical diff!)
            return
        self._props.pop((prop.getCategory(), prop.getId()), None)
        self._values.pop((prop.getCategory(), prop.getId()), None)
        if prop.getId() in self._input_order:
            self._input_order.remove(prop.getId())

    def getPropertyValue(self, prop):
        if prop.getId() in self._fail_get_keys:
            err = self._fail_get_keys[prop.getId()]
            if callable(err):
                err()
            else:
                raise err
        return self._values.get((prop.getCategory(), prop.getId()))

    def setPropertyValue(self, prop, value):
        if prop.getId() in self._fail_set_keys:
            err = self._fail_set_keys[prop.getId()]
            if callable(err):
                err()
            else:
                raise err
        self._values[(prop.getCategory(), prop.getId())] = value

    def getPropertyAnnotations(self, prop):
        return []

    def getPropertyAnnotationValueFromId(self, prop, key):
        return self._annotations.get(prop.getId(), {}).get(key)

    def getPropertyInheritanceMethod(self, prop):
        raise FakeAPIException("no inheritance", _FakeErrorCode.ItemNotFound)

    def getGraphType(self):
        return self._graph_type

    def setGraphType(self, gtype: str):
        self._graph_type = gtype

    def getDefaultParentSize(self):
        return self._parent_size

    def setDefaultParentSize(self, sz):
        self._parent_size = sz

    def getExposedInSBSAR(self):
        return self._exposed_in_sbsar

    def getInputIdentifiers(self):
        return [FakeSDValueString(k) for k in self._input_order]

    def getOutputIdentifiers(self):
        return [FakeSDValueString(k) for k in self._output_order]

    def reorderGraphInput(self, key: str, idx: int):
        if key in self._input_order:
            self._input_order.remove(key)
            self._input_order.insert(idx, key)

    def reorderGraphOutput(self, key: str, idx: int):
        if key in self._output_order:
            self._output_order.remove(key)
            self._output_order.insert(idx, key)

    def getPresets(self):
        return list(self._presets.values())

    def getPreset(self, label: str):
        return self._presets.get(label)

    def newPreset(self, label: str):
        p = FakePreset(label)
        self._presets[label] = p
        return p

    def deletePreset(self, label: str):
        self._presets.pop(label, None)

    def compute(self):
        self.compute_calls += 1


class FakeSDCompGraph(FakeSDGraph):
    def __init__(self, package, identifier: str, defs=None):
        super().__init__(package, identifier, cls_n="SDSBSCompGraph", defs=defs)


class FakeSDFunctionGraph(FakeSDGraph):
    def __init__(self, package, identifier: str, defs=None):
        super().__init__(package, identifier, cls_n="SDSBSFunctionGraph", defs=defs)


class FakeSDFxMapGraph(FakeSDGraph):
    def __init__(self, package, identifier: str, defs=None):
        super().__init__(package, identifier, cls_n="SDSBSFxMapGraph", defs=defs)


class FakeSDDependency:
    def __init__(self, path: str, package=None):
        self._path = path
        self._pkg = package

    def getFilePath(self):
        return self._path

    def getPackage(self):
        return self._pkg


class FakeSDPackage:
    def __init__(self, uid: str, file_path: str = "", modified: bool = False, unreadable: bool = False):
        self._uid = uid
        self._path = file_path
        self._modified = modified
        self._unreadable = unreadable
        self._resources: list[FakeSDResource] = []
        self._meta = FakeMetadataDict()
        self._deps: list[FakeSDDependency] = []

    def getClassName(self):
        return "SDPackage"

    def getUID(self):
        return self._uid

    def getFilePath(self):
        return self._path

    def isModified(self):
        return self._modified

    def getChildrenResources(self, recursive=True):
        if self._unreadable:
            raise FakeAPIException("unreadable package children")
        return list(self._resources)

    def findResourceFromUrl(self, url: str):
        for r in self._resources:
            if r.getUrl() == url:
                return r
        return None

    def getMetadataDict(self):
        if self._unreadable:
            raise FakeAPIException("unreadable package metadata")
        return self._meta

    def getDependencies(self):
        return list(self._deps)


class FakePackageMgr:
    def __init__(self, user_packages=None, lib_packages=None):
        self._user = list(user_packages or [])
        self._libs = list(lib_packages or [])
        self.save_copy_hook = None

    def getUserPackages(self):
        return list(self._user)

    def getPackages(self):
        return list(self._user) + list(self._libs)

    def savePackage(self, pkg):
        if self.save_copy_hook:
            self.save_copy_hook(pkg, pkg.getFilePath())

    def savePackageAs(self, pkg, path):
        pkg._path = path
        if self.save_copy_hook:
            self.save_copy_hook(pkg, path)

    def saveCopyOfPackageAs(self, pkg, path):
        if self.save_copy_hook:
            self.save_copy_hook(pkg, path)


class FakeInteropMgr:
    def __init__(self):
        self.enabled = True
        self.painter_installed = True
        self.sampler_installed = True
        self.stager_installed = True
        self.bridge_installed = True
        self.last_error = ""
        self.sent_uids: set[str] = set()
        self.next_errors: list[str] = []

    def isEnabled(self):
        return self.enabled

    def isPainterInstalled(self):
        return self.painter_installed

    def isSamplerInstalled(self):
        return self.sampler_installed

    def isStagerInstalled(self):
        return self.stager_installed

    def isBridgeInstalled(self):
        return self.bridge_installed

    def saveSBSBeforePublishingOrSending(self):
        return True

    def getLastErrorMessage(self):
        return self.last_error

    def hasPackageBeenSent(self, pkg):
        return pkg.getUID() in self.sent_uids

    def _do_send(self, pkg):
        self.sent_uids.add(pkg.getUID())
        if self.next_errors:
            self.last_error = self.next_errors.pop(0)

    def sendPackageToPainter(self, pkg):
        self._do_send(pkg)

    def sendPackageToSampler(self, pkg):
        self._do_send(pkg)

    def sendPackageToStager(self, pkg):
        self._do_send(pkg)

    def sendPackageToPlayer(self, pkg):
        self._do_send(pkg)

    def showPackageInBridge(self, pkg):
        self._do_send(pkg)

    def resendPackage(self, pkg):
        self._do_send(pkg)


class FakeUIMgr:
    def __init__(self):
        self.current_graph = None
        self._cbs = []

    def getCurrentGraph(self):
        return self.current_graph

    def registerGraphViewCreatedCallback(self, cb):
        self._cbs.append(cb)
        return len(self._cbs)

    def registerExplorerCreatedCallback(self, cb):
        self._cbs.append(cb)
        return len(self._cbs)

    def registerExplorerSelectionChangedCallback(self, cb):
        self._cbs.append(cb)
        return len(self._cbs)

    def unregisterCallback(self, cid):
        pass


class FakeModuleMgr:
    def getModules(self):
        return []


class FakeSDApp:
    def __init__(self, pkg_mgr: FakePackageMgr, install_dir: Path, res_dir: Path):
        self._pkg_mgr = pkg_mgr
        self._install_dir = install_dir
        self._res_dir = res_dir
        self._interop = FakeInteropMgr()
        self._ui = FakeUIMgr()
        self._mod_mgr = FakeModuleMgr()
        self._cbs = []
        self.host_closed = False

    def getVersion(self):
        return "16.1.0"

    def getPackageMgr(self):
        return self._pkg_mgr

    def getAppInteropMgr(self):
        return self._interop

    def getUIMgr(self):
        return self._ui

    def getModuleMgr(self):
        return self._mod_mgr

    def getPath(self, kind):
        if kind == FakeAppPath.InstallationDir:
            return str(self._install_dir)
        return str(self._res_dir)

    def registerBeforeFileLoadedCallback(self, cb):
        self._cbs.append(("before_file_loaded", cb))
        return len(self._cbs)

    def registerAfterFileLoadedCallback(self, cb):
        self._cbs.append(("after_file_loaded", cb))
        return len(self._cbs)

    def registerBeforeFileSavedCallback(self, cb):
        self._cbs.append(("before_file_saved", cb))
        return len(self._cbs)

    def registerAfterFileSavedCallback(self, cb):
        self._cbs.append(("after_file_saved", cb))
        return len(self._cbs)

    def registerBeforeFileClosedCallback(self, cb):
        self._cbs.append(("before_file_closed", cb))
        return len(self._cbs)

    def registerAfterFileClosedCallback(self, cb):
        self._cbs.append(("after_file_closed", cb))
        return len(self._cbs)

    def unregisterCallback(self, cid):
        pass


class FakeHistoryUtils:
    transactions: list[str] = []

    @classmethod
    def newTransaction(cls, name):
        cls.transactions.append(f"begin:{name}")

    @classmethod
    def commitTransaction(cls):
        cls.transactions.append("commit")


class FakeSBSARExporter:
    export_hook = None

    @classmethod
    def sNew(cls):
        return cls()

    def setCompressionMode(self, m):
        pass

    def setIconEnabled(self, v):
        pass

    def setExposeOutputSize(self, v):
        pass

    def setExposePixelSize(self, v):
        pass

    def setExposeRandomSeed(self, v):
        pass

    def exportPackageToSBSAR(self, pkg, path):
        if self.export_hook is not None:
            return self.export_hook(pkg, path)
        Path(path).write_bytes(b"SBSAR-FAKE-ARCHIVE-PAYLOAD-1234567890")


# ---------------------------------------------------------------------------
# Fake Qt QTimer & QProcess for deterministic DS-09 / DS-04 testing
# ---------------------------------------------------------------------------
class FakeSignal:
    def __init__(self):
        self._slots = []

    def connect(self, fn):
        self._slots.append(fn)

    def emit(self, *args):
        for fn in list(self._slots):
            fn(*args)


class FakeQTimer:
    instances: list["FakeQTimer"] = []

    def __init__(self):
        self.timeout = FakeSignal()
        self.single_shot = False
        self.active = False
        self.interval_ms = None
        self.deleted = False
        FakeQTimer.instances.append(self)

    def setSingleShot(self, val: bool):
        self.single_shot = val

    def start(self, ms: int = 0):
        self.interval_ms = ms
        self.active = True

    def stop(self):
        self.active = False

    def deleteLater(self):
        self.deleted = True

    def fire(self):
        if self.active:
            if self.single_shot:
                self.active = False
            self.timeout.emit()


class FakeQProcess:
    instances: list["FakeQProcess"] = []

    class ProcessState(enum.Enum):
        NotRunning = 0
        Starting = 1
        Running = 2

    class ExitStatus(enum.Enum):
        NormalExit = 0
        CrashExit = 1

    class ProcessError(enum.Enum):
        FailedToStart = 0

    def __init__(self, parent=None):
        self.parent = parent
        self.readyReadStandardOutput = FakeSignal()
        self.readyReadStandardError = FakeSignal()
        self.started = FakeSignal()
        self.finished = FakeSignal()
        self.errorOccurred = FakeSignal()
        self._state = FakeQProcess.ProcessState.NotRunning
        self._stdout_buf = bytearray()
        self._stderr_buf = bytearray()
        self.program = None
        self.arguments = []
        self.cwd = None
        self.killed = False
        self.terminated = False
        self.deleted = False
        self._error_str = ""
        FakeQProcess.instances.append(self)

    def setProgram(self, p):
        self.program = p

    def setArguments(self, a):
        self.arguments = list(a)

    def setWorkingDirectory(self, d):
        self.cwd = d

    def start(self):
        self._state = FakeQProcess.ProcessState.Starting

    def state(self):
        return self._state

    def closeWriteChannel(self):
        pass

    def processId(self):
        return 4242

    def readAllStandardOutput(self):
        data = bytes(self._stdout_buf)
        self._stdout_buf.clear()
        return data

    def readAllStandardError(self):
        data = bytes(self._stderr_buf)
        self._stderr_buf.clear()
        return data

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self._state = FakeQProcess.ProcessState.NotRunning

    def waitForFinished(self, ms):
        return True

    def deleteLater(self):
        self.deleted = True

    def errorString(self):
        return self._error_str


def install_fake_sd(monkeypatch, fake_app: FakeSDApp):
    """Install fake `sd` + `PySide6.QtCore` + `shiboken6` modules via monkeypatch."""
    sd_mod = types.ModuleType("sd")
    ctx_obj = types.SimpleNamespace(getSDApplication=lambda: fake_app)
    sd_mod.getContext = lambda: ctx_obj

    api_pkg = types.ModuleType("sd.api")
    api_pkg.__path__ = []
    sbs_pkg = types.ModuleType("sd.api.sbs")
    sbs_pkg.__path__ = []

    def make_sub(name, attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        return m

    modules = {
        "sd": sd_mod,
        "sd.api": api_pkg,
        "sd.api.sbs": sbs_pkg,
        "sd.api.apiexception": make_sub("sd.api.apiexception", {"APIException": FakeAPIException}),
        "sd.api.sdapplication": make_sub("sd.api.sdapplication", {"SDApplicationPath": FakeAppPath}),
        "sd.api.sdpackage": make_sub("sd.api.sdpackage", {"SDPackage": FakeSDPackage}),
        "sd.api.sdresource": make_sub("sd.api.sdresource", {"SDResource": FakeSDResource, "EmbedMethod": FakeEmbedMethod}),
        "sd.api.sdresourcefolder": make_sub("sd.api.sdresourcefolder", {"SDResourceFolder": FakeSDResourceFolder}),
        "sd.api.sdgraph": make_sub("sd.api.sdgraph", {"SDGraph": FakeSDGraph}),
        "sd.api.sdnode": make_sub("sd.api.sdnode", {"SDNode": FakeSDNode}),
        "sd.api.sdproperty": make_sub("sd.api.sdproperty", {
            "SDPropertyCategory": FakePropCat,
            "SDPropertyInheritanceMethod": FakeInheritance,
        }),
        "sd.api.sdhistoryutils": make_sub("sd.api.sdhistoryutils", {"SDHistoryUtils": FakeHistoryUtils}),
        "sd.api.sdbasetypes": make_sub("sd.api.sdbasetypes", {
            "int2": FakeInt2, "float2": FakeFloat2, "ColorRGB": FakeColorRGB, "ColorRGBA": FakeColorRGBA,
        }),
        "sd.api.sdtypefloat": make_sub("sd.api.sdtypefloat", {"SDTypeFloat": FakeSDTypeFloat}),
        "sd.api.sdtypeint": make_sub("sd.api.sdtypeint", {"SDTypeInt": FakeSDTypeInt}),
        "sd.api.sdtypestring": make_sub("sd.api.sdtypestring", {"SDTypeString": FakeSDTypeString}),
        "sd.api.sdtypebool": make_sub("sd.api.sdtypebool", {"SDTypeBool": FakeSDTypeBool}),
        "sd.api.sdtypedouble": make_sub("sd.api.sdtypedouble", {"SDTypeDouble": FakeSDTypeDouble}),
        "sd.api.sdtypetexture": make_sub("sd.api.sdtypetexture", {"SDTypeTexture": FakeSDTypeTexture}),
        "sd.api.sdvaluefloat": make_sub("sd.api.sdvaluefloat", {"SDValueFloat": FakeSDValueFloat}),
        "sd.api.sdvalueint": make_sub("sd.api.sdvalueint", {"SDValueInt": FakeSDValueInt}),
        "sd.api.sdvaluestring": make_sub("sd.api.sdvaluestring", {"SDValueString": FakeSDValueString}),
        "sd.api.sdvaluebool": make_sub("sd.api.sdvaluebool", {"SDValueBool": FakeSDValueBool}),
        "sd.api.sdvaluedouble": make_sub("sd.api.sdvaluedouble", {"SDValueDouble": FakeSDValueDouble}),
        "sd.api.sdvaluetexture": make_sub("sd.api.sdvaluetexture", {"SDValueTexture": FakeSDValueTexture}),
        "sd.api.sdtexture": make_sub("sd.api.sdtexture", {"SDTexture": FakeSDTexture}),
        "sd.api.sdgraphobjectframe": make_sub("sd.api.sdgraphobjectframe", {"SDGraphObjectFrame": type("SDGraphObjectFrame", (), {})}),
        "sd.api.sdgraphobjectcomment": make_sub("sd.api.sdgraphobjectcomment", {"SDGraphObjectComment": type("SDGraphObjectComment", (), {})}),
        "sd.api.sdgraphobjectpin": make_sub("sd.api.sdgraphobjectpin", {"SDGraphObjectPin": type("SDGraphObjectPin", (), {})}),
        "sd.api.sbs.sdsbscompgraph": make_sub("sd.api.sbs.sdsbscompgraph", {"SDSBSCompGraph": FakeSDCompGraph}),
        "sd.api.sbs.sdsbscompnode": make_sub("sd.api.sbs.sdsbscompnode", {"SDSBSCompNode": FakeSDNode}),
        "sd.api.sbs.sdsbsfunctiongraph": make_sub("sd.api.sbs.sdsbsfunctiongraph", {"SDSBSFunctionGraph": FakeSDFunctionGraph}),
        "sd.api.sbs.sdsbsfxmapgraph": make_sub("sd.api.sbs.sdsbsfxmapgraph", {"SDSBSFxMapGraph": FakeSDFxMapGraph}),
        "sd.api.sbs.sdsbsarexporter": make_sub("sd.api.sbs.sdsbsarexporter", {
            "SDSBSARExporter": FakeSBSARExporter,
            "SDCompressionMode": FakeCompressionMode,
        }),
    }
    pyside = types.ModuleType("PySide6")
    qtcore = make_sub("PySide6.QtCore", {"QTimer": FakeQTimer, "QProcess": FakeQProcess})
    shiboken = make_sub("shiboken6", {"isValid": lambda obj: True})
    modules["PySide6"] = pyside
    modules["PySide6.QtCore"] = qtcore
    modules["shiboken6"] = shiboken

    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def designer_env(monkeypatch, tmp_path):
    """Build a fresh isolated mock Designer Adapter + Context + Registry."""
    FakeQTimer.instances.clear()
    FakeQProcess.instances.clear()
    FakeHistoryUtils.transactions.clear()
    FakeSBSARExporter.export_hook = None

    install_dir = tmp_path / "designer_install"
    res_dir = tmp_path / "default_resources"
    install_dir.mkdir()
    res_dir.mkdir()
    for exe in ("sbscooker.exe", "sbsrender.exe", "sbsupdater.exe", "substance3d_baker.exe"):
        (install_dir / exe).write_bytes(b"FAKE-EXE-" + exe.encode("ascii"))

    pkg_path = tmp_path / "project.sbs"
    pkg_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><package><fileUID v="{11111111-1111-1111-1111-111111111111}"/>'
        '<dependencies/><content><graph><identifier v="main_graph"/></graph></content></package>',
        encoding="utf-8",
    )
    pkg = FakeSDPackage("{11111111-1111-1111-1111-111111111111}", str(pkg_path))
    graph = FakeSDCompGraph(pkg, "main_graph")
    pkg._resources.append(graph)
    pkg_mgr = FakePackageMgr(user_packages=[pkg])
    app = FakeSDApp(pkg_mgr, install_dir, res_dir)
    install_fake_sd(monkeypatch, app)

    # Clear cached host modules so they pick up fresh fake `sd` types cleanly.
    for mod_name in list(sys.modules):
        if mod_name == "designer_mcp_host" or mod_name.startswith("designer_mcp_host."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    # Stub install_reload_entrypoint so Adapter.__init__ does not register hooks globally.
    import designer_mcp_host.lifecycle as lifecycle_mod
    monkeypatch.setattr(lifecycle_mod, "install_reload_entrypoint", lambda: None)

    from designer_mcp_host.adapter import Adapter
    adapter = Adapter()
    adapter.qt_window = lambda: types.SimpleNamespace(window=lambda: None)
    ctx = Context("designer", adapter, "test-session")
    ctx.sync_document(fingerprint=False)
    registry = Registry(ctx)
    return types.SimpleNamespace(
        adapter=adapter,
        ctx=ctx,
        registry=registry,
        app=app,
        pkg_mgr=pkg_mgr,
        pkg=pkg,
        graph=graph,
        install_dir=install_dir,
        res_dir=res_dir,
        tmp_path=tmp_path,
    )


# ===========================================================================
# 0. Contract & Handler Parity (133/133) + Schema Keyword Audit
# ===========================================================================
def test_contract_133_parity_and_schema_audit(designer_env):
    tool_list = designer_tools()
    tool_names = [t["name"] for t in tool_list]
    assert len(tool_names) == 133
    assert len(set(tool_names)) == 133
    for t in tool_list:
        unsupported = audit_schema_keywords(t["inputSchema"])
        assert unsupported == [], f"{t['name']} has unsupported schema keywords: {unsupported}"
    adapter = designer_env.adapter
    assert set(adapter.handlers.keys()) == set(tool_names)
    assert len(adapter.handlers) == 133
    # Registry registers 133 domain tools + 10 core tools = 143
    assert len(designer_env.registry.operations) == 143


# ===========================================================================
# 1. DS-01: Atomic preset_write(apply=True), merge semantics & verified rollback
# ===========================================================================
def test_ds01_preset_write_readonly_precheck_leaves_preset_untouched(designer_env):
    adapter, graph = designer_env.adapter, designer_env.graph
    p_rough = FakeSDProperty("roughness", FakePropCat.Input, FakeSDTypeFloat(), read_only=True, connectable=False)
    graph._props[(FakePropCat.Input, "roughness")] = p_rough
    graph._values[(FakePropCat.Input, "roughness")] = FakeSDValueFloat(0.5)
    g_ref = adapter.ref(graph, "graph")

    with pytest.raises(PreconditionError) as exc_info:
        adapter.op_preset_write({
            "graph": g_ref,
            "label": "brass",
            "values": {"roughness": {"type": "float", "value": 0.2}},
            "apply": True,
        })
    assert exc_info.value.code == "read_only_property"
    # Critical DS-01 assertion: preset was NEVER written before pre-check failed!
    assert graph.getPreset("brass") is None


def test_ds01_preset_write_merge_semantics_and_apply_false(designer_env):
    adapter, graph = designer_env.adapter, designer_env.graph
    for name, init in (("roughness", 0.5), ("metallic", 0.0)):
        p = FakeSDProperty(name, FakePropCat.Input, FakeSDTypeFloat(), connectable=False)
        graph._props[(FakePropCat.Input, name)] = p
        graph._values[(FakePropCat.Input, name)] = FakeSDValueFloat(init)
    g_ref = adapter.ref(graph, "graph")

    # apply=False creates preset without mutating graph inputs
    res1 = adapter.op_preset_write({
        "graph": g_ref,
        "label": "brass",
        "tags": "metal",
        "values": {"metallic": {"type": "float", "value": 1.0}},
        "apply": False,
    })
    assert res1["applied"] is None
    assert graph.getPropertyValue(graph.getPropertyFromId("metallic", FakePropCat.Input)).get() == 0.0

    # Merge (replace=False, apply=True): default apply_scope='merged' applies FULL merged preset
    res2 = adapter.op_preset_write({
        "graph": g_ref,
        "label": "brass",
        "values": {"roughness": {"type": "float", "value": 0.2}},
        "replace": False,
        "apply": True,
    })
    assert res2["apply_scope"] == "merged"
    assert set(res2["applied"].keys()) == {"metallic", "roughness"}
    assert graph.getPropertyValue(graph.getPropertyFromId("metallic", FakePropCat.Input)).get() == 1.0
    assert graph.getPropertyValue(graph.getPropertyFromId("roughness", FakePropCat.Input)).get() == 0.2

    # Merge with explicit apply_scope='provided' applies ONLY supplied values
    graph._values[(FakePropCat.Input, "metallic")] = FakeSDValueFloat(0.25)
    res3 = adapter.op_preset_write({
        "graph": g_ref,
        "label": "brass",
        "values": {"roughness": {"type": "float", "value": 0.3}},
        "replace": False,
        "apply": True,
        "apply_scope": "provided",
    })
    assert res3["apply_scope"] == "provided"
    assert set(res3["applied"].keys()) == {"roughness"}
    assert graph.getPropertyValue(graph.getPropertyFromId("metallic", FakePropCat.Input)).get() == 0.25


def test_ds01_preset_write_second_setter_and_readback_failure_full_rollback(designer_env):
    adapter, graph = designer_env.adapter, designer_env.graph
    for name, init in (("k1", 0.1), ("k2", 0.2)):
        p = FakeSDProperty(name, FakePropCat.Input, FakeSDTypeFloat(), connectable=False)
        graph._props[(FakePropCat.Input, name)] = p
        graph._values[(FakePropCat.Input, name)] = FakeSDValueFloat(init)
    g_ref = adapter.ref(graph, "graph")

    # Case A: No prior preset + 2nd setter fails -> preset removed & k1 restored & verified
    calls = {"k2": 0}
    def fail_first_set():
        calls["k2"] += 1
        if calls["k2"] == 1:
            raise FakeAPIException("setter 2 boom")
    graph._fail_set_keys["k2"] = fail_first_set

    res = adapter.op_preset_write({
        "graph": g_ref,
        "label": "fresh",
        "values": {"k1": {"type": "float", "value": 0.9}, "k2": {"type": "float", "value": 0.8}},
        "apply": True,
    })
    assert res["status"] == "partial_failure"
    assert res["changes_applied"] is False
    assert res["recovery"]["rolled_back"] is True
    assert res["recovery"]["verified"] is True
    assert graph.getPreset("fresh") is None
    assert graph.getPropertyValue(graph.getPropertyFromId("k1", FakePropCat.Input)).get() == pytest.approx(0.1)

    # Case B: Prior preset exists + final readback failure -> restores prior preset, tags & inputs
    graph._fail_set_keys.clear()
    adapter.op_preset_write({
        "graph": g_ref,
        "label": "existing",
        "tags": "orig-tag",
        "values": {"k1": {"type": "float", "value": 0.4}},
        "apply": False,
    })
    read_hits = {"k1": 0}
    def fail_on_final_readback():
        read_hits["k1"] += 1
        # 1st read is pre-freeze before mutation; 2nd read is final readback after setters; 3rd is rollback verification
        if read_hits["k1"] == 2:
            raise FakeAPIException("readback boom")
    graph._fail_get_keys["k1"] = fail_on_final_readback

    res_rb = adapter.op_preset_write({
        "graph": g_ref,
        "label": "existing",
        "tags": "new-tag",
        "values": {"k1": {"type": "float", "value": 0.9}},
        "replace": True,
        "apply": True,
    })
    assert res_rb["status"] == "partial_failure"
    assert res_rb["recovery"]["rolled_back"] is True
    assert res_rb["recovery"]["verified"] is True
    assert graph.getPreset("existing").getUserTags() == "orig-tag"
    assert graph.getPropertyValue(graph.getPropertyFromId("k1", FakePropCat.Input)).get() == pytest.approx(0.1)

    # Case C: Unverifiable rollback (readback keeps failing during verification) -> forbids auto-retry & reports keys
    graph._fail_get_keys["k1"] = lambda: (_ for _ in ()).throw(FakeAPIException("persistent read error"))
    # Allow pre-freeze once, then fail persistently
    c_hits = {"n": 0}
    def fail_after_freeze():
        c_hits["n"] += 1
        if c_hits["n"] >= 2:
            raise FakeAPIException("persistent read error")
    graph._fail_get_keys["k1"] = fail_after_freeze
    res_unv = adapter.op_preset_write({
        "graph": g_ref,
        "label": "existing",
        "values": {"k1": {"type": "float", "value": 0.7}},
        "apply": True,
    })
    assert res_unv["recovery"]["rolled_back"] is False
    assert res_unv["recovery"]["auto_retry_allowed"] is False
    assert "k1" in res_unv["recovery"]["unverified_keys"]
    assert res_unv["changes_applied"] == "unknown"


# ===========================================================================
# 2. DS-02: File write lifecycle tracking & decoupled metadata / post-process
# ===========================================================================
def test_ds02_export_outputs_annotation_failure_keeps_saved_file(designer_env, tmp_path):
    adapter, graph = designer_env.adapter, designer_env.graph
    node = graph.newNode("sbs::compositing::output")
    tex = FakeSDTexture(width=4, height=4, pixel_format=FakePixelFormat.RGBA8, bit_depth_written=8)
    out_prop = node.getPropertyFromId("out", FakePropCat.Output)
    node._values[(FakePropCat.Output, "out")] = FakeSDValueTexture(tex)
    node._fail_annotation_read = True

    g_ref = adapter.ref(graph, "graph")
    n_ref = adapter.ref(adapter.bind_node(node, graph), "node")
    out_path = tmp_path / "new.png"

    accepted = adapter.op_export_outputs({
        "graph": g_ref,
        "outputs": [{"node": n_ref, "output": "out", "path": str(out_path)}],
    })
    FakeQTimer.instances[-1].fire()
    job = designer_env.ctx.jobs.get(accepted["job_id"]).snapshot()

    assert job["state"] == "failed"
    assert out_path.is_file()
    # DS-02 critical assertion: written file NEVER vanishes into changes_applied=False, files=[]!
    assert job["data"]["changes_applied"] is True
    assert len(job["data"]["files"]) == 1
    assert job["data"]["files"][0]["path"] == str(out_path)
    assert job["data"]["files"][0]["stage"] == "verified"
    assert str(out_path) in job["data"]["completed"]
    assert job["data"]["metadata_errors"]


def test_ds02_save_texture_reprobes_path_when_native_save_raises(designer_env, tmp_path):
    adapter = designer_env.adapter
    p_written = tmp_path / "wrote_then_raised.png"
    p_unchanged = tmp_path / "failed_clean.png"

    def write_and_throw(path, cs):
        write_png(Path(path))
        raise FakeAPIException("native save threw after writing bytes")

    tex1 = FakeSDTexture(save_hook=write_and_throw)
    with pytest.raises(HostError) as exc1:
        adapter.save_texture(tex1, str(p_written))
    assert exc1.value.data["file_outcome"] == "written_despite_error"
    assert exc1.value.data["changes_applied"] is True

    tex2 = FakeSDTexture(save_hook=lambda p, c: (_ for _ in ()).throw(FakeAPIException("failed before write")))
    with pytest.raises(HostError) as exc2:
        adapter.save_texture(tex2, str(p_unchanged))
    assert exc2.value.data["file_outcome"] == "unchanged"
    assert exc2.value.data["changes_applied"] is False


def test_ds02_export_two_images_restores_preexisting_backup_and_tracks_ledger(designer_env, tmp_path):
    adapter, graph = designer_env.adapter, designer_env.graph
    n1 = graph.newNode("sbs::compositing::output")
    n2 = graph.newNode("sbs::compositing::output")
    existing_path = write_png(tmp_path / "existing.png", width=2, height=2)
    prior_sha = hashlib.sha256(existing_path.read_bytes()).hexdigest()
    # Ensure mtime differs when overwritten
    os.utime(existing_path, (time.time() - 10, time.time() - 10))
    second_path = tmp_path / "second.png"

    n1._values[(FakePropCat.Output, "out")] = FakeSDValueTexture(FakeSDTexture(width=4, height=4))
    n2._values[(FakePropCat.Output, "out")] = FakeSDValueTexture(
        FakeSDTexture(save_hook=lambda p, c: (_ for _ in ()).throw(FakeAPIException("second save failed")))
    )

    g_ref = adapter.ref(graph, "graph")
    r1 = adapter.ref(adapter.bind_node(n1, graph), "node")
    r2 = adapter.ref(adapter.bind_node(n2, graph), "node")

    accepted = adapter.op_export_outputs({
        "graph": g_ref,
        "overwrite": True,
        "outputs": [
            {"node": r1, "output": "out", "path": str(existing_path)},
            {"node": r2, "output": "out", "path": str(second_path)},
        ],
    })
    FakeQTimer.instances[-1].fire()
    job = designer_env.ctx.jobs.get(accepted["job_id"]).snapshot()
    assert job["state"] == "failed"
    # Preexisting file was restored from backup and verified by SHA-256!
    assert hashlib.sha256(existing_path.read_bytes()).hexdigest() == prior_sha
    assert job["data"]["restored_backups"][0]["hash_verified"] is True
    assert len(job["data"]["file_ledger"]) == 2


def test_ds02_publish_sbsar_postprocess_error_reports_written_archive(designer_env, tmp_path, monkeypatch):
    adapter, pkg = designer_env.adapter, designer_env.pkg
    sbsar_path = tmp_path / "out.sbsar"
    p_ref = adapter.ref(pkg, "package")

    # Inject post-process failure AFTER native exporter writes out.sbsar
    monkeypatch.setattr(adapter, "package_info", lambda *a, **k: (_ for _ in ()).throw(FakeAPIException("post-export info boom")))

    accepted = adapter.op_publish_sbsar({"package": p_ref, "path": str(sbsar_path)})
    FakeQTimer.instances[-1].fire()
    job = designer_env.ctx.jobs.get(accepted["job_id"]).snapshot()

    assert job["state"] == "failed"
    assert sbsar_path.is_file()
    assert job["data"]["changes_applied"] is True
    assert job["data"]["files"][0]["path"] == str(sbsar_path)
    assert job["data"]["files"][0]["stage"] == "written"


def test_ds02_viewer_snapshot_postprocess_error_retains_both_files(designer_env, tmp_path, monkeypatch):
    adapter, graph = designer_env.adapter, designer_env.graph
    node = graph.newNode("sbs::compositing::output")
    node._values[(FakePropCat.Output, "out")] = FakeSDValueTexture(FakeSDTexture(width=4, height=4))
    n_ref = adapter.ref(adapter.bind_node(node, graph), "node")

    fake_panel = types.SimpleNamespace(isVisible=lambda: True)
    v_ref = adapter.ref(fake_panel, "qt_viewer")
    monkeypatch.setattr(adapter, "viewer_widget", lambda ref: fake_panel)
    calls = {"state": 0}
    def fake_viewer_state(panel):
        calls["state"] += 1
        if calls["state"] == 1:
            return {"kind": "3d", "title": "3D View", "control_state_sha256": "abc", "size": [64, 64]}
        raise FakeAPIException("post-capture viewer_state boom")
    monkeypatch.setattr(adapter, "viewer_state", fake_viewer_state)

    def fake_capture(win, panel, opts):
        write_png(Path(opts["path"]), 8, 8)
        return {"path": opts["path"], "width": 8, "height": 8}
    fake_win_cap = types.ModuleType("substance_mcp_common.windows_capture")
    fake_win_cap.capture = fake_capture
    monkeypatch.setitem(sys.modules, "substance_mcp_common.windows_capture", fake_win_cap)

    vp = tmp_path / "viewer.png"
    op = tmp_path / "native.png"
    res = adapter.op_viewer_snapshot({
        "viewer": v_ref,
        "node": n_ref,
        "output": "out",
        "path": str(vp),
        "output_path": str(op),
    })
    assert res["status"] == "partial_failure"
    assert res["changes_applied"] is True
    assert vp.is_file() and op.is_file()
    assert len(res["data"]["files"]) == 2
    assert {f["path"] for f in res["data"]["files"]} == {str(vp), str(op)}


# ===========================================================================
# 3. DS-03 & DS-06: Expected outputs verification & atomic no-clobber publish
# ===========================================================================
def test_ds03_render_expected_outputs_rejects_missing_extra_empty_wrong_format_and_collision(designer_env, tmp_path):
    adapter = designer_env.adapter
    sbsar = tmp_path / "mat.sbsar"
    sbsar.write_bytes(b"SBSAR-HEADER-1234567890")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    # 1) Template collision (same filename for 2 outputs) rejected BEFORE staging!
    with pytest.raises(PreconditionError) as exc_col:
        adapter.op_cli_render({
            "input": str(sbsar),
            "output_dir": str(out_dir),
            "graph": "pkg:///mat",
            "outputs": ["basecolor", "roughness"],
            "output_name": "{inputName}",
        })
    assert exc_col.value.code == "render_output_name_collision"
    assert list(out_dir.iterdir()) == []

    # 2) Request A + B, supply ONLY A -> rejected, destination untouched, stage retained
    spec, amb = adapter._resolve_render_spec(str(sbsar), {
        "graph": "pkg:///mat",
        "outputs": ["Color", "Roughness"],
        "output_name": "{outputNodeName}",
        "format": "png",
    })
    assert not amb
    staged = adapter.cli_stage(out_dir, (".png",), expected_spec=spec)
    write_png(staged["stage"] / "Color.png")
    with pytest.raises(HostError) as exc_miss:
        adapter.cli_publish(staged)
    assert exc_miss.value.code == "cli_output_mismatch"
    assert "Roughness.png" in exc_miss.value.data["missing_required"]
    assert not (out_dir / "Color.png").exists()
    assert staged["stage"].is_dir()

    # 3) Supply A + B + unexpected C -> rejected, destination untouched
    write_png(staged["stage"] / "Roughness.png")
    write_png(staged["stage"] / "ExtraC.png")
    with pytest.raises(HostError) as exc_extra:
        adapter.cli_publish(staged)
    assert exc_extra.value.code == "cli_output_mismatch"
    assert "ExtraC.png" in exc_extra.value.data["unexpected"]
    assert not (out_dir / "Color.png").exists()
    (staged["stage"] / "ExtraC.png").unlink()

    # 4) Empty 0-byte file -> rejected
    (staged["stage"] / "Roughness.png").write_bytes(b"")
    with pytest.raises(HostError) as exc_empty:
        adapter.cli_publish(staged)
    assert exc_empty.value.code == "cli_output_mismatch"
    assert "Roughness.png" in exc_empty.value.data["missing_required"]

    # 5) Wrong format (JPEG bytes inside Roughness.png) -> rejected
    (staged["stage"] / "Roughness.png").write_bytes(make_jpeg_bytes())
    with pytest.raises(HostError) as exc_fmt:
        adapter.cli_publish(staged)
    assert exc_fmt.value.code == "cli_output_mismatch"
    assert any(m["reason"] == "format_mismatch" for m in exc_fmt.value.data["spec_mismatches"])

    # 6) Exact 100% match -> published atomically!
    write_png(staged["stage"] / "Roughness.png")
    published = adapter.cli_publish(staged)
    assert len(published) == 2
    assert (out_dir / "Color.png").is_file() and (out_dir / "Roughness.png").is_file()
    assert not staged["stage"].exists()


def test_ds03_ambiguous_usage_selection_withholds_delivery(designer_env, tmp_path):
    adapter = designer_env.adapter
    sbsar = tmp_path / "ambig.sbsar"
    sbsar.write_bytes(b"SBSAR-HEADER-1234567890")
    out_dir = tmp_path / "out_ambig"
    out_dir.mkdir()
    spec, amb = adapter._resolve_render_spec(str(sbsar), {"usages": ["baseColor"]})
    assert amb is True
    staged = adapter.cli_stage(out_dir, (".png",), expected_spec=spec, ambiguous_selection=amb)
    write_png(staged["stage"] / "maybe.png")
    with pytest.raises(HostError) as exc:
        adapter.cli_publish(staged)
    assert exc.value.code == "ambiguous_output_selection"
    assert exc.value.data["destination_modified"] is False
    assert not (out_dir / "maybe.png").exists()


def test_ds06_atomic_no_clobber_and_external_modification_protection(designer_env, tmp_path):
    adapter = designer_env.adapter
    out_dir = tmp_path / "race"
    out_dir.mkdir()

    # Race with overwrite=False: competing process creates B.png AFTER cli_stage preflight!
    spec, _ = adapter._resolve_render_spec(str(tmp_path / "m.sbsar"), {
        "outputs": ["A", "B"],
        "output_name": "{outputNodeName}",
        "format": "png",
    })
    staged = adapter.cli_stage(out_dir, (".png",), overwrite=False, expected_spec=spec)
    write_png(staged["stage"] / "A.png", 4, 4)
    write_png(staged["stage"] / "B.png", 4, 4)

    # Competing writer lands B.png in destination right before publish!
    competitor_bytes = make_png_bytes(8, 8)
    (out_dir / "B.png").write_bytes(competitor_bytes)

    with pytest.raises(HostError) as exc:
        adapter.cli_publish(staged)
    assert exc.value.code == "cli_publish_failed"
    # Competing B.png MUST be preserved intact, and A.png from this job MUST be rolled back!
    assert (out_dir / "B.png").read_bytes() == competitor_bytes
    assert not (out_dir / "A.png").exists()

    # Race with overwrite=True: external writer mutates existing file after preflight digest capture!
    existing = out_dir / "Target.png"
    existing.write_bytes(make_png_bytes(2, 2))
    spec2, _ = adapter._resolve_render_spec(str(tmp_path / "m.sbsar"), {
        "outputs": ["Target"],
        "output_name": "{outputNodeName}",
        "format": "png",
    })
    staged2 = adapter.cli_stage(out_dir, (".png",), overwrite=True, expected_spec=spec2)
    write_png(staged2["stage"] / "Target.png", 4, 4)
    # External writer modifies Target.png before publish!
    external_edit = make_png_bytes(16, 16)
    existing.write_bytes(external_edit)
    with pytest.raises(HostError) as exc2:
        adapter.cli_publish(staged2)
    assert exc2.value.code == "cli_publish_failed"
    assert existing.read_bytes() == external_edit


# ===========================================================================
# 4. DS-04: Lossless full-stream archive inventory (>1 MiB, UTF-8 split, truncation)
# ===========================================================================
def test_ds04_lossless_archive_inventory_over_1mib_and_utf8_split():
    from designer_mcp_host.cli_jobs import native_report

    # 1) G1 + >1.2 MiB whitespace + G2 (previous 1 MiB tail buffer lost G1!)
    payload = (
        "GRAPH-URL pkg:///G1_한글\n"
        "INPUT tint float4\n"
        "OUTPUT basecolor baseColor\n"
        + (" " * (1200 * 1024))
        + "\nGRAPH-URL pkg:///G2\n"
        "OUTPUT roughness roughness\n"
    ).encode("utf-8")

    # Feed in 7-byte chunks so multi-byte Korean UTF-8 characters split mid-sequence!
    chunks = [payload[i:i + 7] for i in range(0, len(payload), 7)]
    inv = parse_archive_inventory(chunks, truncated=False)
    assert inv["inventory_complete"] is True
    assert inv["comparison_allowed"] is True
    assert inv["encoding_errors"] is False
    assert [g["url"] for g in inv["graphs"]] == ["pkg:///G1_한글", "pkg:///G2"]

    # 2) Truncated stream -> inventory_complete=False & native_report refused!
    inv_trunc = parse_archive_inventory(payload, truncated=True)
    assert inv_trunc["inventory_complete"] is False
    assert inv_trunc["comparison_allowed"] is False
    assert native_report('{"ok": true}', truncated=True) is None
    assert native_report('{"ok": true}', truncated=False) == {"ok": True}

    # 3) Genuine invalid UTF-8 bytes -> encoding_errors=True & inventory_complete=False
    bad_utf8 = b"GRAPH-URL pkg:///G1_\xff\xfe\nOUTPUT out baseColor\n"
    inv_bad = parse_archive_inventory(bad_utf8, truncated=False)
    assert inv_bad["encoding_errors"] is True
    assert inv_bad["inventory_complete"] is False


def test_ds04_cli_info_boundary_and_preserves_prior_verified_inventory(designer_env, tmp_path):
    adapter = designer_env.adapter
    sbsar = tmp_path / "demo.sbsar"
    sbsar.write_bytes(b"SBSAR-PAYLOAD-1234567890")

    good_text = (
        "GRAPH-URL pkg:///G1\nOUTPUT basecolor baseColor\n"
        + (" " * 120)
        + "\nGRAPH-URL pkg:///G2\nOUTPUT roughness roughness\n"
    ).encode("utf-8")

    # Exact byte-limit boundary -> complete!
    accepted1 = adapter.op_cli_info({"input": str(sbsar), "max_log_bytes": len(good_text)})
    FakeQTimer.instances[-1].fire()  # launch.begin()
    proc1 = FakeQProcess.instances[-1]
    proc1._state = FakeQProcess.ProcessState.Running
    proc1.started.emit()
    proc1._stdout_buf.extend(good_text)
    proc1.readyReadStandardOutput.emit()
    proc1.finished.emit(0, FakeQProcess.ExitStatus.NormalExit)
    j1 = designer_env.ctx.jobs.get(accepted1["job_id"]).snapshot()
    assert j1["state"] == "succeeded"
    assert j1["data"]["stdout_truncated"] is False
    assert j1["data"]["archive_inventory"]["inventory_complete"] is True
    assert len(j1["data"]["archive_inventory"]["graphs"]) == 2

    # Boundary - 1 byte -> truncated, inventory_complete=False, prior verified inventory NOT overwritten!
    accepted2 = adapter.op_cli_info({"input": str(sbsar), "max_log_bytes": len(good_text) - 1})
    FakeQTimer.instances[-1].fire()
    proc2 = FakeQProcess.instances[-1]
    proc2._state = FakeQProcess.ProcessState.Running
    proc2.started.emit()
    proc2._stdout_buf.extend(good_text)
    proc2.readyReadStandardOutput.emit()
    proc2.finished.emit(0, FakeQProcess.ExitStatus.NormalExit)
    j2 = designer_env.ctx.jobs.get(accepted2["job_id"]).snapshot()
    assert j2["data"]["stdout_truncated"] is True
    assert j2["data"]["archive_inventory"]["inventory_complete"] is False
    assert j2["data"]["prior_verified_inventory_preserved"] is True
    cached = next(iter(adapter._verified_inventories.values()))
    assert cached["inventory_complete"] is True
    assert len(cached["graphs"]) == 2


# ===========================================================================
# 5. DS-05: Strict finite JSON & non-bool numeric option validation
# ===========================================================================
def test_ds05_strict_json_and_numeric_option_validation():
    # ±1e999, NaN, Infinity rejected
    for bad in ("1e999", "-1e999", "NaN", "Infinity", "-Infinity"):
        with pytest.raises(PreconditionError) as exc:
            strict_json_loads(f'{{"x": {bad}}}')
        assert exc.value.code == "nonfinite_json_number"

    # Nested non-finite float rejected
    with pytest.raises(PreconditionError):
        validate_finite_tree({"a": [1.0, float("inf")]})

    # bool passed as numeric baker option rejected
    with pytest.raises(PreconditionError) as exc_b:
        validate_baker_option("projection.max_depth", True)
    assert exc_b.value.code == "invalid_numeric_option"

    with pytest.raises(PreconditionError):
        validate_baker_option("padding_radius", False)

    # 0 boundary & normal float & explicit bool option accepted
    assert validate_baker_option("projection.max_depth", 0) == "0"
    assert validate_baker_option("projection.max_depth", 0.25) == "0.25"
    assert validate_baker_option("padding_radius", 0) == "0"
    assert validate_baker_option("projection.cull_backfaces", True) == "true"

    # bool -> double rejected in render values; explicit bool accepted
    with pytest.raises(PreconditionError):
        encode_render_set_values({"rough": {"type": "double", "value": True}})
    with pytest.raises(PreconditionError):
        encode_render_set_values({"rough": True})
    assert encode_render_set_values({"flag": {"type": "bool", "value": True}}) == [("flag", "1")]
    assert encode_render_set_values({"rough": {"type": "double", "value": 0.0}}) == [("rough", "0.0")]


# ===========================================================================
# 6. DS-07: Deletion preflight & SBS backup verification
# ===========================================================================
def test_ds07_deletion_preflight_blocks_referenced_folder_and_unreadable_pkg(designer_env, tmp_path):
    adapter, pkg, graph, pkg_mgr = designer_env.adapter, designer_env.pkg, designer_env.graph, designer_env.pkg_mgr

    # Create target bitmap + folder containing it + unused bitmap
    bmp_used = FakeSDResource(pkg, "used_tex")
    folder = FakeSDResourceFolder(pkg, "tex_folder", children=[bmp_used])
    bmp_unused = FakeSDResource(pkg, "unused_tex")
    pkg._resources.extend([bmp_used, folder, bmp_unused])

    # Reference 1: inside a nested function property graph
    owner_node = graph.newNode("sbs::compositing::blend")
    fn_graph = FakeSDFunctionGraph(pkg, "nested_fn")
    fn_graph.newInstanceNode(bmp_used)
    owner_node._prop_graphs["intensity"] = fn_graph

    # Reference 2: inside an owned FX-Map graph
    fx_graph = FakeSDFxMapGraph(pkg, "owned_fx")
    fx_graph.newInstanceNode(bmp_used)
    fx_owner = FakeSDNode("fx_owner", FakeSDDefinition("fxmap"), referenced=fx_graph)
    graph._nodes.append(fx_owner)

    # Deleting used resource -> blocked with 2 instances!
    used_ref = adapter.ref(bmp_used, "resource")
    with pytest.raises(PreconditionError) as exc_used:
        adapter.op_resource_delete({"resource": used_ref})
    assert exc_used.value.code == "resource_referenced"
    assert len(exc_used.value.data["instances"]) == 2
    assert not bmp_used.deleted

    # Deleting folder containing referenced sub-resource -> blocked!
    folder_ref = adapter.ref(folder, "resource")
    with pytest.raises(PreconditionError) as exc_folder:
        adapter.op_resource_delete({"resource": folder_ref})
    assert exc_folder.value.code == "resource_referenced"

    # Reference via metadata URL candidate -> blocked!
    bmp_meta = FakeSDResource(pkg, "meta_ref_tex")
    pkg._resources.append(bmp_meta)
    pkg._meta.setPropertyURLFromResource("preview_tex", bmp_meta)
    meta_ref = adapter.ref(bmp_meta, "resource")
    with pytest.raises(PreconditionError) as exc_meta:
        adapter.op_resource_delete({"resource": meta_ref})
    assert exc_meta.value.code == "resource_referenced"
    assert len(exc_meta.value.data["metadata_candidates"]) == 1

    # Unreadable package loaded -> blocks even unused resource deletion!
    bad_pkg = FakeSDPackage("{99999999-9999-9999-9999-999999999999}", str(tmp_path / "broken.sbs"), unreadable=True)
    pkg_mgr._user.append(bad_pkg)
    unused_ref = adapter.ref(bmp_unused, "resource")
    with pytest.raises(PreconditionError) as exc_inc:
        adapter.op_resource_delete({"resource": unused_ref})
    assert exc_inc.value.code == "dependency_scope_incomplete"
    assert not bmp_unused.deleted

    # Remove unreadable package; add installed read-only library (must NOT block user deletion!)
    pkg_mgr._user.remove(bad_pkg)
    lib_pkg = FakeSDPackage("{88888888-8888-8888-8888-888888888888}", str(designer_env.res_dir / "lib.sbs"))
    pkg_mgr._user.append(lib_pkg)
    del_res = adapter.op_resource_delete({"resource": unused_ref})
    assert del_res["deleted"] == "pkg:///unused_tex"
    assert bmp_unused.deleted is True


def test_ds07_sbs_backup_verification_real_sample_and_failures(designer_env, tmp_path):
    from designer_mcp_host.packages import verify_sbs_backup

    # 1) Verify against real sample SBS file in repository
    sample_sbs = Path(__file__).resolve().parent.parent / "samples" / "designer-material-demo.sbs"
    if sample_sbs.is_file():
        v_real = verify_sbs_backup(
            sample_sbs,
            expected_identifiers=["mcp_material", "mcp_fxmap_sample"],
            expected_dependencies=["sbs://3d_viewer.sbs"],
        )
        assert v_real["valid_recovery_basis"] is True
        assert v_real["reopenable"] is True

    # 2) op_package_save(mode="copy") rejects corrupt / truncated / missing-identifier backups!
    adapter, pkg, pkg_mgr = designer_env.adapter, designer_env.pkg, designer_env.pkg_mgr
    p_ref = adapter.ref(pkg, "package")

    # Broken XML copy -> rejected
    bad_copy = tmp_path / "bad_copy.sbs"
    pkg_mgr.save_copy_hook = lambda p, dest: Path(dest).write_text("<package><broken", encoding="utf-8")
    with pytest.raises(HostError) as exc_bad:
        adapter.op_package_save({"package": p_ref, "mode": "copy", "path": str(bad_copy)})
    assert exc_bad.value.code == "backup_verification_failed"
    assert exc_bad.value.data["valid_recovery_basis"] is False

    # Missing identifier copy -> rejected
    missing_id_copy = tmp_path / "missing_id.sbs"
    pkg_mgr.save_copy_hook = lambda p, dest: Path(dest).write_text(
        '<?xml version="1.0"?><package><content><graph><identifier v="wrong_name"/></graph></content></package>',
        encoding="utf-8",
    )
    with pytest.raises(HostError) as exc_mid:
        adapter.op_package_save({"package": p_ref, "mode": "copy", "path": str(missing_id_copy)})
    assert "missing_identifiers" in exc_mid.value.data["verification"]["issues"]

    # Valid copy -> succeeds with valid_recovery_basis=True & compare detects live change
    good_copy = tmp_path / "good_copy.sbs"
    pkg_mgr.save_copy_hook = lambda p, dest: Path(dest).write_text(
        '<?xml version="1.0"?><package><fileUID v="{11111111-1111-1111-1111-111111111111}"/>'
        '<dependencies/><content><graph><identifier v="main_graph"/></graph></content></package>',
        encoding="utf-8",
    )
    saved = adapter.op_package_save({"package": p_ref, "mode": "copy", "path": str(good_copy)})
    assert saved["valid_recovery_basis"] is True
    assert saved["sha256"]

    # Mutate live package and compare against isolated backup
    pkg._resources.append(FakeSDResource(pkg, "added_after_backup"))
    cmp = adapter.compare_package_with_backup(pkg, good_copy)
    assert cmp["identifiers_match"] is False
    assert cmp["added_in_live"] == ["added_after_backup"]


# ===========================================================================
# 7. DS-08: Interop history keying & repeated identical last_error handling
# ===========================================================================
def test_ds08_interop_history_rotation_and_repeated_error_attribution(designer_env):
    adapter, pkg, app = designer_env.adapter, designer_env.pkg, designer_env.app
    interop = app._interop
    p_ref = adapter.ref(pkg, "package")

    # 1) Receiver not installed -> PreconditionError
    interop.stager_installed = False
    with pytest.raises(PreconditionError) as exc_ni:
        adapter.op_interop_send({"package": p_ref, "destination": "stager"})
    assert exc_ni.value.code == "receiver_not_installed"
    interop.stager_installed = True

    # 2) Clean send -> dispatch_returned=True, receiver_confirmed=False, keyed with generation+digest+req_id
    adapter.begin_request("req-1", "designer_interop_send")
    r1 = adapter.op_interop_send({"package": p_ref, "destination": "painter"})
    adapter.end_request()
    assert r1["dispatch_returned"] is True
    assert r1["receiver_confirmed"] is False
    assert r1["error_attribution"] == "none"
    assert r1["request_id"] == "req-1"
    assert r1["digest"]

    st1 = adapter.op_interop_status({"package": p_ref})
    assert len(st1["history"]) == 1

    # 3) File close/reopen lifecycle event clears/rotates history for same UID!
    adapter.record_event("after_file_closed", [pkg.getFilePath(), True])
    st2 = adapter.op_interop_status({"package": p_ref})
    assert st2["history"] == []

    # 4) First non-empty last_error -> attributed_error raises HostError
    interop.next_errors = ["IPC channel busy"]
    with pytest.raises(HostError) as exc_e1:
        adapter.op_interop_send({"package": p_ref, "destination": "painter"})
    assert exc_e1.value.code == "interop_send_error"
    assert exc_e1.value.data["error_attribution"] == "attributed_error"

    # 5) Second dispatch with IDENTICAL non-empty last_error -> outcome_unknown, NO auto-retransmit!
    interop.next_errors = ["IPC channel busy"]
    r_dup = adapter.op_interop_send({"package": p_ref, "destination": "painter"})
    assert r_dup["status"] == "outcome_unknown"
    assert r_dup["dispatch_returned"] is True
    assert r_dup["error_attribution"] == "error_attribution_unknown"
    assert r_dup["receiver_confirmed"] is False
    assert r_dup["auto_retransmit_allowed"] is False


# ===========================================================================
# 8. DS-09: Fingerprint-keyed CLI probe cache, async probe & single deadline timer
# ===========================================================================
def test_ds09_cli_probe_fingerprint_invalidation_and_async_probe(designer_env, monkeypatch):
    adapter, install_dir = designer_env.adapter, designer_env.install_dir
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if "--version" in argv:
            return types.SimpleNamespace(returncode=0, stdout="16.1.0", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="--set-output-bit-depth --set-output-colorspace", stderr="")

    monkeypatch.setattr("subprocess.run", fake_run)

    # First probe executes subprocess & caches by fingerprint
    p1 = adapter.op_cli_probe({"binary": "sbsrender"})
    assert "--set-output-bit-depth" in p1["supported_flags"]
    assert p1["version"] == "16.1.0"
    n_after_first = len(calls)

    # Second probe with unchanged binary hits cache (0 new calls)
    p2 = adapter.op_cli_probe({"binary": "sbsrender"})
    assert len(calls) == n_after_first
    assert p2["fingerprint"] == p1["fingerprint"]

    # Swapping binary on disk (different size) invalidates cache immediately!
    exe = install_dir / "sbsrender.exe"
    exe.write_bytes(b"UPDATED-NEW-VERSION-BINARY-CONTENT-16.2.0")
    p3 = adapter.op_cli_probe({"binary": "sbsrender"})
    assert len(calls) > n_after_first
    assert p3["fingerprint"]["size"] == exe.stat().st_size

    # Non-blocking async_probe path queues a cancellable job
    accepted = adapter.op_cli_probe({"binary": "sbscooker", "async_probe": True})
    assert accepted["status"] == "accepted"
    FakeQTimer.instances[-1].fire()  # launch
    proc = FakeQProcess.instances[-1]
    proc._state = FakeQProcess.ProcessState.Running
    proc.started.emit()
    proc._stdout_buf.extend(b"Usage: sbscooker --inputs --output-path\n")
    proc.readyReadStandardOutput.emit()
    proc.finished.emit(0, FakeQProcess.ExitStatus.NormalExit)
    job = designer_env.ctx.jobs.get(accepted["job_id"]).snapshot()
    assert job["state"] == "succeeded"
    assert "--inputs" in job["data"]["probe"]["supported_flags"]


def test_ds09_single_overall_deadline_missing_started_and_immediate_cancel(designer_env, tmp_path):
    adapter, ctx = designer_env.adapter, designer_env.ctx
    sbsar = tmp_path / "x.sbsar"
    sbsar.write_bytes(b"SBSAR-HEADER-1234567890")

    # 1) Deadline fires BEFORE `started` signal ever arrives -> single terminal fail, host stays alive!
    before_timers = len(FakeQTimer.instances)
    acc1 = adapter.op_cli_info({"input": str(sbsar), "timeout_seconds": 5})
    assert acc1["data"]["deadline_started_at_acceptance"] is True
    deadline_timer, cancel_timer, launch_timer = FakeQTimer.instances[before_timers:before_timers + 3]
    assert deadline_timer.active is True
    assert deadline_timer.interval_ms == 5000

    launch_timer.fire()  # process.start() called, but `started` signal NEVER emitted!
    proc1 = FakeQProcess.instances[-1]
    deadline_timer.fire()  # overall deadline expires!

    snap1 = ctx.jobs.get(acc1["job_id"]).snapshot()
    assert snap1["state"] == "failed"
    assert snap1["error"]["code"] == "cli_timeout"
    assert proc1.killed is True
    assert designer_env.app.host_closed is False

    # Late `finished` signal must NOT double-transition terminal state!
    proc1.finished.emit(0, FakeQProcess.ExitStatus.NormalExit)
    assert ctx.jobs.get(acc1["job_id"]).snapshot()["state"] == "failed"

    # 2) Immediate cancel before launch -> single terminal cancelled!
    acc2 = adapter.op_cli_info({"input": str(sbsar), "timeout_seconds": 30})
    cancelled = ctx.jobs.get(acc2["job_id"]).cancel()
    assert cancelled["state"] == "cancelled"
    assert FakeQProcess.instances[-1].deleted is True


# ===========================================================================
# 9. D01 & D02: Exact graph restoration & sequential ShadowGraph patch compiler
# ===========================================================================
def test_d01_exact_restore_removes_added_inputs_and_metadata_preserves_builtins(designer_env):
    adapter, graph = designer_env.adapter, designer_env.graph
    n1 = graph.newNode("sbs::compositing::uniform")
    n2 = graph.newNode("sbs::compositing::blend")
    adapter.connect(graph, n1, "out", n2, "in_a")
    graph.setOutputNode(n2, True)
    graph._meta.setPropertyValueFromId("author", FakeSDValueString("alice"))
    # Create an original preset to ensure presets survive exact restore
    p_orig = graph.newProperty("base_rough", FakeSDTypeFloat(), FakePropCat.Input)
    graph.setPropertyValue(p_orig, FakeSDValueFloat(0.3))
    preset = graph.newPreset("Default")
    preset.setUserTags("v1")
    preset.addInput("base_rough", FakeSDValueFloat(0.3))

    before = adapter.capture_graph(graph)
    old_n1_ref = adapter.ref(adapter.bind_node(n1, graph), "node")

    # Simulate partial failed mutation: added extra user input, added extra metadata, deleted author metadata, deleted node
    extra_prop = graph.newProperty("rogue_input", FakeSDTypeFloat(), FakePropCat.Input)
    graph.setPropertyValue(extra_prop, FakeSDValueFloat(0.99))
    graph._meta.setPropertyValueFromId("rogue_meta", FakeSDValueString("junk"))
    graph._meta.deleteProperty(graph._meta.getPropertyFromId("author"))
    graph.deleteNode(n1)

    verification = adapter.exact_restore_and_verify(graph, before)
    assert verification["rolled_back"] is True
    assert verification["canonical_match"] is True
    assert verification["remaining_diff"] == []
    assert verification["previous_refs_invalidated"] is True
    # Extra input & extra metadata removed; original author metadata & built-in $outputsize & preset preserved!
    assert graph.getPropertyFromId("rogue_input", FakePropCat.Input) is None
    assert graph.getPropertyFromId("$outputsize", FakePropCat.Input) is not None
    assert graph.getPropertyFromId("base_rough", FakePropCat.Input) is not None
    assert graph._meta.getPropertyFromId("rogue_meta") is None
    assert graph._meta.getPropertyValue(graph._meta.getPropertyFromId("author")).get() == "alice"
    assert graph.getPreset("Default").getUserTags() == "v1"
    # Old ref invalidated
    with pytest.raises(PreconditionError):
        adapter.resolve(old_n1_ref, "node")


def test_d01_exact_restore_reports_rolled_back_false_when_diff_remains(designer_env):
    adapter, graph = designer_env.adapter, designer_env.graph
    graph.newNode("sbs::compositing::uniform")
    before = adapter.capture_graph(graph)

    # Inject a sticky extra input that native deleteProperty silently ignores!
    extra = graph.newProperty("sticky_input", FakeSDTypeFloat(), FakePropCat.Input)
    graph.setPropertyValue(extra, FakeSDValueFloat(1.0))
    graph._fail_delete_prop_ids.add("sticky_input")

    verification = adapter.exact_restore_and_verify(graph, before)
    assert verification["rolled_back"] is False
    assert verification["canonical_match"] is False
    assert verification["remaining_diff"]


def test_d02_sequential_shadow_graph_compile_patch(designer_env):
    from designer_mcp_host.patch import compile_patch

    adapter, graph = designer_env.adapter, designer_env.graph
    a = graph.newNode("sbs::compositing::blend")
    b = graph.newNode("sbs::compositing::blend")
    adapter.connect(graph, a, "out", b, "in_a")
    g_ref = adapter.ref(graph, "graph")

    # 1) disconnect(A->B) followed by connect(B->A) MUST SUCCEED (previously failed with stale cycle!)
    res_rev = adapter.op_graph_patch_validate({
        "graph": g_ref,
        "patch": {
            "version": 1,
            "operations": [
                {"op": "disconnect", "source": a.getIdentifier(), "output": "out", "target": b.getIdentifier(), "input": "in_a"},
                {"op": "connect", "source": b.getIdentifier(), "output": "out", "target": a.getIdentifier(), "input": "in_a"},
            ],
        },
    })
    assert res_rev["valid"] is True

    # 2) input create followed by set on new input MUST SUCCEED!
    res_in = adapter.op_graph_patch_validate({
        "graph": g_ref,
        "patch": {
            "version": 1,
            "operations": [
                {"op": "input", "identifier": "rough_mul", "type": "float", "value": {"type": "float", "value": 0.5}},
                {"op": "set", "property_id": "rough_mul", "category": "Input", "value": {"type": "float", "value": 0.75}},
            ],
        },
    })
    assert res_in["valid"] is True

    # 3) Duplicate input IDs in SAME patch -> REJECTED before first mutation!
    with pytest.raises(PreconditionError) as exc_dup:
        adapter.op_graph_patch_validate({
            "graph": g_ref,
            "patch": {
                "version": 1,
                "operations": [
                    {"op": "input", "identifier": "dup_in", "type": "float"},
                    {"op": "input", "identifier": "dup_in", "type": "float"},
                ],
            },
        })
    assert exc_dup.value.code == "input_exists"

    # 4) Single-input occupancy conflict without replace=True -> REJECTED before first mutation!
    c = graph.newNode("sbs::compositing::uniform")
    with pytest.raises(PreconditionError) as exc_occ:
        adapter.op_graph_patch_validate({
            "graph": g_ref,
            "patch": {
                "version": 1,
                "operations": [
                    {"op": "connect", "source": c.getIdentifier(), "output": "out", "target": b.getIdentifier(), "input": "in_a"},
                ],
            },
        })
    assert exc_occ.value.code == "input_connected"

    # 5) Connect to deleted node -> REJECTED before first mutation!
    with pytest.raises(PreconditionError) as exc_del:
        adapter.op_graph_patch_validate({
            "graph": g_ref,
            "patch": {
                "version": 1,
                "operations": [
                    {"op": "delete", "node": c.getIdentifier()},
                    {"op": "connect", "source": c.getIdentifier(), "output": "out", "target": a.getIdentifier(), "input": "in_a"},
                ],
            },
        })
    assert exc_del.value.code == "unknown_alias"

    # 6) Connect to absent/deleted port -> REJECTED before first mutation!
    with pytest.raises(PreconditionError) as exc_port:
        adapter.op_graph_patch_validate({
            "graph": g_ref,
            "patch": {
                "version": 1,
                "operations": [
                    {"op": "connect", "source": c.getIdentifier(), "output": "nonexistent_out", "target": a.getIdentifier(), "input": "in_a"},
                ],
            },
        })
    assert exc_port.value.code == "unknown_property"

    # 7) Standalone pure compile_patch catches sequential cycle
    pure_snap = {
        "class": "SDSBSCompGraph",
        "nodes": [
            {"alias": "A", "ports": [{"id": "out", "category": "Output"}, {"id": "in", "category": "Input"}]},
            {"alias": "B", "ports": [{"id": "out", "category": "Output"}, {"id": "in", "category": "Input"}]},
        ],
        "connections": [],
        "properties": [],
        "outputs": [],
    }
    with pytest.raises(PreconditionError) as exc_cyc:
        compile_patch(pure_snap, [
            {"op": "connect", "source": "A", "output": "out", "target": "B", "input": "in"},
            {"op": "connect", "source": "B", "output": "out", "target": "A", "input": "in"},
        ])
    assert exc_cyc.value.code == "compositing_cycle"


# ===========================================================================
# 10. D03: Baker plan isolated staged copy & write-set completeness
# ===========================================================================
def test_d03_baker_plan_resolution_isolated_copy_and_negative_cases(designer_env, tmp_path):
    adapter = designer_env.adapter
    out_dir = tmp_path / "bake_out"
    out_dir.mkdir()
    mesh_file = tmp_path / "mesh.obj"
    mesh_file.write_text("v 0 0 0\n", encoding="utf-8")

    # 1) Relative inputs preserved & caller's original plan JSON NEVER modified
    plan_data = {
        "Common": {
            "output_format": "png",
            "output_name": "{scenename}_{bakername}",
            "output_size": [64, 64],
            "uv_tiles": [[0, 0]],
        },
        "CommonProjection": {"high_scene_paths": ["mesh.obj"], "cage_scene_path": ""},
        "bakers": [
            {"baker": "Position.Rasterised", "identifier": "Pos", "parameters": {"is_selected": True, "output_name": "Value from Common/output_name", "output_format": "Value from Common/output_format"}},
            {"baker": "AmbientOcclusion.Raytraced", "identifier": "AO", "parameters": {"is_selected": True, "output_name": "Value from Common/output_name", "output_format": "Value from Common/output_format"}},
        ],
        "low_scene_path": "mesh.obj",
        "output_path": str(out_dir),
        "settingsInfo": {"version": 2},
    }
    plan_file = tmp_path / "plan.json"
    plan_bytes = json.dumps(plan_data, indent=2).encode("utf-8")
    plan_file.write_bytes(plan_bytes)
    orig_sha = hashlib.sha256(plan_bytes).hexdigest()

    # Negative case: plan declares Pos + AO, caller only lists Pos -> REJECTED with 0 destination changes!
    with pytest.raises(PreconditionError) as exc_mm:
        adapter.op_cli_baker_run({
            "input": str(plan_file),
            "expected_outputs": [str(out_dir / "mesh_Pos.png")],
        })
    assert exc_mm.value.code == "baker_expected_outputs_mismatch"
    assert list(out_dir.iterdir()) == []
    assert hashlib.sha256(plan_file.read_bytes()).hexdigest() == orig_sha

    # Matching expected_outputs -> queues isolated staged copy with absolutized relative mesh path!
    acc = adapter.op_cli_baker_run({
        "input": str(plan_file),
        "expected_outputs": [str(out_dir / "mesh_Pos.png"), str(out_dir / "mesh_AO.png")],
    })
    assert acc["status"] == "accepted"
    argv = acc["data"]["argv"]
    executed_plan_path = Path(argv[argv.index("--json") + 1])
    assert executed_plan_path != plan_file
    executed_plan = json.loads(executed_plan_path.read_text(encoding="utf-8"))
    assert Path(executed_plan["low_scene_path"]).resolve() == mesh_file.resolve()
    assert Path(executed_plan["CommonProjection"]["high_scene_paths"][0]).resolve() == mesh_file.resolve()
    assert Path(executed_plan["output_path"]).resolve() != out_dir.resolve()
    # Original plan untouched!
    assert hashlib.sha256(plan_file.read_bytes()).hexdigest() == orig_sha
    # Cancel job so next test isn't busy
    designer_env.ctx.jobs.get(acc["job_id"]).cancel()

    # Negative case: Duplicate filename collision across two bakers
    dup_plan = copy.deepcopy(plan_data)
    dup_plan["Common"]["output_name"] = "same_name"
    dup_file = tmp_path / "dup.json"
    dup_file.write_text(json.dumps(dup_plan), encoding="utf-8")
    with pytest.raises(PreconditionError) as exc_dup:
        resolve_designer_baker_plan(dup_file)
    assert exc_dup.value.code == "baker_output_collision"

    # Negative case: Multi-tile without {udim} placeholder -> unresolved_baker_write_set
    mt_plan = copy.deepcopy(plan_data)
    mt_plan["Common"]["uv_tiles"] = [[0, 0], [1, 0]]
    mt_file = tmp_path / "mt_bad.json"
    mt_file.write_text(json.dumps(mt_plan), encoding="utf-8")
    with pytest.raises(PreconditionError) as exc_mt:
        resolve_designer_baker_plan(mt_file)
    assert exc_mt.value.code == "unresolved_baker_write_set"

    # Positive case: Multi-tile WITH explicit {udim} expands deterministically to 1001 & 1002
    mt_plan["Common"]["output_name"] = "{scenename}_{bakername}_{udim}"
    mt_good = tmp_path / "mt_good.json"
    mt_good.write_text(json.dumps(mt_plan), encoding="utf-8")
    resolved_mt = resolve_designer_baker_plan(mt_good)
    rels = [o["relative_path"] for o in resolved_mt["expected_outputs"]]
    assert rels == ["mesh_Pos_1001.png", "mesh_Pos_1002.png", "mesh_AO_1001.png", "mesh_AO_1002.png"]

    # Negative case: Unsupported schema version -> unresolved_baker_write_set
    bad_schema = tmp_path / "bad_schema.json"
    bad_schema.write_text('{"settingsInfo": {"version": 99}, "Common": {}, "CommonProjection": {}, "bakers": [{}]}', encoding="utf-8")
    with pytest.raises(PreconditionError) as exc_us:
        resolve_designer_baker_plan(bad_schema)
    assert exc_us.value.code == "unresolved_baker_write_set"


import copy


# ===========================================================================
# 11. D04 & D05: Per-entry/per-output render options, header/depth & SBSAR check
# ===========================================================================
def test_d04_sbsrender_per_entry_and_per_output_argv_and_flag_check(tmp_path):
    sbsar = tmp_path / "mat.sbsar"
    sbsar.write_bytes(b"SBSAR")
    tex = write_png(tmp_path / "input_albedo.png")
    out_dir = tmp_path / "stage"
    out_dir.mkdir()

    supported = {
        "--set-entry-colorspace",
        "--set-output-bit-depth",
        "--set-output-colorspace",
        "--set-output-format",
    }
    argv = build_designer_render_argv(
        "sbsrender.exe",
        input_sbsar=str(sbsar),
        output_path=str(out_dir),
        graph="pkg:///mat",
        outputs=["basecolor", "height", "roughness"],
        textures={"input_tex": str(tex)},
        set_entry_colorspaces={"input_tex": "sRGB"},
        set_output_bit_depths={"height": "16", "basecolor": "8"},
        set_output_colorspaces={"basecolor": "sRGB", "roughness": "Linear"},
        set_output_formats={"height": "png", "basecolor": "png"},
        supported_flags=supported,
    )
    assert "--set-entry-colorspace" in argv and "input_tex@sRGB" in argv
    assert "--set-output-bit-depth" in argv and "height@16" in argv
    assert "--set-output-colorspace" in argv and "roughness@Linear" in argv
    assert "--set-output-format" in argv and "height@png" in argv

    # Unsupported flag rejected when probed capabilities omit it
    with pytest.raises(PreconditionError) as exc_flag:
        build_designer_render_argv(
            "sbsrender.exe",
            input_sbsar=str(sbsar),
            output_path=str(out_dir),
            set_output_bit_depths={"height": "16"},
            supported_flags=set(),
        )
    assert exc_flag.value.code == "sat_flag_unsupported"


def test_d05_cross_graph_collision_depth_downgrade_noop_and_sbsar_inventory(designer_env, tmp_path):
    adapter, pkg, g1 = designer_env.adapter, designer_env.pkg, designer_env.graph
    g2 = FakeSDCompGraph(pkg, "second_graph")
    pkg._resources.append(g2)
    n1 = g1.newNode("sbs::compositing::output")
    n2 = g2.newNode("sbs::compositing::output")

    g1_ref = adapter.ref(g1, "graph")
    g2_ref = adapter.ref(g2, "graph")
    n1_ref = adapter.ref(adapter.bind_node(n1, g1), "node")
    n2_ref = adapter.ref(adapter.bind_node(n2, g2), "node")

    # 1) Cross-graph same-filename collision rejected BEFORE compute!
    same_path = tmp_path / "basecolor.png"
    with pytest.raises(PreconditionError) as exc_col:
        adapter.export_specs(g1, {
            "graph": g1_ref,
            "outputs": [
                {"graph": g1_ref, "node": n1_ref, "output": "out", "path": str(same_path)},
                {"graph": g2_ref, "node": n2_ref, "output": "out", "path": str(same_path)},
            ],
        })
    assert exc_col.value.code == "duplicate_output_path"

    # 2) Compute buffer RGBA16 vs encoder writing 8-bit PNG -> caught when 16-bit expected!
    tex_downgraded = FakeSDTexture(width=4, height=4, pixel_format=FakePixelFormat.RGBA16, bit_depth_written=8)
    with pytest.raises(HostError) as exc_bd:
        adapter.save_texture(tex_downgraded, str(tmp_path / "height16.png"), expected_bit_depth=16)
    assert exc_bd.value.code == "texture_verification_failed"
    assert any(m["reason"] == "bit_depth_mismatch" for m in exc_bd.value.data["spec_mismatches"])

    # True 16-bit PNG passes and separates compute_buffer_format vs file_bit_depth
    tex_16 = FakeSDTexture(width=4, height=4, pixel_format=FakePixelFormat.RGBA16, bit_depth_written=16)
    res_16 = adapter.save_texture(tex_16, str(tmp_path / "ok16.png"), expected_bit_depth=16)
    assert res_16["compute_buffer_format"] == "RGBA16"
    assert res_16["file_bit_depth"] == 16
    assert res_16["stage"] == "verified"

    # 3) Silent native no-op leaving existing nonempty file unchanged -> caught!
    existing = write_png(tmp_path / "noop.png", 4, 4)
    tex_noop = FakeSDTexture(save_hook=lambda p, c: None)  # does nothing!
    with pytest.raises(HostError) as exc_noop:
        adapter.save_texture(tex_noop, str(existing))
    assert exc_noop.value.code == "texture_save_noop"

    # 4) SBSAR archive content verification (never True from size alone!)
    source_graphs = [{"url": "pkg:///mat", "exposed": True, "outputs": [{"identifier": "basecolor"}, {"identifier": "roughness"}]}]
    assert adapter.verify_sbsar_archive(source_graphs, None)["archive_content_verified"] is False
    # Incomplete inventory refused
    inc_inv = {"inventory_complete": False, "graphs": []}
    assert adapter.verify_sbsar_archive(source_graphs, inc_inv)["state"] == "inventory_incomplete_refused"
    # Missing output detected
    partial_inv = parse_archive_inventory("GRAPH-URL pkg:///mat\nOUTPUT basecolor baseColor\n")
    v_partial = adapter.verify_sbsar_archive(source_graphs, partial_inv)
    assert v_partial["archive_content_verified"] is False
    assert v_partial["missing_outputs"] == [{"graph": "pkg:///mat", "output": "roughness"}]
    # Complete matching inventory with usage -> verified!
    full_inv = parse_archive_inventory("GRAPH-URL pkg:///mat\nOUTPUT basecolor baseColor\nOUTPUT roughness roughness\n")
    v_full = adapter.verify_sbsar_archive(source_graphs, full_inv)
    assert v_full["archive_content_verified"] is True
    assert v_full["material_usage_verified"] is True


# ===========================================================================
# 12. D06: PreviewReceipt separating live_graph vs exported_material
# ===========================================================================
def test_d06_preview_receipt_catches_graph_a_vs_b_and_exported_mismatches(designer_env, tmp_path):
    from designer_mcp_host.viewer import build_preview_receipt

    cap_png = write_png(tmp_path / "cap.png", 16, 16)
    exp_png = write_png(tmp_path / "exported_basecolor.png", 16, 16)
    exp_sha = hashlib.sha256(exp_png.read_bytes()).hexdigest()

    # 1) Negative case: Viewer shows Graph A while Graph B is saved!
    rec_ab = build_preview_receipt(
        preview_source="live_graph",
        target_graph={"root_graph": "pkg:///GraphB"},
        target_graph_url="pkg:///GraphB",
        observed_viewer_graph_url="pkg:///GraphA",
        captured={"path": str(cap_png), "width": 16, "height": 16},
    )
    assert rec_ab.appearance_state == "preview_source_mismatch"
    assert rec_ab.screenshot_integrity_verified is True
    assert any("viewer_displays_different_graph" in r for r in rec_ab.appearance_reasons)
    assert rec_ab.exported_material_verified is False

    # 2) live_graph with unobservable viewer material binding -> not_evaluated (never promoted!)
    rec_unobs = build_preview_receipt(
        preview_source="live_graph",
        target_graph_url="pkg:///GraphB",
        observed_viewer_graph_url="pkg:///GraphB",
        viewer_binding={"binding_observable": False},
        captured={"path": str(cap_png), "width": 16, "height": 16},
    )
    assert rec_unobs.appearance_state == "not_evaluated"
    assert rec_unobs.exported_material_verified is False

    # 3) exported_material where file was replaced on disk after export -> preview_source_mismatch!
    receipt_info = {
        "path": str(exp_png),
        "digest": exp_sha,
        "channel_mapping": {"baseColor": "RGB"},
        "normal_convention": "DirectX",
        "color_interpretation": "sRGB",
    }
    write_png(exp_png, 32, 32)  # file replaced after export!
    rec_replaced = build_preview_receipt(
        preview_source="exported_material",
        target_graph_url="pkg:///GraphB",
        export_receipt=receipt_info,
        viewer_binding={
            "binding_observable": True,
            "binding_verified": True,
            "bound_resource_digest": exp_sha,
            "channel_mapping": {"baseColor": "RGB"},
            "normal_convention": "DirectX",
            "color_interpretation": "sRGB",
        },
        captured={"path": str(cap_png), "width": 16, "height": 16},
    )
    assert rec_replaced.appearance_state == "preview_source_mismatch"
    assert any("exported_file_replaced_after_export" in r for r in rec_replaced.appearance_reasons)

    # 4) exported_material with matching on-disk file, binding digest, mapping & conventions -> evaluated!
    new_sha = hashlib.sha256(exp_png.read_bytes()).hexdigest()
    receipt_info["digest"] = new_sha
    rec_ok = build_preview_receipt(
        preview_source="exported_material",
        target_graph_url="pkg:///GraphB",
        export_receipt=receipt_info,
        viewer_binding={
            "binding_observable": True,
            "binding_verified": True,
            "bound_resource_digest": new_sha,
            "channel_mapping": {"baseColor": "RGB"},
            "normal_convention": "DirectX",
            "color_interpretation": "sRGB",
        },
        captured={"path": str(cap_png), "width": 16, "height": 16},
    )
    assert rec_ok.appearance_state == "evaluated"
    assert rec_ok.exported_material_verified is True


# ===========================================================================
# 13. D07: Event-invalidated selective fingerprint cache & fallback
# ===========================================================================
def test_d07_selective_fingerprint_caching_premutation_recheck_and_fallback(designer_env):
    adapter, pkg = designer_env.adapter, designer_env.pkg
    # Add 10 graphs to package
    graphs = [designer_env.graph]
    for i in range(9):
        g = FakeSDCompGraph(pkg, f"sub_graph_{i}")
        g.newNode("sbs::compositing::uniform")
        pkg._resources.append(g)
        graphs.append(g)

    # Cold read captures all 10 graphs once
    adapter.begin_request("r1", "designer_packages")
    fp1 = adapter.fingerprint()
    adapter.end_request()
    assert adapter._fp_stats["sdk_graph_captures"] == 10

    # Second read request hits cache for ALL 10 graphs (0 new SDK graph captures!)
    adapter.begin_request("r2", "designer_packages")
    fp2 = adapter.fingerprint()
    adapter.end_request()
    assert adapter._fp_stats["sdk_graph_captures"] == 10
    assert adapter._fp_stats["cache_hits"] == 10
    assert fp1 == fp2

    # Selective invalidation of 1 graph re-captures ONLY that 1 graph!
    adapter.invalidate_fingerprint(graph=graphs[3])
    adapter.begin_request("r3", "designer_packages")
    adapter.fingerprint()
    adapter.end_request()
    assert adapter._fp_stats["sdk_graph_captures"] == 11

    # Un-evented manual UI edit (node added directly to graph) detected immediately!
    graphs[5].newNode("sbs::compositing::blend")
    adapter.begin_request("r4", "designer_packages")
    fp4 = adapter.fingerprint()
    adapter.end_request()
    assert adapter._fp_stats["sdk_graph_captures"] == 12
    assert fp4 != fp2

    # Mandatory pre-mutation revision recheck forces full scan before mutating op!
    prev_full = adapter._fp_stats["full_scans"]
    adapter.begin_request("m1", "designer_node_create")
    adapter.fingerprint()
    adapter.end_request()
    assert adapter._fp_stats["full_scans"] == prev_full + 1
    assert adapter._fp_stats["sdk_graph_captures"] == 22

    # Fallback when invalidation events are absent (_fp_events_trusted=False)
    adapter._fp_events_trusted = False
    prev_full2 = adapter._fp_stats["full_scans"]
    adapter.begin_request("r5", "designer_packages")
    adapter.fingerprint()
    adapter.end_request()
    assert adapter._fp_stats["full_scans"] == prev_full2 + 1
    assert adapter._fp_stats["sdk_graph_captures"] == 32


# ===========================================================================
# 14. D08: Standalone Qt-free SAT runner (`designer_mcp/sat_runner.py`)
# ===========================================================================
def test_d08_sat_runner_is_qt_free_and_executes_real_subprocesses(tmp_path):
    # Verify importing designer_mcp.sat_runner in a clean subprocess imports neither PySide6 nor sd!
    import subprocess as sp
    probe = sp.run(
        [
            sys.executable,
            "-c",
            "import sys, designer_mcp.sat_runner as sr; "
            "assert 'PySide6' not in sys.modules and 'sd' not in sys.modules; "
            "print(','.join(sr.__all__))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "run_render" in probe.stdout and "run_cook" in probe.stdout and "run_baker" in probe.stdout and "run_info" in probe.stdout

    from designer_mcp import sat_runner

    # Helper creating a fake SAT wrapper batch/python script executable via sys.executable + wrapper
    fake_bin_dir = tmp_path / "fake_sat"
    fake_bin_dir.mkdir()

    # 1) Test build_sat_command parity (D04 per-output flags)
    sbsar = tmp_path / "mat.sbsar"
    sbsar.write_bytes(b"SBSAR-FAKE-ARCHIVE-1234567890")
    out_dir = tmp_path / "render_out"
    out_dir.mkdir()
    cmd = sat_runner.build_sat_command(
        "render",
        {
            "executable": str(sys.executable),
            "input": str(sbsar),
            "output_path": str(out_dir),
            "graph": "pkg:///mat",
            "outputs": ["Color", "Height"],
            "output_name": "{outputNodeName}",
            "set_output_bit_depths": {"Height": "16"},
            "set_output_colorspaces": {"Color": "sRGB"},
        },
        capabilities={"supported_flags": ["--set-output-bit-depth", "--set-output-colorspace"]},
    )
    assert "--set-output-bit-depth" in cmd.argv and "Height@16" in cmd.argv
    assert "--set-output-colorspace" in cmd.argv and "Color@sRGB" in cmd.argv

    # 2) End-to-end run_render via a real .cmd shim invoking Python (creates expected PNGs in stage -> atomic publish!)
    render_py = fake_bin_dir / "fake_render.py"
    render_py.write_text(
        "import sys, struct, zlib\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out_dir = Path(args[args.index('--output-path') + 1])\n"
        "def png(bd):\n"
        "    def ck(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t+d)&0xffffffff)\n"
        "    ihdr = struct.pack('>IIBBBBB', 4, 4, bd, 2, 0, 0, 0)\n"
        "    row = b'\\x00' + (b'\\x7f' * (4 * 3 * (1 if bd == 8 else 2)))\n"
        "    return b'\\x89PNG\\r\\n\\x1a\\n' + ck(b'IHDR', ihdr) + ck(b'IDAT', zlib.compress(row * 4)) + ck(b'IEND', b'')\n"
        "(out_dir / 'Color.png').write_bytes(png(8))\n"
        "if '--miss-height' not in args:\n"
        "    (out_dir / 'Height.png').write_bytes(png(16))\n",
        encoding="utf-8",
    )
    render_cmd = fake_bin_dir / "fake_sbsrender.cmd"
    render_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{render_py}" %*\r\n', encoding="utf-8")

    receipt = sat_runner.run_render(
        input_sbsar=sbsar,
        output_dir=out_dir,
        outputs=["Color", "Height"],
        graph="pkg:///mat",
        output_name="{outputNodeName}",
        set_output_bit_depths={"Height": "16"},
        executable=str(render_cmd),
        capabilities={"supported_flags": ["--set-output-bit-depth"]},
    )
    assert receipt.status == "succeeded"
    assert (out_dir / "Color.png").is_file() and (out_dir / "Height.png").is_file()
    assert receipt.comparison["matched"] is True
    assert receipt.publish_receipt["status"] == "published"

    # 3) End-to-end run_info (>1 MiB lossless inventory without truncation!)
    info_py = fake_bin_dir / "fake_info.py"
    info_py.write_text(
        "import sys\n"
        "sys.stdout.write('GRAPH-URL pkg:///FirstGraph\\nOUTPUT basecolor baseColor\\n')\n"
        "sys.stdout.write(' ' * (1100 * 1024) + '\\n')\n"
        "sys.stdout.write('GRAPH-URL pkg:///LastGraph\\nOUTPUT roughness roughness\\n')\n",
        encoding="utf-8",
    )
    info_cmd = fake_bin_dir / "fake_info.cmd"
    info_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{info_py}" %*\r\n', encoding="utf-8")
    info_res = sat_runner.run_info(input_path=sbsar, executable=str(info_cmd))
    assert info_res["status"] == "succeeded"
    assert info_res["archive_inventory"]["inventory_complete"] is True
    assert [g["url"] for g in info_res["archive_inventory"]["graphs"]] == ["pkg:///FirstGraph", "pkg:///LastGraph"]

    # 4) End-to-end run_baker with isolated plan copy (caller plan never mutated)
    bake_out = tmp_path / "sat_bake_out"
    bake_out.mkdir()
    mesh = tmp_path / "plane.obj"
    mesh.write_text("v 0 0 0\n", encoding="utf-8")
    plan_file = tmp_path / "sat_plan.json"
    plan_obj = {
        "Common": {"output_format": "png", "output_name": "baked_pos", "uv_tiles": [[0, 0]]},
        "CommonProjection": {"high_scene_paths": []},
        "bakers": [{"baker": "Position.Rasterised", "identifier": "Pos", "parameters": {"is_selected": True, "output_name": "Value from Common/output_name", "output_format": "Value from Common/output_format"}}],
        "low_scene_path": "plane.obj",
        "output_path": str(bake_out),
        "settingsInfo": {"version": 2},
    }
    plan_file.write_text(json.dumps(plan_obj, indent=2), encoding="utf-8")
    plan_sha_before = hashlib.sha256(plan_file.read_bytes()).hexdigest()

    baker_py = fake_bin_dir / "fake_baker.py"
    baker_py.write_text(
        "import json, sys, struct, zlib\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "p = json.loads(Path(args[args.index('--json') + 1]).read_text(encoding='utf-8'))\n"
        "out_dir = Path(p['output_path'])\n"
        "def ck(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t+d)&0xffffffff)\n"
        "ihdr = struct.pack('>IIBBBBB', 4, 4, 8, 2, 0, 0, 0)\n"
        "row = b'\\x00' + (b'\\x7f' * 12)\n"
        "png = b'\\x89PNG\\r\\n\\x1a\\n' + ck(b'IHDR', ihdr) + ck(b'IDAT', zlib.compress(row * 4)) + ck(b'IEND', b'')\n"
        "(out_dir / 'baked_pos.png').write_bytes(png)\n",
        encoding="utf-8",
    )
    baker_cmd = fake_bin_dir / "fake_baker.cmd"
    baker_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{baker_py}" %*\r\n', encoding="utf-8")

    baker_rcpt = sat_runner.run_baker(
        plan_path=plan_file,
        expected_outputs=[str(bake_out / "baked_pos.png")],
        executable=str(baker_cmd),
    )
    assert baker_rcpt.status == "succeeded"
    assert (bake_out / "baked_pos.png").is_file()
    assert hashlib.sha256(plan_file.read_bytes()).hexdigest() == plan_sha_before

    # Cancellation kills ONLY the child process cleanly
    cancel_ev = threading.Event()
    sleep_cmd = SatCommand(kind="info", executable=sys.executable, argv=[sys.executable, "-c", "import time; time.sleep(30)"])
    threading.Timer(0.15, cancel_ev.set).start()
    cancel_rcpt = sat_runner.run_sat(sleep_cmd, cancellation=cancel_ev, deadline_seconds=10.0)
    assert cancel_rcpt.status == "cancelled"
    assert cancel_rcpt.duration_seconds < 5.0

    # 6) run_cook end-to-end + run_render missing-output rejection leaves destination untouched
    cook_py = fake_bin_dir / "fake_cook.py"
    cook_py.write_text(
        "import sys\nfrom pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out_dir = Path(args[args.index('--output-path') + 1])\n"
        "name = args[args.index('--output-name') + 1]\n"
        "(out_dir / (name + '.sbsar')).write_bytes(b'SBSAR-COOKED-ARCHIVE-1234567890')\n",
        encoding="utf-8",
    )
    cook_cmd = fake_bin_dir / "fake_cook.cmd"
    cook_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{cook_py}" %*\r\n', encoding="utf-8")
    in_sbs = tmp_path / "src.sbs"
    in_sbs.write_text('<?xml version="1.0"?><package/>', encoding="utf-8")
    out_sbsar = tmp_path / "cooked.sbsar"
    cook_rcpt = sat_runner.run_cook(input_sbs=in_sbs, output_sbsar=out_sbsar, executable=str(cook_cmd))
    assert cook_rcpt.status == "succeeded"
    assert out_sbsar.is_file()

    # Missing output in run_render fails and leaves destination untouched
    miss_dir = tmp_path / "miss_out"
    miss_dir.mkdir()
    miss_py = fake_bin_dir / "fake_miss.py"
    miss_py.write_text(
        "import sys, struct, zlib\nfrom pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out_dir = Path(args[args.index('--output-path') + 1])\n"
        "def ck(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t+d)&0xffffffff)\n"
        "ihdr = struct.pack('>IIBBBBB', 4, 4, 8, 2, 0, 0, 0)\n"
        "row = b'\\x00' + (b'\\x7f' * 12)\n"
        "(out_dir / 'Color.png').write_bytes(b'\\x89PNG\\r\\n\\x1a\\n' + ck(b'IHDR', ihdr) + ck(b'IDAT', zlib.compress(row * 4)) + ck(b'IEND', b''))\n",
        encoding="utf-8",
    )
    miss_cmd = fake_bin_dir / "fake_miss.cmd"
    miss_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{miss_py}" %*\r\n', encoding="utf-8")
    miss_rcpt = sat_runner.run_render(
        input_sbsar=sbsar,
        output_dir=miss_dir,
        outputs=["Color", "Height"],
        graph="pkg:///mat",
        output_name="{outputNodeName}",
        executable=str(miss_cmd),
    )
    assert miss_rcpt.status == "failed"
    assert miss_rcpt.error["code"] == "sat_output_mismatch"
    assert not (miss_dir / "Color.png").exists()


def test_d03_real_sample_position_bake_plan(tmp_path):
    """Verify resolve_designer_baker_plan handles the real shipped Designer 16.x v2 sample plan."""
    sample = Path(__file__).resolve().parent.parent / "samples" / "designer-position-bake-plan.json"
    if not sample.is_file():
        pytest.skip("Sample plan not present")
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()
    orig_bytes = sample.read_bytes()
    resolved = resolve_designer_baker_plan(sample, stage_dir=stage_dir)
    assert resolved["schema_kind"] == "designer_v2"
    assert [o["relative_path"] for o in resolved["expected_outputs"]] == ["designer-position-plan.png"]
    assert Path(resolved["rewritten_plan"]["output_path"]).resolve() == stage_dir.resolve()
    assert sample.read_bytes() == orig_bytes


def test_d01_d02_patch_apply_and_graph_replace_failure_exact_rollback(designer_env):
    adapter, graph = designer_env.adapter, designer_env.graph
    n1 = graph.newNode("sbs::compositing::uniform")
    n2 = graph.newNode("sbs::compositing::blend")
    adapter.connect(graph, n1, "out", n2, "in_a")
    g_ref = adapter.ref(graph, "graph")

    # Destructive patch: creates new input, deletes n1, then fails on deferred dynamic property set on newly created node!
    res = adapter.op_graph_patch_apply({
        "graph": g_ref,
        "patch": {
            "version": 1,
            "operations": [
                {"op": "input", "identifier": "temp_user_in", "type": "float", "value": {"type": "float", "value": 0.5}},
                {"op": "create", "alias": "new_n", "definition_id": "sbs::compositing::uniform"},
                {"op": "delete", "node": n1.getIdentifier()},
                {"op": "set", "node": "new_n", "property_id": "missing_dynamic_prop", "category": "Input", "value": {"type": "float", "value": 1.0}},
            ],
        },
    })
    assert res["status"] == "partial_failure"
    assert res["recovery"]["rolled_back"] is True
    assert res["recovery"]["canonical_match"] is True
    # Newly created user input MUST be gone, built-in $outputsize MUST remain, 2 nodes restored!
    assert graph.getPropertyFromId("temp_user_in", FakePropCat.Input) is None
    assert graph.getPropertyFromId("$outputsize", FakePropCat.Input) is not None
    assert len(graph.getNodes()) == 2

