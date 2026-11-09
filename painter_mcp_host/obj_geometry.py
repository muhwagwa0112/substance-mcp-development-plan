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
from typing import List, Optional, Tuple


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

__all__ = ["Triangle", "Mesh", "parse_obj", "geometry_at_uv", "geometry_at_position", "ray_hits"]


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
