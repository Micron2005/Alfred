"""Grade a part from its exported STL, with no CAD program involved.

This is the independent check. Onshape says what it built; the mesh shows
it. Everything here is stdlib and works on any machine, for any model's part.

    read(data)          -> Mesh (binary or ASCII STL)
    mesh.bbox()         -> (min, max) corners in mm
    mesh.volume()       -> enclosed volume in mm^3 (needs a closed mesh)
    mesh.open_edges()   -> edges not shared by exactly two triangles
    mesh.shells()       -> number of separate pieces
    mesh.contains(p)    -> is the point inside the solid?
"""

from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass

Vec = tuple[float, float, float]

# Vertices closer than this are the same vertex (STL repeats every corner).
WELD_MM = 1e-4
# A ray that is not parallel to any axis, so it rarely grazes an edge.
_RAY = (1.0, 0.0123456, 0.0071234)


def _sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a: Vec, b: Vec) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


@dataclass
class Mesh:
    triangles: list[tuple[Vec, Vec, Vec]]

    def bbox(self) -> tuple[Vec, Vec]:
        if not self.triangles:
            return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
        xs = [v[0] for t in self.triangles for v in t]
        ys = [v[1] for t in self.triangles for v in t]
        zs = [v[2] for t in self.triangles for v in t]
        return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))

    def size(self) -> Vec:
        lo, hi = self.bbox()
        return (hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2])

    def volume(self) -> float:
        total = sum(_dot(a, _cross(b, c)) for a, b, c in self.triangles) / 6.0
        return abs(total)

    def _key(self, v: Vec) -> tuple[int, int, int]:
        return (round(v[0] / WELD_MM), round(v[1] / WELD_MM), round(v[2] / WELD_MM))

    def open_edges(self) -> int:
        counts: dict[tuple, int] = {}
        for tri in self.triangles:
            keys = [self._key(v) for v in tri]
            for i in range(3):
                a, b = keys[i], keys[(i + 1) % 3]
                if a == b:
                    continue
                edge = (a, b) if a < b else (b, a)
                counts[edge] = counts.get(edge, 0) + 1
        return sum(1 for n in counts.values() if n != 2)

    def shells(self) -> int:
        parent: dict[tuple, tuple] = {}

        def find(k):
            while parent.setdefault(k, k) != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        for tri in self.triangles:
            keys = [self._key(v) for v in tri]
            root = find(keys[0])
            for k in keys[1:]:
                other = find(k)
                if other != root:
                    parent[other] = root
        return len({find(k) for k in list(parent)})

    def contains(self, p: Vec) -> bool:
        """Even-odd ray cast. Points exactly on a face are unreliable; probes
        should sit well inside or well outside."""
        hits = 0
        for a, b, c in self.triangles:
            e1, e2 = _sub(b, a), _sub(c, a)
            h = _cross(_RAY, e2)
            det = _dot(e1, h)
            if abs(det) < 1e-12:
                continue
            inv = 1.0 / det
            s = _sub(p, a)
            u = inv * _dot(s, h)
            if u < 0.0 or u > 1.0:
                continue
            q = _cross(s, e1)
            v = inv * _dot(_RAY, q)
            if v < 0.0 or u + v > 1.0:
                continue
            if inv * _dot(e2, q) > 1e-9:
                hits += 1
        return hits % 2 == 1

    def moved(self, offset: Vec) -> "Mesh":
        ox, oy, oz = offset
        return Mesh([tuple((v[0] + ox, v[1] + oy, v[2] + oz) for v in t) for t in self.triangles])

    def to_origin(self) -> "Mesh":
        """The same part with its bounding box's low corner at 0,0,0. The
        ladder's probes are written in that frame, so where the model put the
        part does not matter, only its shape."""
        lo, _ = self.bbox()
        return self.moved((-lo[0], -lo[1], -lo[2]))


def read(data: bytes) -> Mesh:
    if len(data) >= 84:
        count = struct.unpack_from("<I", data, 80)[0]
        if 84 + count * 50 == len(data):
            triangles = []
            for i in range(count):
                vals = struct.unpack_from("<12f", data, 84 + i * 50)
                triangles.append((vals[3:6], vals[6:9], vals[9:12]))
            return Mesh(triangles)
    text = data.decode(errors="replace")
    if "facet" not in text:
        raise ValueError("not an STL file (no binary header match, no ASCII facets)")
    nums = r"([-+0-9.eE]+)"
    verts = [tuple(float(x) for x in m) for m in
             re.findall(rf"vertex\s+{nums}\s+{nums}\s+{nums}", text)]
    if len(verts) % 3:
        raise ValueError("ASCII STL has a broken facet (vertex count not a multiple of 3)")
    return Mesh([tuple(verts[i:i + 3]) for i in range(0, len(verts), 3)])


def write_binary(mesh: Mesh) -> bytes:
    """Used by the tests to make known shapes."""
    out = bytearray(b"alfred cadlab".ljust(80, b" "))
    out += struct.pack("<I", len(mesh.triangles))
    for a, b, c in mesh.triangles:
        n = _cross(_sub(b, a), _sub(c, a))
        length = math.sqrt(_dot(n, n)) or 1.0
        out += struct.pack("<12fH", n[0] / length, n[1] / length, n[2] / length, *a, *b, *c, 0)
    return bytes(out)


def box(lo: Vec, hi: Vec) -> Mesh:
    """A closed box mesh, outward-facing, for tests and examples."""
    x0, y0, z0 = lo
    x1, y1, z1 = hi
    v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
         (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    return Mesh([(v[a], v[b], v[c]) for a, b, c in faces])
