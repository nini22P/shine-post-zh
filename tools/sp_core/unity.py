"""UnityFS Bundle, SerializedFile (format 22 / Unity 6000.0), Addressables v2 catalog, and CRC32 matching."""
from __future__ import annotations

from pathlib import Path
import struct
import sys
from typing import Any, Callable, cast
import zlib

import lz4.block as lz4  # type: ignore[import-untyped]


def lz4_decompress(data: bytes, uncompressed_size: int) -> bytes:
    return cast(bytes, lz4.decompress(data, uncompressed_size=uncompressed_size))


def lz4_compress(data: bytes | memoryview) -> bytes:
    return cast(bytes, lz4.compress(data, mode="high_compression", store_size=False))

SIG = b"UnityFS\0"
CATALOG_MAGIC = 0x0DE38942
CLASS_GAMEOBJECT = 1
CLASS_TRANSFORM = 4
CLASS_MATERIAL = 21
CLASS_MESHRENDERER = 23
CLASS_TEXTURE2D = 28
CLASS_MESHFILTER = 33
CLASS_MESH = 43
CLASS_TEXTASSET = 49
CLASS_SKINNEDMESHRENDERER = 137
CLASS_MONOBEHAVIOUR = 114
CLASS_MONOSCRIPT = 115
CLASS_ASSETBUNDLE = 142
FORGE_LEN = 16


class FormatError(Exception):
    pass


def align(n: int, a: int) -> int:
    return (n + a - 1) // a * a


def need_imaging() -> tuple[Any, Any]:
    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        sys.exit(f"error: Texture2D PNG support requires numpy and Pillow ({exc})")
    return np, Image


# =============================================================================
# Addressables v2 Binary Catalog Parser (catalog*.bin)
# =============================================================================
def parse_catalog_bin(path: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Parse Unity Addressables v2 catalog.bin -> ({container_hash: primary_key}, {bundle_filename: [primary_keys]})."""
    data = path.read_bytes()
    if len(data) < 32:
        return {}, {}
    magic, version, keys_off = struct.unpack_from("<3I", data, 0)
    if magic != CATALOG_MAGIC or version != 2:
        return {}, {}

    def read_u32_array(off: int) -> list[int]:
        if off == 0xFFFFFFFF:
            return []
        byte_len = struct.unpack_from("<I", data, off - 4)[0]
        return list(struct.unpack_from(f"<{byte_len // 4}I", data, off))

    def read_plain_str(off: int) -> str:
        if off == 0xFFFFFFFF:
            return ""
        is_utf16 = bool(off & 0x80000000)
        real_off = off & 0x3FFFFFFF
        byte_len = struct.unpack_from("<I", data, real_off - 4)[0]
        raw = data[real_off : real_off + byte_len]
        return raw.decode("utf-16-le" if is_utf16 else "utf-8", "replace")

    def read_string(off: int, sep: str = "/") -> str:
        if off == 0xFFFFFFFF:
            return ""
        if off & 0x40000000:
            parts: list[str] = []
            cur = off & 0x3FFFFFFF
            while cur != 0xFFFFFFFF:
                part_off, next_off = struct.unpack_from("<II", data, cur)
                parts.append(read_plain_str(part_off))
                cur = next_off
            return sep.join(reversed(parts))
        return read_plain_str(off)

    loc_cache: dict[int, tuple[str, str, list[int]]] = {}

    def read_loc(loc_off: int) -> tuple[str, str, list[int]]:
        if loc_off not in loc_cache:
            pk_off, iid_off, _, dep_off, _, _, _ = struct.unpack_from("<7I", data, loc_off)
            loc_cache[loc_off] = (read_string(pk_off, "/"), read_string(iid_off, "/"), read_u32_array(dep_off))
        return loc_cache[loc_off]

    arr = read_u32_array(keys_off)
    for i in range(0, len(arr), 2):
        for lo in read_u32_array(arr[i + 1]):
            read_loc(lo)

    container_map: dict[str, str] = {}
    bundle_keys: dict[str, list[str]] = {}
    for pk, iid, deps in loc_cache.values():
        if iid and not iid.endswith(".bundle"):
            if iid not in container_map and pk:
                container_map[iid] = pk
            for d in deps:
                if d in loc_cache:
                    b_iid = loc_cache[d][1]
                    if b_iid.endswith(".bundle"):
                        bname = b_iid.rsplit("/", 1)[-1]
                        if pk:
                            bundle_keys.setdefault(bname, []).append(pk)
    return container_map, bundle_keys


def load_all_catalogs(raw_dir: Path) -> tuple[dict[str, str], dict[str, str], int]:
    """Find and parse all Addressables v2 catalog*.bin under raw_dir."""
    cmap: dict[str, str] = {}
    bkeys: dict[str, set[str]] = {}
    n_cats = 0
    for p in sorted(raw_dir.rglob("*.bin")):
        try:
            with p.open("rb") as fh:
                head = fh.read(8)
            if len(head) == 8 and struct.unpack_from("<2I", head, 0) == (CATALOG_MAGIC, 2):
                cm, bk = parse_catalog_bin(p)
                cmap.update(cm)
                for bname, pks in bk.items():
                    bkeys.setdefault(bname, set()).update(pks)
                n_cats += 1
        except Exception:
            continue
    bmap = {bname: "|".join(sorted(pks)[:8]) for bname, pks in bkeys.items()}
    return cmap, bmap, n_cats


# =============================================================================
# UnityFS & SerializedFile (format 22 / Unity 6000.0.x)
# =============================================================================
class Bundle:
    """UnityFS v7/v8 container with lossless layout-preserving reassembly."""

    def __init__(self, data: bytes) -> None:
        if data[:8] != SIG:
            raise FormatError("not a UnityFS bundle")
        self.version: int = struct.unpack_from(">I", data, 8)[0]
        o = 12
        e = data.index(b"\0", o); self.player = data[o:e]; o = e + 1
        e = data.index(b"\0", o); self.engine = data[o:e]; o = e + 1
        self.total, csize, usize, self.flags = struct.unpack_from(">QIII", data, o); o += 20
        if self.total != len(data):
            raise FormatError(f"size field {self.total} != file length {len(data)}")
        if self.version >= 7:
            o = align(o, 16)
        if self.flags & 0x80:
            raise FormatError("trailing block info (flag 0x80) not supported")
        info = data[o : o + csize]; o += csize
        c = self.flags & 0x3F
        if c in (2, 3):
            info = lz4_decompress(info, usize)
        elif c != 0:
            raise FormatError(f"unsupported block info compression {c}")
        self.info_hash = info[:16]
        nb = struct.unpack_from(">I", info, 16)[0]
        p = 20
        self.blocks: list[list[int]] = []
        for _ in range(nb):
            self.blocks.append(list(struct.unpack_from(">IIH", info, p))); p += 10
        nn = struct.unpack_from(">I", info, p)[0]; p += 4
        self.nodes: list[tuple[int, int, int, bytes]] = []
        for _ in range(nn):
            off, sz, fl = struct.unpack_from(">qqI", info, p); p += 20
            e = info.index(b"\0", p)
            self.nodes.append((off, sz, fl, info[p:e])); p = e + 1
        if self.flags & 0x200:
            o = align(o, 16)
        stream = bytearray()
        for u, cs, bf in self.blocks:
            raw = data[o : o + cs]; o += cs
            k = bf & 0x3F
            if k in (2, 3):
                raw = lz4_decompress(raw, u)
            elif k != 0:
                raise FormatError(f"unsupported data block compression {k}")
            if len(raw) != u:
                raise FormatError("data block size mismatch")
            stream += raw
        self.stream = bytes(stream)
        self.trailer = data[o:]
        self.raw = data
        self.payloads: list[bytes] = [self.stream[off : off + sz] for off, sz, _, _ in self.nodes]

    @property
    def data_compression(self) -> int:
        return self.blocks[0][2] & 0x3F if self.blocks else 0

    def build_stream(self, payloads: list[bytes]) -> tuple[bytes, list[tuple[int, int, int, bytes]]]:
        old = self.stream
        order = sorted(range(len(self.nodes)), key=lambda i: self.nodes[i][0])
        new_nodes: list[tuple[int, int, int, bytes] | None] = [None] * len(self.nodes)
        out = bytearray()
        shift, prev_end, prev_resized = 0, 0, False
        for k, i in enumerate(order):
            off, sz, fl, path = self.nodes[i]
            pl = payloads[i]
            if off < prev_end:
                raise FormatError("overlapping bundle nodes")
            if k and prev_resized:
                shift = -(-(len(out) - off) // 16) * 16
            if off + shift < len(out):
                shift += -(-(len(out) - off - shift) // 16) * 16
            new_off = off + shift
            gap_old = old[prev_end:off]
            out += gap_old if new_off - len(out) == len(gap_old) else b"\0" * (new_off - len(out))
            new_nodes[i] = (new_off, len(pl), fl, path)
            out += pl
            prev_end, prev_resized = off + sz, len(pl) != sz
        tail = old[prev_end:]
        if shift == 0 and not prev_resized:
            out += tail
        else:
            n = 0 if not tail else (len(old) - len(out)) % 16
            out += tail if n == len(tail) else b"\0" * n
        return bytes(out), [n for n in new_nodes if n is not None]

    def assemble(
        self,
        payloads: list[bytes],
        forge: bytes | None = None,
        extra_trailer: bytes = b"",
        prebuilt: tuple[bytes, list[tuple[int, int, int, bytes]]] | None = None,
    ) -> tuple[bytes, bytes]:
        stream_b, nodes = prebuilt if prebuilt is not None else self.build_stream(payloads)
        stream = bytearray(stream_b)
        if forge is not None:
            stream += forge
        comp = self.data_compression
        flag0 = self.blocks[0][2] if self.blocks else 0
        blocks: list[tuple[int, int, int]] = []
        body = bytearray()
        if comp == 0:
            blocks.append((len(stream), len(stream), flag0)); body += stream
        else:
            chunk = 131072
            mv = memoryview(stream)
            for i in range(0, len(stream), chunk):
                part = mv[i : i + chunk]
                packed = lz4_compress(part)
                if len(packed) < len(part):
                    blocks.append((len(part), len(packed), flag0)); body += packed
                else:
                    blocks.append((len(part), len(part), flag0 & ~0x3F)); body += part
            mv.release()
        info = bytearray(self.info_hash)
        info += struct.pack(">I", len(blocks))
        for u, cs, bf in blocks:
            info += struct.pack(">IIH", u, cs, bf)
        info += struct.pack(">I", len(nodes))
        for off, sz, fl, path in nodes:
            info += struct.pack(">qqI", off, sz, fl) + path + b"\0"
        ic = self.flags & 0x3F
        cinfo = lz4_compress(bytes(info)) if ic in (2, 3) else bytes(info)
        head = SIG + struct.pack(">I", self.version) + self.player + b"\0" + self.engine + b"\0"
        out = bytearray(head)
        size_pos = len(out)
        out += struct.pack(">QIII", 0, len(cinfo), len(info), self.flags)
        if self.version >= 7:
            out += b"\0" * (align(len(out), 16) - len(out))
        out += cinfo
        if self.flags & 0x200:
            out += b"\0" * (align(len(out), 16) - len(out))
        out += body + self.trailer + extra_trailer
        struct.pack_into(">Q", out, size_pos, len(out))
        return bytes(out), bytes(stream)


class Serialized:
    """Unity SerializedFile format 22 parser and lossless object replacer."""

    def __init__(self, d: bytes, strict: bool = True) -> None:
        self.d = bytes(d)
        ver = struct.unpack_from(">I", self.d, 8)[0]
        if ver != 22:
            raise FormatError(f"serialized file format {ver} (only 22 supported)")
        self.endian = ">" if self.d[16] else "<"
        self.file_size = struct.unpack_from(">Q", self.d, 24)[0]
        self.data_offset = struct.unpack_from(">Q", self.d, 32)[0]
        e = self.endian
        o = 48
        end = self.d.index(b"\0", o); self.unity_version = self.d[o:end].decode("utf-8", "replace"); o = end + 1
        self.target = struct.unpack_from(e + "i", self.d, o)[0]; o += 4
        tt = self.d[o]; o += 1
        ntypes = struct.unpack_from(e + "i", self.d, o)[0]; o += 4
        classes: list[int] = []
        for _ in range(ntypes):
            cid = struct.unpack_from(e + "i", self.d, o)[0]; o += 4
            o += 3
            if cid == 114:
                o += 16
            o += 16
            if tt:
                nc, sb = struct.unpack_from(e + "ii", self.d, o); o += 8
                o += 32 * nc + sb
                dc = struct.unpack_from(e + "i", self.d, o)[0]; o += 4 + 4 * dc
            classes.append(cid)
        cnt = struct.unpack_from(e + "i", self.d, o)[0]; o += 4
        self.objects: list[dict[str, int]] = []
        self.path_to_idx: dict[int, int] = {}
        for idx in range(cnt):
            o = align(o, 4)
            pid, start, size, tid = struct.unpack_from(e + "qqIi", self.d, o)
            self.objects.append({"entry": o, "path_id": pid, "start": start, "size": size, "class_id": classes[tid]})
            self.path_to_idx[pid] = idx
            o += 24
        self.externals: list[str] = []
        try:
            scnt = struct.unpack_from(e + "i", self.d, o)[0]; o += 4
            for _ in range(scnt):
                o = align(o + 4, 4) + 8
            ecnt = struct.unpack_from(e + "i", self.d, o)[0]; o += 4
            for _ in range(ecnt):
                o = self.d.index(b"\0", o) + 1 + 20
                ep_end = self.d.index(b"\0", o)
                self.externals.append(self.d[o:ep_end].decode("utf-8", "replace"))
                o = ep_end + 1
        except Exception:
            pass
        self._end = self.data_offset + max((x["start"] + x["size"] for x in self.objects), default=0)
        self.tail = b""
        if strict:
            if self._end > self.file_size or self._end > len(self.d):
                raise FormatError("unexpected serialized file size layout")
            self.tail = self.d[self._end :]

    def raw(self, idx: int) -> bytes:
        o = self.objects[idx]
        a = self.data_offset + o["start"]
        return self.d[a : a + o["size"]]

    def with_objects(self, new_raws: dict[int, bytes]) -> bytes:
        e = self.endian
        order = sorted(range(len(self.objects)), key=lambda i: self.objects[i]["start"])
        meta = bytearray(self.d[: self.data_offset])
        data = bytearray()
        shift, prev_end, prev_changed = 0, 0, False
        for i in order:
            o = self.objects[i]
            if prev_changed:
                shift = -(-(prev_end - o["start"]) // 16) * 16
            elif o["start"] + shift < prev_end:
                shift += -(-(prev_end - o["start"] - shift) // 16) * 16
            if o["start"] + shift < 0:
                shift = -o["start"]
            raw = new_raws.get(i)
            changed = raw is not None
            if raw is None:
                raw = self.raw(i)
            start = o["start"] + shift
            if start < len(data):
                raise FormatError("object layout overlap")
            data += b"\0" * (start - len(data))
            data += raw
            struct.pack_into(e + "q", meta, o["entry"] + 8, start)
            struct.pack_into(e + "I", meta, o["entry"] + 16, len(raw))
            prev_end, prev_changed = start + len(raw), changed and len(raw) != o["size"]
        struct.pack_into(">Q", meta, 24, self.file_size + len(data) - (self._end - self.data_offset))
        return bytes(meta) + bytes(data) + self.tail


def _solve_crc32(crc_of: Callable[[bytes], int], want: int, nbytes: int = 4) -> bytes:
    base = crc_of(bytes(nbytes))
    cols: list[int] = []
    for bit in range(nbytes * 8):
        fb = bytearray(nbytes); fb[bit // 8] = 1 << (bit % 8)
        cols.append(crc_of(bytes(fb)) ^ base)
    basis: list[tuple[int, int]] = []
    for i, c in enumerate(cols):
        m = 1 << i
        for v, vm in basis:
            if c ^ v < c:
                c ^= v; m ^= vm
        if c:
            basis.append((c, m)); basis.sort(key=lambda t: -t[0])
    t, comb = want ^ base, 0
    for v, vm in basis:
        if t ^ v < t:
            t ^= v; comb ^= vm
    if t:
        raise FormatError("CRC-32 cannot be matched")
    fb = bytearray(nbytes)
    for i in range(nbytes * 8):
        if comb >> i & 1:
            fb[i // 8] |= 1 << (i % 8)
    if crc_of(bytes(fb)) != want:
        raise FormatError("CRC-32 self-check failed")
    return bytes(fb)


def match_crc(
    bundle: Bundle,
    payloads: list[bytes],
    orig_bytes: bytes,
    modes: tuple[str, ...],
) -> tuple[bytes | None, bytes | None, bytes | None]:
    forge = extra = pre_assembled = None
    prebuilt = bundle.build_stream(payloads) if modes else None
    if "data" in modes:
        assert prebuilt is not None
        want_data = zlib.crc32(bundle.stream)
        stream_b, _ = prebuilt
        base_crc = zlib.crc32(stream_b)
        def crc_stream(fb: bytes) -> int:
            pad = bytearray(FORGE_LEN); pad[:4] = fb
            return zlib.crc32(pad, base_crc)
        pad = bytearray(FORGE_LEN); pad[:4] = _solve_crc32(crc_stream, want_data)
        forge = bytes(pad)
    if "file" in modes:
        want_file = zlib.crc32(orig_bytes)
        base_out = bundle.assemble(payloads, forge, b"\0\0\0\0", prebuilt=prebuilt)[0]
        prefix = base_out[:-4]
        prefix_crc = zlib.crc32(prefix)
        extra = _solve_crc32(lambda fb: zlib.crc32(fb, prefix_crc), want_file)
        pre_assembled = prefix + extra
    return forge, extra, pre_assembled


# =============================================================================
# Unity Object Parsers: TextAsset (49), AssetBundle (142), Texture2D (28)
# =============================================================================
def parse_textasset(raw: bytes, endian: str = "<") -> tuple[str, bytes, int, bytes]:
    n = struct.unpack_from(endian + "I", raw, 0)[0]
    name = raw[4 : 4 + n].decode("utf-8", "replace")
    off = align(4 + n, 4)
    m = struct.unpack_from(endian + "I", raw, off)[0]
    script = raw[off + 4 : off + 4 + m]
    tail = raw[align(off + 4 + m, 4) :]
    return name, script, off, tail


def replace_textasset_script(raw: bytes, new_script: bytes, endian: str = "<") -> bytes:
    _, _, off, tail = parse_textasset(raw, endian)
    return raw[:off] + struct.pack(endian + "I", len(new_script)) + new_script + b"\0" * (align(len(new_script), 4) - len(new_script)) + tail


def parse_assetbundle_container(raw: bytes, endian: str = "<") -> dict[int, str]:
    """Extract {path_id: container_path} from AssetBundle (class 142) m_Container."""
    out: dict[int, str] = {}
    try:
        o = 0
        n = struct.unpack_from(endian + "I", raw, o)[0]; o = align(4 + n, 4)
        npre = struct.unpack_from(endian + "i", raw, o)[0]; o += 4 + npre * 12
        ncnt = struct.unpack_from(endian + "i", raw, o)[0]; o += 4
        for _ in range(ncnt):
            slen = struct.unpack_from(endian + "I", raw, o)[0]
            path = raw[o + 4 : o + 4 + slen].decode("utf-8", "replace")
            o = align(o + 4 + slen, 4)
            _, _, file_id, path_id = struct.unpack_from(endian + "iiiq", raw, o)
            o += 20
            if file_id == 0 and path_id not in out:
                out[path_id] = path
    except Exception:
        pass
    return out
