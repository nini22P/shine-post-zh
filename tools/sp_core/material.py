"""Unity Material (21) parser and .mat.json serializer/patcher."""
from __future__ import annotations

import struct
from typing import Any

from .unity import align

class MaterialInfo:
    """Lossless Unity 6000.0 Material (class 21) parser and property patcher."""

    def __init__(self, raw: bytes, endian: str = "<") -> None:
        self.raw = raw
        self.endian = endian
        e = endian
        o = 0

        def u32() -> int:
            nonlocal o
            v = struct.unpack_from(e + "I", raw, o)[0]; o += 4; return v

        def i32() -> int:
            nonlocal o
            v = struct.unpack_from(e + "i", raw, o)[0]; o += 4; return v

        def f32() -> float:
            nonlocal o
            v = struct.unpack_from(e + "f", raw, o)[0]; o += 4; return v

        def rstr() -> str:
            nonlocal o
            n = u32(); s = raw[o : o + n].decode("utf-8", "replace"); o = align(o + n, 4); return s

        self.name = rstr()
        o += 12  # m_Shader
        self.valid_keywords = [rstr() for _ in range(u32())]
        self.invalid_keywords = [rstr() for _ in range(u32())]
        o += 8  # lightmapFlags + enableInstancingVariants/doubleSidedGI+pad
        self.render_queue_off = o
        self.render_queue = i32()
        for _ in range(u32()):
            rstr(); rstr()  # stringTagMap
        for _ in range(u32()):
            rstr()  # disabledShaderPasses

        self.props_off = o
        self.prefix = raw[:o]

        self.texenvs: list[tuple[str, int, int, list[float], list[float]]] = []
        for _ in range(u32()):
            prop = rstr()
            fid, pid = struct.unpack_from(e + "iq", raw, o); o += 12
            sx, sy, ox, oy = struct.unpack_from(e + "4f", raw, o); o += 16
            self.texenvs.append((prop, fid, pid, [sx, sy], [ox, oy]))

        self.ints: list[tuple[str, int]] = []
        for _ in range(u32()):
            self.ints.append((rstr(), i32()))

        self.floats: list[tuple[str, float]] = []
        for _ in range(u32()):
            self.floats.append((rstr(), f32()))

        self.colors: list[tuple[str, list[float]]] = []
        for _ in range(u32()):
            prop = rstr()
            rgba = list(struct.unpack_from(e + "4f", raw, o)); o += 16
            self.colors.append((prop, rgba))

        self.tail = raw[o:]

    def to_dict(self, tex_names: dict[int, str] | None = None) -> dict[str, Any]:
        tex_d: dict[str, dict[str, Any]] = {}
        for prop, fid, pid, scl, off in self.texenvs:
            entry: dict[str, Any] = {"scale": scl, "offset": off, "file_id": fid, "path_id": pid}
            if fid == 0 and tex_names and pid in tex_names:
                entry["texture"] = tex_names[pid]
            tex_d[prop] = entry
        return {
            "name": self.name,
            "render_queue": self.render_queue,
            "colors": {k: v for k, v in self.colors},
            "floats": {k: v for k, v in self.floats},
            "ints": {k: v for k, v in self.ints},
            "textures": tex_d,
        }

    def patch_from_dict(self, data: dict[str, Any]) -> bytes:
        e = self.endian

        def wstr(s: str) -> bytes:
            b = s.encode("utf-8")
            return struct.pack(e + "I", len(b)) + b + b"\0" * (align(len(b), 4) - len(b))

        prefix = bytearray(self.prefix)
        if "render_queue" in data:
            struct.pack_into(e + "i", prefix, self.render_queue_off, int(data["render_queue"]))

        tex_edits = data.get("textures") or {}
        new_texenvs: list[tuple[str, int, int, list[float], list[float]]] = []
        for prop, fid, pid, scl, off in self.texenvs:
            ed = tex_edits.get(prop)
            if isinstance(ed, dict):
                fid = int(ed.get("file_id", fid))
                pid = int(ed.get("path_id", pid))
                scl = [float(x) for x in ed.get("scale", scl)[:2]]
                off = [float(x) for x in ed.get("offset", off)[:2]]
            new_texenvs.append((prop, fid, pid, scl, off))

        int_edits = data.get("ints") or {}
        new_ints = [(k, int(int_edits.get(k, v))) for k, v in self.ints]
        seen_i = {k for k, _ in new_ints}
        for k, v in int_edits.items():
            if k not in seen_i:
                new_ints.append((k, int(v)))

        flt_edits = data.get("floats") or {}
        new_floats = [(k, float(flt_edits.get(k, v))) for k, v in self.floats]
        seen_f = {k for k, _ in new_floats}
        for k, v in flt_edits.items():
            if k not in seen_f:
                new_floats.append((k, float(v)))

        col_edits = data.get("colors") or {}
        new_colors: list[tuple[str, list[float]]] = []
        for k, v in self.colors:
            cv = col_edits.get(k, v)
            new_colors.append((k, [float(x) for x in cv[:4]]))
        seen_c = {k for k, _ in new_colors}
        for k, v in col_edits.items():
            if k not in seen_c:
                new_colors.append((k, [float(x) for x in v[:4]]))

        out = bytearray(prefix)
        out += struct.pack(e + "I", len(new_texenvs))
        for prop, fid, pid, scl, off in new_texenvs:
            out += wstr(prop) + struct.pack(e + "iq4f", fid, pid, scl[0], scl[1], off[0], off[1])
        out += struct.pack(e + "I", len(new_ints))
        for k, v in new_ints:
            out += wstr(k) + struct.pack(e + "i", v)
        out += struct.pack(e + "I", len(new_floats))
        for k, v in new_floats:
            out += wstr(k) + struct.pack(e + "f", v)
        out += struct.pack(e + "I", len(new_colors))
        for k, v in new_colors:
            out += wstr(k) + struct.pack(e + "4f", v[0], v[1], v[2], v[3])
        out += self.tail
        return bytes(out)


def parse_material_texenvs(raw: bytes, e: str = "<") -> tuple[str, list[tuple[str, int, int]]]:
    mi = MaterialInfo(raw, e)
    return mi.name, [(prop, fid, pid) for prop, fid, pid, _, _ in mi.texenvs if pid != 0]
