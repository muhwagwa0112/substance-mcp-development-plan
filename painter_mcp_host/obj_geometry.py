"""Bounded, filesystem-free OBJ geometry for UV lookup and ray occlusion.

Only polygon geometry is consumed; object/group/smoothing/library metadata is
ignored. Normals are computed from winding, although ``vn`` records and indices
are validated. Missing UVs never remove geometry. Bounds cover face vertices.

Parsing permits at most 16,777,216 characters, 500,000 lines, 200,000 records
of each attribute kind, 200,000 faces/triangles, and 256 corners per face.
Polygon validation has an additional budget of 2,000,000 nonadjacent edge pairs.
All errors are ValueError; there is no native Painter or filesystem dependency.
"""

from dataclasses import dataclass
from io import StringIO
import math
import re
import time
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple


Vec2 = Tuple[float, float]
Vec3 = Tuple[float, float, float]

_MAX_TEXT_CHARACTERS = 16_777_216
_MAX_LINES = 500_000
_MAX_LINE_CHARACTERS = 65_536
_MAX_ATTRIBUTES = 200_000
_MAX_FACES = 200_000
_MAX_TRIANGLES = 200_000
_MAX_FACE_CORNERS = 256
_MAX_POLYGON_EDGE_PAIRS = 2_000_000
_GEOMETRY_EPSILON = 1e-12
_PLANAR_EPSILON = 1e-8
_UV_EPSILON = 1e-8
_RAY_EPSILON = 1e-8
_NUMBER_TOKEN = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")

__all__ = [
    "Triangle", "Mesh", "MeshGeometryIndex",
    "parse_obj", "geometry_at_uv", "geometry_at_position", "ray_hits",
]


@dataclass(frozen=True)
class Triangle:
    vertices: Tuple[Vec3, Vec3, Vec3]
    texcoords: Optional[Tuple[Vec2, Vec2, Vec2]]
    material: str
    face_index: int
    triangle_index: int


@dataclass(frozen=True)
class Mesh:
    triangles: Tuple[Triangle, ...]
    bounds: Tuple[Vec3, Vec3]

    @property
    def bounds_min(self) -> Vec3:
        return self.bounds[0]

    @property
    def bounds_max(self) -> Vec3:
        return self.bounds[1]


def _number(value, label: str) -> float:
    if isinstance(value, str) and _NUMBER_TOKEN.fullmatch(value) is None:
        raise ValueError(label + " must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(label + " must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(label + " must be a finite number")
    return result


def _vector(value, size: int, label: str) -> tuple:
    if isinstance(value, (str, bytes)):
        raise ValueError(label + " must contain " + str(size) + " numbers")
    try:
        components = tuple(value)
    except TypeError as exc:
        raise ValueError(label + " must contain " + str(size) + " numbers") from exc
    if len(components) != size:
        raise ValueError(label + " must contain " + str(size) + " numbers")
    return tuple(_number(component, label) for component in components)


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _scaled_edges(vertices) -> tuple:
    edge1 = _sub(vertices[1], vertices[0])
    edge2 = _sub(vertices[2], vertices[0])
    if not all(math.isfinite(value) for value in edge1 + edge2):
        raise ValueError("Geometry extent exceeds the supported numeric range")
    scale = max(abs(value) for value in edge1 + edge2)
    if scale == 0.0:
        raise ValueError("Degenerate triangle: coincident vertices")
    return (tuple(value / scale for value in edge1),
            tuple(value / scale for value in edge2), scale)


def _normal(vertices) -> Vec3:
    edge1, edge2, _ = _scaled_edges(vertices)
    normal = _cross(edge1, edge2)
    length = math.sqrt(_dot(normal, normal))
    if length <= _GEOMETRY_EPSILON:
        raise ValueError("Degenerate triangle: zero or numerically singular area")
    return tuple(value / length for value in normal)


def _orient(a: Vec2, b: Vec2, c: Vec2) -> float:
    return ((b[0] - a[0]) * (c[1] - a[1])
            - (b[1] - a[1]) * (c[0] - a[0]))


def _on_segment(a: Vec2, b: Vec2, p: Vec2) -> bool:
    return (min(a[0], b[0]) - _GEOMETRY_EPSILON <= p[0]
            <= max(a[0], b[0]) + _GEOMETRY_EPSILON
            and min(a[1], b[1]) - _GEOMETRY_EPSILON <= p[1]
            <= max(a[1], b[1]) + _GEOMETRY_EPSILON)


def _segments_intersect(a: Vec2, b: Vec2, c: Vec2, d: Vec2) -> bool:
    ab_c, ab_d = _orient(a, b, c), _orient(a, b, d)
    cd_a, cd_b = _orient(c, d, a), _orient(c, d, b)
    eps = _GEOMETRY_EPSILON
    if (((ab_c > eps and ab_d < -eps) or (ab_c < -eps and ab_d > eps))
            and ((cd_a > eps and cd_b < -eps) or (cd_a < -eps and cd_b > eps))):
        return True
    return ((abs(ab_c) <= eps and _on_segment(a, b, c))
            or (abs(ab_d) <= eps and _on_segment(a, b, d))
            or (abs(cd_a) <= eps and _on_segment(c, d, a))
            or (abs(cd_b) <= eps and _on_segment(c, d, b)))


def _validate_polygon(vertices) -> None:
    # The first fan triangle must itself be nondegenerate.
    normal = _normal(vertices[:3])
    if len(vertices) == 3:
        return
    offsets = [_sub(vertex, vertices[0]) for vertex in vertices]
    if not all(math.isfinite(value) for offset in offsets for value in offset):
        raise ValueError("Geometry extent exceeds the supported numeric range")
    scale = max(abs(value) for offset in offsets for value in offset)
    points3 = [tuple(value / scale for value in offset) for offset in offsets]
    if any(abs(_dot(point, normal)) > _PLANAR_EPSILON for point in points3):
        raise ValueError("Nonplanar polygon cannot be fan triangulated")

    # Drop the normal's dominant axis for a stable planar projection.
    dropped = max(range(3), key=lambda axis: abs(normal[axis]))
    axes = [axis for axis in range(3) if axis != dropped]
    points = [(point[axes[0]], point[axes[1]]) for point in points3]
    first_turn = _orient(points[0], points[1], points[2])
    if abs(first_turn) <= _GEOMETRY_EPSILON:
        raise ValueError("Degenerate polygon fan triangle")
    winding = 1.0 if first_turn > 0.0 else -1.0
    count = len(points)
    for index, point in enumerate(points):
        previous, following = points[index - 1], points[(index + 1) % count]
        edge = (following[0] - point[0], following[1] - point[1])
        if max(abs(edge[0]), abs(edge[1])) <= _GEOMETRY_EPSILON:
            raise ValueError("Degenerate polygon: repeated adjacent vertices")
        turn = _orient(previous, point, following)
        if turn * winding < -_GEOMETRY_EPSILON:
            raise ValueError("Concave polygon cannot be fan triangulated")
        if abs(turn) <= _GEOMETRY_EPSILON:
            incoming = (point[0] - previous[0], point[1] - previous[1])
            if incoming[0] * edge[0] + incoming[1] * edge[1] < 0.0:
                raise ValueError("Degenerate polygon: overlapping adjacent edges")

    # Checking turns alone would incorrectly accept self-intersecting stars.
    for first in range(count):
        for second in range(first + 1, count):
            if second == first + 1 or (first == 0 and second == count - 1):
                continue
            if _segments_intersect(points[first], points[(first + 1) % count],
                                   points[second], points[(second + 1) % count]):
                raise ValueError("Self-intersecting polygon cannot be fan triangulated")


def _index(token: str, count: int, kind: str) -> int:
    digits = token[1:] if token.startswith(("+", "-")) else token
    if not digits or not digits.isascii() or not digits.isdigit():
        raise ValueError("Malformed " + kind + " index: " + repr(token))
    # Bound integer conversion without rejecting harmless leading zeros.
    significant = digits.lstrip("0")
    if len(significant) > 6:
        raise ValueError(kind + " index is out of bounds")
    value = int(significant or "0") * (-1 if token.startswith("-") else 1)
    if value == 0:
        raise ValueError(kind + " index cannot be zero")
    resolved = value - 1 if value > 0 else count + value
    if not 0 <= resolved < count:
        raise ValueError(kind + " index is out of bounds: " + token)
    return resolved


def _corner(token: str, vertex_count: int, uv_count: int, normal_count: int) -> tuple:
    parts = token.split("/")
    if (len(parts) > 3 or not parts[0]
            or (len(parts) == 2 and not parts[1])
            or (len(parts) == 3 and not parts[2])):
        raise ValueError("Malformed face corner: " + repr(token))
    vertex = _index(parts[0], vertex_count, "vertex")
    uv = _index(parts[1], uv_count, "texture") if len(parts) > 1 and parts[1] else None
    if len(parts) == 3:
        _index(parts[2], normal_count, "normal")
    return vertex, uv


def parse_obj(text: str) -> Mesh:
    """Parse OBJ text, raising ValueError for malformed or unsupported faces.

    Supports xyz or xyzw vertices (w must be nonzero), uv texture coordinates
    (an optional third coordinate is validated and ignored), and all standard
    polygon index forms. Indices refer to attributes already declared; negative
    indices are resolved at the face. Faces start with material ``""``.
    Empty geometry is rejected. A fan triangle with any missing UV has None
    texcoords, and remains usable for occlusion. UV degeneracy is allowed here
    and excluded only from lookup. No material library is read.
    """
    if not isinstance(text, str):
        raise ValueError("OBJ text must be a string")
    if len(text) > _MAX_TEXT_CHARACTERS:
        raise ValueError("OBJ exceeds the 16,777,216-character limit")
    vertices, texcoords, triangles = [], [], []
    normal_count = face_count = polygon_pairs = 0
    material = ""
    minimum = [math.inf, math.inf, math.inf]
    maximum = [-math.inf, -math.inf, -math.inf]

    for line_number, raw_line in enumerate(StringIO(text, newline=None), 1):
        if line_number > _MAX_LINES:
            raise ValueError("OBJ exceeds the 500,000-line limit")
        try:
            if len(raw_line) > _MAX_LINE_CHARACTERS:
                raise ValueError("OBJ line exceeds the 65,536-character limit")
            line = raw_line.partition("#")[0].strip()
            if not line:
                continue
            record = line.split(None, 1)
            kind, payload = record[0], record[1] if len(record) == 2 else ""
            if kind == "usemtl":
                if not payload:
                    raise ValueError("usemtl requires a material name")
                material = payload
            elif kind in ("v", "vt", "vn"):
                tokens = payload.split()
                allowed = (3, 4) if kind == "v" else ((2, 3) if kind == "vt" else (3,))
                if len(tokens) not in allowed:
                    raise ValueError("Malformed " + kind + " record")
                values = tuple(_number(token, kind + " coordinate") for token in tokens)
                if kind == "v":
                    if len(vertices) >= _MAX_ATTRIBUTES:
                        raise ValueError("OBJ exceeds the 200,000-vertex limit")
                    weight = values[3] if len(values) == 4 else 1.0
                    if weight == 0.0:
                        raise ValueError("Homogeneous vertex w cannot be zero")
                    vertex = tuple(value / weight for value in values[:3])
                    if not all(math.isfinite(value) for value in vertex):
                        raise ValueError("Homogeneous vertex exceeds the supported numeric range")
                    vertices.append(vertex)
                elif kind == "vt":
                    if len(texcoords) >= _MAX_ATTRIBUTES:
                        raise ValueError("OBJ exceeds the 200,000-texture-coordinate limit")
                    texcoords.append(values[:2])
                else:
                    if normal_count >= _MAX_ATTRIBUTES:
                        raise ValueError("OBJ exceeds the 200,000-normal limit")
                    normal_count += 1
            elif kind == "f":
                tokens = payload.split()
                if len(tokens) < 3:
                    raise ValueError("A face requires at least three corners")
                if len(tokens) > _MAX_FACE_CORNERS:
                    raise ValueError("Face exceeds the 256-corner limit")
                if face_count >= _MAX_FACES:
                    raise ValueError("OBJ exceeds the 200,000-face limit")
                if len(triangles) + len(tokens) - 2 > _MAX_TRIANGLES:
                    raise ValueError("OBJ exceeds the 200,000-triangle limit")
                polygon_pairs += len(tokens) * (len(tokens) - 3) // 2
                if polygon_pairs > _MAX_POLYGON_EDGE_PAIRS:
                    raise ValueError("OBJ exceeds the 2,000,000-pair polygon validation limit")
                corners = [_corner(token, len(vertices), len(texcoords), normal_count)
                           for token in tokens]
                face_vertices = tuple(vertices[corner[0]] for corner in corners)
                _validate_polygon(face_vertices)
                for index in range(1, len(corners) - 1):
                    fan = (corners[0], corners[index], corners[index + 1])
                    triangle_vertices = tuple(vertices[corner[0]] for corner in fan)
                    _normal(triangle_vertices)
                    triangle_uvs = (tuple(texcoords[corner[1]] for corner in fan)
                                    if all(corner[1] is not None for corner in fan) else None)
                    triangles.append(Triangle(triangle_vertices, triangle_uvs, material,
                                              face_count, index - 1))
                for vertex in face_vertices:
                    for axis in range(3):
                        minimum[axis] = min(minimum[axis], vertex[axis])
                        maximum[axis] = max(maximum[axis], vertex[axis])
                face_count += 1
        except ValueError as exc:
            raise ValueError("OBJ line " + str(line_number) + ": " + str(exc)) from exc

    if not triangles:
        raise ValueError("OBJ contains no polygon faces")
    return Mesh(tuple(triangles), (tuple(minimum), tuple(maximum)))


def _uv_barycentric(texcoords, uv: Vec2) -> Optional[Vec3]:
    a, b, c = texcoords
    edges = (b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1])
    if not all(math.isfinite(value) for value in edges):
        raise ValueError("UV extent exceeds the supported numeric range")
    scale = max(abs(value) for value in edges)
    if scale == 0.0:
        return None
    bx, by, cx, cy = (value / scale for value in edges)
    determinant = bx * cy - by * cx
    if abs(determinant) <= _GEOMETRY_EPSILON:
        return None
    px, py = (uv[0] - a[0]) / scale, (uv[1] - a[1]) / scale
    second = (px * cy - py * cx) / determinant
    third = (bx * py - by * px) / determinant
    weights = (1.0 - second - third, second, third)
    if not all(math.isfinite(weight) and -_UV_EPSILON <= weight <= 1.0 + _UV_EPSILON
               for weight in weights):
        return None
    return weights


def _position(vertices, weights: Vec3) -> list:
    # Anchored interpolation avoids summing very large absolute coordinates.
    edge1, edge2 = _sub(vertices[1], vertices[0]), _sub(vertices[2], vertices[0])
    position = [vertices[0][axis] + weights[1] * edge1[axis] + weights[2] * edge2[axis]
                for axis in range(3)]
    if not all(math.isfinite(value) for value in position):
        raise ValueError("Interpolated position exceeds the supported numeric range")
    return position


def geometry_at_uv(mesh: Mesh, uv: Vec2, material: str,
                   face_index: Optional[int] = None) -> List[dict]:
    """Return every matching UV candidate, including shared-edge duplicates.

    Barycentric inclusion tolerance is 1e-8. Positions are in OBJ coordinates;
    normals are unit face-winding normals. Material matching is exact. Missing
    and degenerate UVs cannot produce candidates. An absent face returns [].
    """
    if not isinstance(mesh, Mesh):
        raise ValueError("mesh must be a Mesh")
    uv = _vector(uv, 2, "uv")
    if not isinstance(material, str):
        raise ValueError("material must be a string")
    if face_index is not None and (isinstance(face_index, bool)
                                  or not isinstance(face_index, int) or face_index < 0):
        raise ValueError("face_index must be a nonnegative integer or None")
    candidates = []
    for triangle in mesh.triangles:
        if (triangle.material != material or triangle.texcoords is None
                or (face_index is not None and triangle.face_index != face_index)):
            continue
        weights = _uv_barycentric(triangle.texcoords, uv)
        if weights is not None:
            candidates.append({"position": _position(triangle.vertices, weights),
                               "normal": list(_normal(triangle.vertices)),
                               "face_index": triangle.face_index,
                               "triangle_index": triangle.triangle_index,
                               "barycentric": list(weights)})
    return candidates


def _position_barycentric(vertices, position3: Vec3, tolerance: float) -> Optional[tuple]:
    edge1, edge2, scale = _scaled_edges(vertices)
    normal = _normal(vertices)
    offset = _sub(position3, vertices[0])
    if not all(math.isfinite(value) for value in offset):
        raise ValueError("Position offset exceeds the supported numeric range")
    signed_distance = _dot(offset, normal)
    if not math.isfinite(signed_distance):
        raise ValueError("Surface distance exceeds the supported numeric range")
    surface_distance = abs(signed_distance)
    if surface_distance > tolerance:
        return None

    projected = tuple((offset[axis] - signed_distance * normal[axis]) / scale
                      for axis in range(3))
    if not all(math.isfinite(value) for value in projected):
        raise ValueError("Projected position exceeds the supported numeric range")
    area = _cross(edge1, edge2)
    # A dominant cross-product component avoids the cancellation in a Gram
    # determinant for skinny triangles already accepted by _normal.
    axis = max(range(3), key=lambda index: abs(area[index]))
    second_area = _cross(projected, edge2)
    third_area = _cross(edge1, projected)
    if not all(math.isfinite(value) for value in second_area + third_area):
        raise ValueError("Barycentric area exceeds the supported numeric range")
    second = second_area[axis] / area[axis]
    third = third_area[axis] / area[axis]
    weights = (1.0 - second - third, second, third)
    if not all(math.isfinite(weight) for weight in weights):
        raise ValueError("Barycentric coordinates exceed the supported numeric range")
    if not all(-1e-8 <= weight <= 1.0 + 1e-8 for weight in weights):
        return None
    return weights, normal, surface_distance


def geometry_at_position(mesh: Mesh, position3: Vec3, material: str,
                         face_index: Optional[int] = None,
                         tolerance: float = 1e-6) -> List[dict]:
    """Return all native triangles containing the point's plane projection.

    Positions use the actual exported document mesh coordinate system; the
    caller supplies tolerance from the native scene radius. Plane distance
    must be within tolerance, and barycentric inclusion tolerance is 1e-8.
    Material matching is exact. Missing UVs yield None, and shared-edge
    candidates remain duplicated for the caller to resolve.
    """
    if not isinstance(mesh, Mesh):
        raise ValueError("mesh must be a Mesh")
    position3 = _vector(position3, 3, "position3")
    if not isinstance(material, str):
        raise ValueError("material must be a string")
    if face_index is not None and (isinstance(face_index, bool)
                                  or not isinstance(face_index, int) or face_index < 0):
        raise ValueError("face_index must be a nonnegative integer or None")
    tolerance = _number(tolerance, "tolerance")
    if tolerance <= 0.0:
        raise ValueError("tolerance must be positive")

    candidates = []
    try:
        for triangle in mesh.triangles:
            if not isinstance(triangle, Triangle):
                raise ValueError("mesh triangles must be Triangle instances")
            if not isinstance(triangle.material, str):
                raise ValueError("triangle material must be a string")
            for label, index in (("face_index", triangle.face_index),
                                 ("triangle_index", triangle.triangle_index)):
                if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                    raise ValueError("triangle " + label + " must be a nonnegative integer")
            vertices = tuple(triangle.vertices)
            if len(vertices) != 3:
                raise ValueError("triangle must contain three vertices")
            vertices = tuple(_vector(vertex, 3, "triangle vertex") for vertex in vertices)
            texcoords = None
            if triangle.texcoords is not None:
                texcoords = tuple(triangle.texcoords)
                if len(texcoords) != 3:
                    raise ValueError("triangle must contain three texture coordinates")
                texcoords = tuple(_vector(uv, 2, "triangle texture coordinate")
                                  for uv in texcoords)
            if (triangle.material != material
                    or (face_index is not None and triangle.face_index != face_index)):
                # Validate native geometry even when filtering it out.
                _normal(vertices)
                continue
            result = _position_barycentric(vertices, position3, tolerance)
            if result is None:
                continue
            weights, normal, surface_distance = result
            uv = None
            if texcoords is not None:
                uv = [texcoords[0][axis]
                      + weights[1] * (texcoords[1][axis] - texcoords[0][axis])
                      + weights[2] * (texcoords[2][axis] - texcoords[0][axis])
                      for axis in range(2)]
                if not all(math.isfinite(value) for value in uv):
                    raise ValueError("Interpolated UV exceeds the supported numeric range")
            candidates.append({"position": _position(vertices, weights),
                               "uv": uv,
                               "normal": list(normal),
                               "face_index": triangle.face_index,
                               "triangle_index": triangle.triangle_index,
                               "barycentric": list(weights),
                               "surface_distance": surface_distance})
    except (TypeError, OverflowError) as exc:
        raise ValueError("Malformed mesh data or unsupported numeric range") from exc
    return candidates


def ray_hits(mesh: Mesh, origin: Vec3, direction: Vec3) -> List[dict]:
    """Return two-sided Moller-Trumbore hits across all materials, sorted.

    The caller supplies a normalized direction; it is not renormalized here.
    Distances of at least 1e-8 are retained. Shared-edge hits may be duplicated.
    """
    if not isinstance(mesh, Mesh):
        raise ValueError("mesh must be a Mesh")
    origin = _vector(origin, 3, "origin")
    direction = _vector(direction, 3, "direction")
    if not any(direction):
        raise ValueError("direction must be nonzero")
    hits = []
    for triangle in mesh.triangles:
        edge1, edge2, scale = _scaled_edges(triangle.vertices)
        h = _cross(direction, edge2)
        determinant = _dot(edge1, h)
        if abs(determinant) <= _GEOMETRY_EPSILON:
            continue
        inverse = 1.0 / determinant
        offset = tuple(value / scale for value in _sub(origin, triangle.vertices[0]))
        if not all(math.isfinite(value) for value in offset):
            raise ValueError("Ray offset exceeds the supported numeric range")
        second = _dot(offset, h) * inverse
        if not -_GEOMETRY_EPSILON <= second <= 1.0 + _GEOMETRY_EPSILON:
            continue
        q = _cross(offset, edge1)
        third = _dot(direction, q) * inverse
        if third < -_GEOMETRY_EPSILON or second + third > 1.0 + _GEOMETRY_EPSILON:
            continue
        distance = (_dot(edge2, q) * inverse) * scale
        if not math.isfinite(distance):
            raise ValueError("Ray distance exceeds the supported numeric range")
        if distance < _RAY_EPSILON:
            continue
        hits.append({"distance": distance,
                     "position": _position(triangle.vertices, (1.0 - second - third, second, third)),
                     "material": triangle.material,
                     "face_index": triangle.face_index,
                     "triangle_index": triangle.triangle_index})
    hits.sort(key=lambda hit: (hit["distance"], hit["face_index"], hit["triangle_index"]))
    return hits


# ---------------------------------------------------------------------------
# P04: Pure-Python Spatial AABB BVH, UV Island Adjacency & Path Splitting
# ---------------------------------------------------------------------------

_MAX_INDEX_BYTES = 64 * 1024 * 1024
_ESTIMATED_BYTES_PER_TRIANGLE = 320  # conservative estimate for Python BVH + bounds + adjacency
_BVH_LEAF_SIZE = 16


class GeometryOperationCancelled(InterruptedError):
    """Raised when a caller-provided cancel callback or deadline stops a geometry query."""


def _check_cancel_deadline(cancel_check: Optional[Callable[[], bool]],
                           deadline_monotonic: Optional[float]) -> None:
    if cancel_check is not None and cancel_check():
        raise GeometryOperationCancelled("Mesh geometry operation was cancelled.")
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        raise GeometryOperationCancelled("Mesh geometry operation exceeded its deadline.")


def _build_bvh_3d(aabbs, centroids, indices, *,
                  cancel_check=None, deadline_monotonic=None):
    """Iterative midpoint-split 3D AABB BVH in pure Python.

    Each node is a flat tuple:
      (minx, miny, minz, maxx, maxy, maxz, left, right, start, count)
    Leaf nodes have left == -1 and right == -1; triangle indices live in order[start:start+count].
    """
    if not indices:
        return [], []
    order = list(indices)
    nodes = []
    # Reserve root node slot 0
    nodes.append(None)
    stack = [(0, 0, len(order))]
    steps = 0
    while stack:
        steps += 1
        if (steps & 255) == 0:
            _check_cancel_deadline(cancel_check, deadline_monotonic)
        node_idx, start, end = stack.pop()
        count = end - start
        first_box = aabbs[order[start]]
        mn0, mn1, mn2, mx0, mx1, mx2 = first_box
        c0 = centroids[order[start]]
        cmn0 = cmx0 = c0[0]
        cmn1 = cmx1 = c0[1]
        cmn2 = cmx2 = c0[2]
        for k in range(start + 1, end):
            ti = order[k]
            b0, b1, b2, b3, b4, b5 = aabbs[ti]
            if b0 < mn0: mn0 = b0
            if b1 < mn1: mn1 = b1
            if b2 < mn2: mn2 = b2
            if b3 > mx0: mx0 = b3
            if b4 > mx1: mx1 = b4
            if b5 > mx2: mx2 = b5
            cx, cy, cz = centroids[ti]
            if cx < cmn0: cmn0 = cx
            elif cx > cmx0: cmx0 = cx
            if cy < cmn1: cmn1 = cy
            elif cy > cmx1: cmx1 = cy
            if cz < cmn2: cmn2 = cz
            elif cz > cmx2: cmx2 = cz

        if count <= _BVH_LEAF_SIZE:
            nodes[node_idx] = (mn0, mn1, mn2, mx0, mx1, mx2, -1, -1, start, count)
            continue

        span0, span1, span2 = cmx0 - cmn0, cmx1 - cmn1, cmx2 - cmn2
        if span0 >= span1 and span0 >= span2:
            axis = 0
            mid = 0.5 * (cmn0 + cmx0)
            max_span = span0
        elif span1 >= span2:
            axis = 1
            mid = 0.5 * (cmn1 + cmx1)
            max_span = span1
        else:
            axis = 2
            mid = 0.5 * (cmn2 + cmx2)
            max_span = span2

        if max_span <= _GEOMETRY_EPSILON:
            split = start + (count >> 1)
        else:
            seg = order[start:end]
            left_part = [ti for ti in seg if centroids[ti][axis] < mid]
            right_part = [ti for ti in seg if centroids[ti][axis] >= mid]
            if not left_part or not right_part:
                split = start + (count >> 1)
            else:
                split = start + len(left_part)
                order[start:split] = left_part
                order[split:end] = right_part

        left_idx = len(nodes)
        right_idx = left_idx + 1
        nodes.append(None)
        nodes.append(None)
        nodes[node_idx] = (mn0, mn1, mn2, mx0, mx1, mx2, left_idx, right_idx, -1, 0)
        stack.append((right_idx, split, end))
        stack.append((left_idx, start, split))
    return nodes, order


def _build_bvh_2d(aabbs, centroids, indices, *,
                  cancel_check=None, deadline_monotonic=None):
    """Iterative midpoint-split 2D UV AABB BVH in pure Python.

    Each node: (minu, minv, maxu, maxv, left, right, start, count).
    """
    if not indices:
        return [], []
    order = list(indices)
    nodes = [None]
    stack = [(0, 0, len(order))]
    steps = 0
    while stack:
        steps += 1
        if (steps & 255) == 0:
            _check_cancel_deadline(cancel_check, deadline_monotonic)
        node_idx, start, end = stack.pop()
        count = end - start
        mn0, mn1, mx0, mx1 = aabbs[order[start]]
        c0 = centroids[order[start]]
        cmn0 = cmx0 = c0[0]
        cmn1 = cmx1 = c0[1]
        for k in range(start + 1, end):
            ti = order[k]
            b0, b1, b2, b3 = aabbs[ti]
            if b0 < mn0: mn0 = b0
            if b1 < mn1: mn1 = b1
            if b2 > mx0: mx0 = b2
            if b3 > mx1: mx1 = b3
            cu, cv = centroids[ti]
            if cu < cmn0: cmn0 = cu
            elif cu > cmx0: cmx0 = cu
            if cv < cmn1: cmn1 = cv
            elif cv > cmx1: cmx1 = cv

        if count <= _BVH_LEAF_SIZE:
            nodes[node_idx] = (mn0, mn1, mx0, mx1, -1, -1, start, count)
            continue

        span0, span1 = cmx0 - cmn0, cmx1 - cmn1
        if span0 >= span1:
            axis = 0
            mid = 0.5 * (cmn0 + cmx0)
            max_span = span0
        else:
            axis = 1
            mid = 0.5 * (cmn1 + cmx1)
            max_span = span1

        if max_span <= _GEOMETRY_EPSILON:
            split = start + (count >> 1)
        else:
            seg = order[start:end]
            left_part = [ti for ti in seg if centroids[ti][axis] < mid]
            right_part = [ti for ti in seg if centroids[ti][axis] >= mid]
            if not left_part or not right_part:
                split = start + (count >> 1)
            else:
                split = start + len(left_part)
                order[start:split] = left_part
                order[split:end] = right_part

        left_idx = len(nodes)
        right_idx = left_idx + 1
        nodes.append(None)
        nodes.append(None)
        nodes[node_idx] = (mn0, mn1, mx0, mx1, left_idx, right_idx, -1, 0)
        stack.append((right_idx, split, end))
        stack.append((left_idx, start, split))
    return nodes, order


def _ray_hits_aabb(origin: Vec3, inv_dir: Tuple[float, float, float],
                   mn0: float, mn1: float, mn2: float,
                   mx0: float, mx1: float, mx2: float) -> bool:
    eps = 1e-6
    ox, oy, oz = origin
    ix, iy, iz = inv_dir

    if ix is not None:
        t1 = (mn0 - eps - ox) * ix
        t2 = (mx0 + eps - ox) * ix
        tmin = t1 if t1 < t2 else t2
        tmax = t2 if t1 < t2 else t1
    else:
        if ox < mn0 - eps or ox > mx0 + eps:
            return False
        tmin, tmax = -math.inf, math.inf

    if iy is not None:
        t1 = (mn1 - eps - oy) * iy
        t2 = (mx1 + eps - oy) * iy
        tymin = t1 if t1 < t2 else t2
        tymax = t2 if t1 < t2 else t1
        if tymin > tmin: tmin = tymin
        if tymax < tmax: tmax = tymax
        if tmax < tmin:
            return False
    elif oy < mn1 - eps or oy > mx1 + eps:
        return False

    if iz is not None:
        t1 = (mn2 - eps - oz) * iz
        t2 = (mx2 + eps - oz) * iz
        tzmin = t1 if t1 < t2 else t2
        tzmax = t2 if t1 < t2 else t1
        if tzmin > tmin: tmin = tzmin
        if tzmax < tmax: tmax = tzmax
        if tmax < tmin:
            return False
    elif oz < mn2 - eps or oz > mx2 + eps:
        return False

    return tmax >= _RAY_EPSILON - eps


def _q3(v: Vec3) -> Tuple[int, int, int]:
    return (int(round(v[0] * 1_000_000)), int(round(v[1] * 1_000_000)), int(round(v[2] * 1_000_000)))


def _q2(uv: Vec2) -> Tuple[int, int]:
    return (int(round(uv[0] * 1_000_000)), int(round(uv[1] * 1_000_000)))


def _uv_winding(texcoords: Optional[Tuple[Vec2, Vec2, Vec2]]) -> int:
    if texcoords is None:
        return 0
    a, b, c = texcoords
    area = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    if area > _GEOMETRY_EPSILON:
        return 1
    if area < -_GEOMETRY_EPSILON:
        return -1
    return 0


class MeshGeometryIndex:
    """Spatial AABB BVH + UV island/adjacency index bound to mesh/document/stack/topology (P04)."""

    def __init__(self, mesh: Mesh, *,
                 mesh_digest: Optional[str] = None,
                 document: Optional[str] = None,
                 stack: Optional[str] = None,
                 topology_key: Optional[object] = None,
                 coordinate_system: str = "obj_native",
                 mesh_map_state: Optional[object] = None,
                 max_index_bytes: int = _MAX_INDEX_BYTES,
                 cancel_check: Optional[Callable[[], bool]] = None,
                 deadline_monotonic: Optional[float] = None):
        if not isinstance(mesh, Mesh):
            raise ValueError("mesh must be a Mesh")
        n_tris = len(mesh.triangles)
        estimated_bytes = n_tris * _ESTIMATED_BYTES_PER_TRIANGLE
        if estimated_bytes > max_index_bytes:
            raise ValueError(
                f"Mesh geometry index requires ~{estimated_bytes:,} bytes for {n_tris:,} triangles, "
                f"exceeding budget {max_index_bytes:,} bytes."
            )
        self.mesh = mesh
        self.mesh_digest = mesh_digest
        self.document = document
        self.stack = stack
        self.topology_key = topology_key
        self.coordinate_system = coordinate_system
        self.mesh_map_state = mesh_map_state
        self.estimated_index_bytes = estimated_bytes

        # Precompute 3D & 2D AABBs and centroids.
        aabb3 = [None] * n_tris
        cent3 = [None] * n_tris
        aabb2 = [None] * n_tris
        cent2 = [None] * n_tris
        mat_uv_indices: Dict[str, List[int]] = {}
        mat_pos_indices: Dict[str, List[int]] = {}

        for idx, tri in enumerate(mesh.triangles):
            if (idx & 4095) == 0:
                _check_cancel_deadline(cancel_check, deadline_monotonic)
            v0, v1, v2 = tri.vertices
            mnx = v0[0] if v0[0] < v1[0] else v1[0]
            if v2[0] < mnx: mnx = v2[0]
            mny = v0[1] if v0[1] < v1[1] else v1[1]
            if v2[1] < mny: mny = v2[1]
            mnz = v0[2] if v0[2] < v1[2] else v1[2]
            if v2[2] < mnz: mnz = v2[2]
            mxx = v0[0] if v0[0] > v1[0] else v1[0]
            if v2[0] > mxx: mxx = v2[0]
            mxy = v0[1] if v0[1] > v1[1] else v1[1]
            if v2[1] > mxy: mxy = v2[1]
            mxz = v0[2] if v0[2] > v1[2] else v1[2]
            if v2[2] > mxz: mxz = v2[2]
            aabb3[idx] = (mnx, mny, mnz, mxx, mxy, mxz)
            cent3[idx] = ((v0[0] + v1[0] + v2[0]) / 3.0,
                          (v0[1] + v1[1] + v2[1]) / 3.0,
                          (v0[2] + v1[2] + v2[2]) / 3.0)
            mat_pos_indices.setdefault(tri.material, []).append(idx)
            if tri.texcoords is not None:
                u0, u1, u2 = tri.texcoords
                mnu = min(u0[0], u1[0], u2[0])
                mnv = min(u0[1], u1[1], u2[1])
                mxu = max(u0[0], u1[0], u2[0])
                mxv = max(u0[1], u1[1], u2[1])
                aabb2[idx] = (mnu, mnv, mxu, mxv)
                cent2[idx] = ((u0[0] + u1[0] + u2[0]) / 3.0, (u0[1] + u1[1] + u2[1]) / 3.0)
                mat_uv_indices.setdefault(tri.material, []).append(idx)

        self._aabb3 = aabb3
        self._aabb2 = aabb2
        # Global 3D BVH across all materials (for ray_hits occlusion across texture sets).
        self._ray_nodes, self._ray_order = _build_bvh_3d(
            aabb3, cent3, list(range(n_tris)),
            cancel_check=cancel_check, deadline_monotonic=deadline_monotonic,
        )
        # Per-material 3D position BVHs and 2D UV BVHs.
        self._pos_bvhs: Dict[str, Tuple[list, list]] = {}
        for mat, idxs in mat_pos_indices.items():
            self._pos_bvhs[mat] = _build_bvh_3d(
                aabb3, cent3, idxs, cancel_check=cancel_check, deadline_monotonic=deadline_monotonic,
            )
        self._uv_bvhs: Dict[str, Tuple[list, list]] = {}
        for mat, idxs in mat_uv_indices.items():
            self._uv_bvhs[mat] = _build_bvh_2d(
                aabb2, cent2, idxs, cancel_check=cancel_check, deadline_monotonic=deadline_monotonic,
            )

        # Adjacency & UV island tables built lazily on demand.
        self._adjacency_ready = False
        self._pos_adj: Dict[int, Set[int]] = {}
        self._uv_adj: Dict[int, Set[int]] = {}
        self._uv_windings: List[int] = []
        self._tri_island: Dict[int, int] = {}
        self._seam_pairs: Dict[Tuple[int, int], str] = {}  # (min_t, max_t) -> "uv_seam" | "mirrored_uv"

    @property
    def binding_key(self) -> tuple:
        return (self.mesh_digest, self.document, self.stack, self.topology_key,
                self.coordinate_system, self.mesh_map_state)

    def matches_binding(self, *, mesh_digest=None, document=None, stack=None,
                        topology_key=None, coordinate_system="obj_native",
                        mesh_map_state=None) -> bool:
        return self.binding_key == (mesh_digest, document, stack, topology_key,
                                    coordinate_system, mesh_map_state)

    def ensure_adjacency(self, *, cancel_check=None, deadline_monotonic=None) -> None:
        if self._adjacency_ready:
            return
        tris = self.mesh.triangles
        n_tris = len(tris)
        windings = [_uv_winding(tri.texcoords) for tri in tris]
        edge_map: Dict[Tuple[str, Tuple[int, int, int], Tuple[int, int, int]], List[Tuple[int, Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]]] = {}
        for idx, tri in enumerate(tris):
            if (idx & 2047) == 0:
                _check_cancel_deadline(cancel_check, deadline_monotonic)
            qv = (_q3(tri.vertices[0]), _q3(tri.vertices[1]), _q3(tri.vertices[2]))
            qu = (_q2(tri.texcoords[0]), _q2(tri.texcoords[1]), _q2(tri.texcoords[2])) if tri.texcoords is not None else None
            for a, b in ((0, 1), (1, 2), (2, 0)):
                va, vb = qv[a], qv[b]
                ekey = (tri.material, va, vb) if va <= vb else (tri.material, vb, va)
                if qu is not None:
                    ua, ub = qu[a], qu[b]
                    uv_edge = (ua, ub) if ua <= ub else (ub, ua)
                else:
                    uv_edge = None
                edge_map.setdefault(ekey, []).append((idx, uv_edge))

        pos_adj: Dict[int, Set[int]] = {i: set() for i in range(n_tris)}
        uv_adj: Dict[int, Set[int]] = {i: set() for i in range(n_tris)}
        seam_pairs: Dict[Tuple[int, int], str] = {}

        for entries in edge_map.values():
            if len(entries) < 2:
                continue
            for i in range(len(entries)):
                t1, uv1 = entries[i]
                for j in range(i + 1, len(entries)):
                    t2, uv2 = entries[j]
                    pos_adj[t1].add(t2)
                    pos_adj[t2].add(t1)
                    pair = (t1, t2) if t1 < t2 else (t2, t1)
                    w1, w2 = windings[t1], windings[t2]
                    if uv1 is not None and uv2 is not None and uv1 == uv2 and w1 != 0 and w1 == w2:
                        uv_adj[t1].add(t2)
                        uv_adj[t2].add(t1)
                    elif w1 != 0 and w2 != 0 and w1 != w2:
                        seam_pairs[pair] = "mirrored_uv"
                    else:
                        seam_pairs[pair] = "uv_seam"

        # Connected components over UV adjacency define exact UV islands.
        tri_island: Dict[int, int] = {}
        island_id = 0
        for idx in range(n_tris):
            if idx in tri_island or tris[idx].texcoords is None:
                continue
            queue = [idx]
            tri_island[idx] = island_id
            while queue:
                cur = queue.pop()
                for nxt in uv_adj[cur]:
                    if nxt not in tri_island:
                        tri_island[nxt] = island_id
                        queue.append(nxt)
            island_id += 1

        self._pos_adj = pos_adj
        self._uv_adj = uv_adj
        self._uv_windings = windings
        self._tri_island = tri_island
        self._seam_pairs = seam_pairs
        self._adjacency_ready = True

    def triangle_island(self, global_tri_index: int) -> Optional[int]:
        self.ensure_adjacency()
        return self._tri_island.get(global_tri_index)

    def uv_islands(self, material: str) -> Dict[int, List[int]]:
        self.ensure_adjacency()
        islands: Dict[int, List[int]] = {}
        for idx, tri in enumerate(self.mesh.triangles):
            if tri.material == material and idx in self._tri_island:
                islands.setdefault(self._tri_island[idx], []).append(idx)
        return islands

    def geometry_at_uv(self, uv: Vec2, material: str,
                       face_index: Optional[int] = None, *,
                       cancel_check=None, deadline_monotonic=None) -> List[dict]:
        uv = _vector(uv, 2, "uv")
        if not isinstance(material, str):
            raise ValueError("material must be a string")
        if face_index is not None and (isinstance(face_index, bool)
                                      or not isinstance(face_index, int) or face_index < 0):
            raise ValueError("face_index must be a nonnegative integer or None")
        bvh = self._uv_bvhs.get(material)
        if not bvh:
            return []
        nodes, order = bvh
        if not nodes:
            return []
        px, py = uv
        eps = 1e-6
        tris = self.mesh.triangles
        candidates = []
        stack = [0]
        steps = 0
        while stack:
            steps += 1
            if (steps & 255) == 0:
                _check_cancel_deadline(cancel_check, deadline_monotonic)
            mn0, mn1, mx0, mx1, left, right, start, count = nodes[stack.pop()]
            if px < mn0 - eps or px > mx0 + eps or py < mn1 - eps or py > mx1 + eps:
                continue
            if left == -1:
                for k in range(start, start + count):
                    ti = order[k]
                    tri = tris[ti]
                    if face_index is not None and tri.face_index != face_index:
                        continue
                    weights = _uv_barycentric(tri.texcoords, uv)
                    if weights is not None:
                        candidates.append({
                            "position": _position(tri.vertices, weights),
                            "normal": list(_normal(tri.vertices)),
                            "face_index": tri.face_index,
                            "triangle_index": tri.triangle_index,
                            "global_triangle_index": ti,
                            "barycentric": list(weights),
                        })
            else:
                stack.append(right)
                stack.append(left)
        return candidates

    def geometry_at_position(self, position3: Vec3, material: str,
                             face_index: Optional[int] = None,
                             tolerance: float = 1e-6, *,
                             cancel_check=None, deadline_monotonic=None) -> List[dict]:
        position3 = _vector(position3, 3, "position3")
        if not isinstance(material, str):
            raise ValueError("material must be a string")
        if face_index is not None and (isinstance(face_index, bool)
                                      or not isinstance(face_index, int) or face_index < 0):
            raise ValueError("face_index must be a nonnegative integer or None")
        tolerance = _number(tolerance, "tolerance")
        if tolerance <= 0.0:
            raise ValueError("tolerance must be positive")
        bvh = self._pos_bvhs.get(material)
        if not bvh:
            return []
        nodes, order = bvh
        if not nodes:
            return []
        px, py, pz = position3
        pad = tolerance + 1e-6
        tris = self.mesh.triangles
        candidates = []
        stack = [0]
        steps = 0
        while stack:
            steps += 1
            if (steps & 255) == 0:
                _check_cancel_deadline(cancel_check, deadline_monotonic)
            mn0, mn1, mn2, mx0, mx1, mx2, left, right, start, count = nodes[stack.pop()]
            if (px < mn0 - pad or px > mx0 + pad or py < mn1 - pad or py > mx1 + pad
                    or pz < mn2 - pad or pz > mx2 + pad):
                continue
            if left == -1:
                for k in range(start, start + count):
                    ti = order[k]
                    tri = tris[ti]
                    if face_index is not None and tri.face_index != face_index:
                        continue
                    res = _position_barycentric(tri.vertices, position3, tolerance)
                    if res is None:
                        continue
                    weights, normal, surface_distance = res
                    uv = None
                    if tri.texcoords is not None:
                        tc = tri.texcoords
                        uv = [tc[0][axis] + weights[1] * (tc[1][axis] - tc[0][axis])
                              + weights[2] * (tc[2][axis] - tc[0][axis]) for axis in range(2)]
                    candidates.append({
                        "position": _position(tri.vertices, weights),
                        "uv": uv,
                        "normal": list(normal),
                        "face_index": tri.face_index,
                        "triangle_index": tri.triangle_index,
                        "global_triangle_index": ti,
                        "barycentric": list(weights),
                        "surface_distance": surface_distance,
                    })
            else:
                stack.append(right)
                stack.append(left)
        return candidates

    def ray_hits(self, origin: Vec3, direction: Vec3, *,
                 cancel_check=None, deadline_monotonic=None) -> List[dict]:
        origin = _vector(origin, 3, "origin")
        direction = _vector(direction, 3, "direction")
        if not any(direction):
            raise ValueError("direction must be nonzero")
        if not self._ray_nodes:
            return []
        inv_dir = tuple((1.0 / d) if abs(d) > 1e-18 else None for d in direction)
        nodes, order = self._ray_nodes, self._ray_order
        tris = self.mesh.triangles
        hits = []
        stack = [0]
        steps = 0
        while stack:
            steps += 1
            if (steps & 255) == 0:
                _check_cancel_deadline(cancel_check, deadline_monotonic)
            mn0, mn1, mn2, mx0, mx1, mx2, left, right, start, count = nodes[stack.pop()]
            if not _ray_hits_aabb(origin, inv_dir, mn0, mn1, mn2, mx0, mx1, mx2):
                continue
            if left == -1:
                for k in range(start, start + count):
                    tri = tris[order[k]]
                    edge1, edge2, scale = _scaled_edges(tri.vertices)
                    h = _cross(direction, edge2)
                    determinant = _dot(edge1, h)
                    if abs(determinant) <= _GEOMETRY_EPSILON:
                        continue
                    inverse = 1.0 / determinant
                    offset = tuple(value / scale for value in _sub(origin, tri.vertices[0]))
                    second = _dot(offset, h) * inverse
                    if not -_GEOMETRY_EPSILON <= second <= 1.0 + _GEOMETRY_EPSILON:
                        continue
                    q = _cross(offset, edge1)
                    third = _dot(direction, q) * inverse
                    if third < -_GEOMETRY_EPSILON or second + third > 1.0 + _GEOMETRY_EPSILON:
                        continue
                    distance = (_dot(edge2, q) * inverse) * scale
                    if not math.isfinite(distance) or distance < _RAY_EPSILON:
                        continue
                    hits.append({
                        "distance": distance,
                        "position": _position(tri.vertices, (1.0 - second - third, second, third)),
                        "material": tri.material,
                        "face_index": tri.face_index,
                        "triangle_index": tri.triangle_index,
                    })
            else:
                stack.append(right)
                stack.append(left)
        hits.sort(key=lambda hit: (hit["distance"], hit["face_index"], hit["triangle_index"]))
        return hits

    def split_stroke_path(self, points, material: str, *,
                          coordinate_space: str = "mesh_uv",
                          protected_faces: Optional[Iterable[int]] = None,
                          camera_forward: Optional[Vec3] = None,
                          brush_footprint_uv: float = 0.0,
                          uv_error_tolerance: float = 1e-3,
                          max_samples: int = 4096,
                          surface_tolerance: float = 1e-4,
                          cancel_check=None,
                          deadline_monotonic=None) -> dict:
        """Split/clip stroke paths across UV seams, separate/concave islands, mirrored UVs,
        backfaces, and protected polygons using triangle adjacency (P04).

        Adaptive sampling never claims native brush footprint verification; post-stroke
        raster observation (P03) remains the final ground truth.
        """
        if coordinate_space not in {"mesh_uv", "mesh_position"}:
            raise ValueError("coordinate_space must be mesh_uv or mesh_position")
        if not points:
            return {"segments": [], "splits": [], "split_reasons": [], "sample_count": 0,
                    "budget_exceeded": False, "native_footprint_verified": False}
        self.ensure_adjacency(cancel_check=cancel_check, deadline_monotonic=deadline_monotonic)
        protected = set(protected_faces or ())
        cam_fwd = _vector(camera_forward, 3, "camera_forward") if camera_forward is not None else None

        # Choose adaptive step from brush footprint & UV tolerance.
        if brush_footprint_uv and brush_footprint_uv > 0:
            step = max(uv_error_tolerance, min(0.05, brush_footprint_uv * 0.5))
        else:
            step = max(uv_error_tolerance, 0.02)

        # Preflight worst-case sampling budget BEFORE doing any work.
        seg_counts = []
        total_est = 1
        for i in range(len(points) - 1):
            dist = math.dist(points[i], points[i + 1])
            n_sub = max(1, int(math.ceil(dist / step))) if dist > 0 else 1
            seg_counts.append(n_sub)
            total_est += n_sub
        if total_est > max_samples:
            # Recommend a safe prefix of points within budget.
            running = 1
            rec_points = 1
            for n_sub in seg_counts:
                if running + n_sub > max_samples:
                    break
                running += n_sub
                rec_points += 1
            return {
                "segments": [],
                "splits": [],
                "split_reasons": ["path_budget_exceeded"],
                "sample_count": 0,
                "estimated_samples": total_est,
                "max_samples": max_samples,
                "recommended_point_range": [0, rec_points],
                "budget_exceeded": True,
                "native_footprint_verified": False,
            }

        # Build sampled point sequence.
        sampled = [list(points[0])]
        for i, n_sub in enumerate(seg_counts):
            p0, p1 = points[i], points[i + 1]
            dim = len(p0)
            for k in range(1, n_sub + 1):
                t = k / n_sub
                sampled.append([p0[d] + t * (p1[d] - p0[d]) for d in range(dim)])

        segments: List[List[List[float]]] = []
        splits: List[dict] = []
        current_seg: List[List[float]] = []
        prev_state = None  # (global_tri, island_id, winding)
        last_valid_island = None

        for s_idx, pt in enumerate(sampled):
            if (s_idx & 63) == 0:
                _check_cancel_deadline(cancel_check, deadline_monotonic)
            if coordinate_space == "mesh_uv":
                cands = self.geometry_at_uv(pt, material, cancel_check=cancel_check, deadline_monotonic=deadline_monotonic)
            else:
                cands = self.geometry_at_position(pt, material, tolerance=surface_tolerance,
                                                  cancel_check=cancel_check, deadline_monotonic=deadline_monotonic)

            # Filter invalid/protected/backfacing candidates.
            if not cands:
                if current_seg:
                    segments.append(current_seg)
                    current_seg = []
                reason = "island_gap" if prev_state is not None else "off_surface"
                splits.append({"sample_index": s_idx, "reason": reason, "point": list(pt)})
                prev_state = None
                continue

            # Pick candidate matching previous island/triangle if on a shared edge.
            chosen = cands[0]
            if prev_state is not None and len(cands) > 1:
                for c in cands:
                    gti = c["global_triangle_index"]
                    if gti == prev_state[0] or gti in self._uv_adj.get(prev_state[0], ()):
                        chosen = c
                        break

            gti = chosen["global_triangle_index"]
            face_idx = chosen["face_index"]
            if face_idx in protected:
                if current_seg:
                    segments.append(current_seg)
                    current_seg = []
                splits.append({"sample_index": s_idx, "reason": "protected_polygon",
                               "face_index": face_idx, "point": list(pt)})
                prev_state = None
                continue

            if cam_fwd is not None and _dot(tuple(chosen["normal"]), cam_fwd) >= -1e-8:
                if current_seg:
                    segments.append(current_seg)
                    current_seg = []
                splits.append({"sample_index": s_idx, "reason": "backface",
                               "face_index": face_idx, "point": list(pt)})
                prev_state = None
                continue

            island = self._tri_island.get(gti)
            winding = self._uv_windings[gti] if gti < len(self._uv_windings) else 0

            if prev_state is not None:
                prev_tri, prev_island, prev_winding = prev_state
                if gti != prev_tri:
                    split_reason = None
                    pair = (prev_tri, gti) if prev_tri < gti else (gti, prev_tri)
                    if pair in self._seam_pairs:
                        split_reason = self._seam_pairs[pair]
                    elif prev_winding != 0 and winding != 0 and prev_winding != winding:
                        split_reason = "mirrored_uv"
                    elif prev_island != island:
                        if gti in self._pos_adj.get(prev_tri, ()):
                            split_reason = "uv_seam"
                        else:
                            split_reason = "different_island"
                    if split_reason is not None:
                        if current_seg:
                            segments.append(current_seg)
                            current_seg = []
                        splits.append({
                            "sample_index": s_idx,
                            "reason": split_reason,
                            "from_triangle": prev_tri,
                            "to_triangle": gti,
                            "from_island": prev_island,
                            "to_island": island,
                            "point": list(pt),
                        })

            if not current_seg and last_valid_island is not None and island == last_valid_island and splits and splits[-1]["reason"] == "island_gap":
                # Confirmed concave island re-entry after crossing empty gap.
                splits[-1]["concave_island_reentry"] = True

            current_seg.append(list(pt))
            prev_state = (gti, island, winding)
            last_valid_island = island

        if current_seg:
            segments.append(current_seg)

        return {
            "segments": segments,
            "splits": splits,
            "split_reasons": sorted({s["reason"] for s in splits}),
            "sample_count": len(sampled),
            "adaptive_step": step,
            "budget_exceeded": False,
            "native_footprint_verified": False,
        }
