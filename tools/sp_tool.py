#!/usr/bin/env python3
"""
sp_tool.py - Shine Post: Be Your IDOL! translation toolchain.

1. export       --raw <game_dir> --index <index.sqlite> --type <text|tex|mesh|mat|all> -o <out_dir> [--filter NAME]
2. import       --raw <game_dir> --index <index.sqlite> -i <path1> [path2 ...] -o <out_dir>

"""
from __future__ import annotations

import argparse
import collections
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import threading
import time
from typing import Callable
import zlib

import lz4.block as lz4
import texture2ddecoder
from astc_encoder import ASTCConfig, ASTCContext, ASTCImage, ASTCProfile, ASTCSwizzle, ASTCType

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

# MESG control codes
MESG_HEADER_LEN = 0x28
MESG_CTRL_LEN = {0x01: 4, 0x02: 0, 0x03: 2, 0x04: 0, 0x0F: 2, 0x10: 0, 0x11: 2}
MESG_TOKEN_RE = re.compile(r"\{\{(?:[0-9A-F]{2}(?::[0-9A-F]+)?|RAW:[0-9A-F]{2})\}\}")
MESG_LOCK_RE = re.compile(r"\{\{[^{}\n]*\}\}|\$\[[^\]\n]*\]|\$\([^)\n]*\)|</?[A-Za-z]+(?:=[^<>\s\n]*)?(?:\s+[A-Za-z0-9_-]+=[^<>\s\n]*)*>")
MESG_SPECIAL_RE = re.compile(rb"[\x00-\x08\x0b-\x1f\xff]")
_TLS = threading.local()


class FormatError(Exception):
    pass


def _align(n: int, a: int) -> int:
    return (n + a - 1) // a * a



def _need_imaging():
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
            o = _align(o, 16)
        if self.flags & 0x80:
            raise FormatError("trailing block info (flag 0x80) not supported")
        info = data[o : o + csize]; o += csize
        c = self.flags & 0x3F
        if c in (2, 3):
            info = lz4.decompress(info, uncompressed_size=usize)
        elif c != 0:
            raise FormatError(f"unsupported block info compression {c}")
        self.info_hash = info[:16]
        nb = struct.unpack_from(">I", info, 16)[0]
        p = 20
        self.blocks: list[list[int]] = []
        for _ in range(nb):
            self.blocks.append(list(struct.unpack_from(">IIH", info, p))); p += 10
        nn = struct.unpack_from(">I", info, p)[0]; p += 4
        self.nodes: list[list] = []
        for _ in range(nn):
            off, sz, fl = struct.unpack_from(">qqI", info, p); p += 20
            e = info.index(b"\0", p)
            self.nodes.append([off, sz, fl, info[p:e]]); p = e + 1
        if self.flags & 0x200:
            o = _align(o, 16)
        stream = bytearray()
        for u, cs, bf in self.blocks:
            raw = data[o : o + cs]; o += cs
            k = bf & 0x3F
            if k in (2, 3):
                raw = lz4.decompress(raw, uncompressed_size=u)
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
                packed = lz4.compress(part, mode="default", store_size=False)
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
        cinfo = lz4.compress(bytes(info), mode="default", store_size=False) if ic in (2, 3) else bytes(info)
        head = SIG + struct.pack(">I", self.version) + self.player + b"\0" + self.engine + b"\0"
        out = bytearray(head)
        size_pos = len(out)
        out += struct.pack(">QIII", 0, len(cinfo), len(info), self.flags)
        if self.version >= 7:
            out += b"\0" * (_align(len(out), 16) - len(out))
        out += cinfo
        if self.flags & 0x200:
            out += b"\0" * (_align(len(out), 16) - len(out))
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
        self.objects: list[dict] = []
        self.path_to_idx: dict[int, int] = {}
        for idx in range(cnt):
            o = _align(o, 4)
            pid, start, size, tid = struct.unpack_from(e + "qqIi", self.d, o)
            self.objects.append({"entry": o, "path_id": pid, "start": start, "size": size, "class_id": classes[tid]})
            self.path_to_idx[pid] = idx
            o += 24
        self.externals: list[str] = []
        try:
            scnt = struct.unpack_from(e + "i", self.d, o)[0]; o += 4
            for _ in range(scnt):
                o = _align(o + 4, 4) + 8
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


def _solve_crc32(crc_of, want: int, nbytes: int = 4) -> bytes:
    base = crc_of(bytes(nbytes))
    cols = []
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
    off = _align(4 + n, 4)
    m = struct.unpack_from(endian + "I", raw, off)[0]
    script = raw[off + 4 : off + 4 + m]
    tail = raw[_align(off + 4 + m, 4) :]
    return name, script, off, tail


def replace_textasset_script(raw: bytes, new_script: bytes, endian: str = "<") -> bytes:
    _, _, off, tail = parse_textasset(raw, endian)
    return raw[:off] + struct.pack(endian + "I", len(new_script)) + new_script + b"\0" * (_align(len(new_script), 4) - len(new_script)) + tail


def parse_assetbundle_container(raw: bytes, endian: str = "<") -> dict[int, str]:
    """Extract {path_id: container_path} from AssetBundle (class 142) m_Container."""
    out: dict[int, str] = {}
    try:
        o = 0
        n = struct.unpack_from(endian + "I", raw, o)[0]; o = _align(4 + n, 4)
        npre = struct.unpack_from(endian + "i", raw, o)[0]; o += 4 + npre * 12
        ncnt = struct.unpack_from(endian + "i", raw, o)[0]; o += 4
        for _ in range(ncnt):
            slen = struct.unpack_from(endian + "I", raw, o)[0]
            path = raw[o + 4 : o + 4 + slen].decode("utf-8", "replace")
            o = _align(o + 4 + slen, 4)
            _, _, file_id, path_id = struct.unpack_from(endian + "iiiq", raw, o)
            o += 20
            if file_id == 0 and path_id not in out:
                out[path_id] = path
    except Exception:
        pass
    return out


class Texture2DInfo:
    """Parsed Unity 6000.0 Texture2D (class 28) with exact offsets for lossless patching."""

    def __init__(self, raw: bytes, endian: str = "<") -> None:
        self.raw = raw
        self.endian = endian
        nlen = struct.unpack_from(endian + "I", raw, 0)[0]
        self.name = raw[4 : 4 + nlen].decode("utf-8", "replace")
        p = _align(4 + nlen, 4)
        self.body_start = p
        self.width, self.height, self.complete_size, self.mips_stripped, self.tex_format, self.mip_count = (
            struct.unpack_from(endian + "6I", raw, p + 4)
        )
        self.is_readable = raw[p + 0x1C]
        self.is_preprocessed = raw[p + 0x1D]
        q = p + 0x20
        mlen = struct.unpack_from(endian + "I", raw, q)[0]
        q = _align(q + 4 + mlen, 4)
        q += 48
        self.platform_blob_off = q
        blen = struct.unpack_from(endian + "I", raw, q)[0]
        self.platform_blob = raw[q + 4 : q + 4 + blen]
        q = _align(q + 4 + blen, 4)
        self.image_data_off = q
        ilen = struct.unpack_from(endian + "I", raw, q)[0]
        self.image_data = raw[q + 4 : q + 4 + ilen]
        q = _align(q + 4 + ilen, 4)
        self.stream_data_off = q
        if q + 16 <= len(raw):
            self.stream_offset, self.stream_size, sp_len = struct.unpack_from(endian + "QII", raw, q)
            self.stream_path = raw[q + 16 : q + 16 + sp_len].decode("utf-8", "replace")
            self.tail = raw[_align(q + 16 + sp_len, 4) :]
        else:
            self.stream_offset, self.stream_size, self.stream_path, self.tail = 0, 0, "", b""

    @property
    def gobs_per_block(self) -> int:
        if len(self.platform_blob) >= 12:
            log2_g = struct.unpack_from("<I", self.platform_blob, 8)[0]
            if 0 <= log2_g <= 5:
                return 1 << log2_g
        return 0


def _ampere_maps(np):
    gx = np.array([((v >> 3) & 2) | ((v >> 2) & 1) for v in range(32)], dtype=np.intp)
    gy = np.array([((v >> 1) & 4) | (v & 3) for v in range(32)], dtype=np.intp)
    return gx, gy


def choose_gobs_per_block(height: int) -> int:
    for g in (1, 2, 4, 8, 16):
        if height <= 8 * g:
            return g
    return 16


def swizzle_ampere_2d(linear_2d, gobs_per_block: int) -> bytes:
    np, _ = _need_imaging()
    gx, gy = _ampere_maps(np)
    h, wb = linear_2d.shape
    block_rows = h // (8 * gobs_per_block)
    gob_cols = wb // 64
    tiled = linear_2d.reshape(block_rows, gobs_per_block, 8, gob_cols, 4, 16).transpose(0, 3, 1, 2, 4, 5)
    return np.ascontiguousarray(tiled[:, :, :, gy, gx, :]).tobytes()


def deswizzle_ampere_2d(data: bytes, h: int, wb: int, gobs_per_block: int):
    np, _ = _need_imaging()
    gx, gy = _ampere_maps(np)
    block_rows = h // (8 * gobs_per_block)
    gob_cols = wb // 64
    need = block_rows * gob_cols * gobs_per_block * 512
    src = np.frombuffer(data[:need], dtype=np.uint8).reshape(block_rows, gob_cols, gobs_per_block, 32, 16)
    tiled = np.empty((block_rows, gob_cols, gobs_per_block, 8, 4, 16), dtype=np.uint8)
    tiled[:, :, :, gy, gx, :] = src
    return tiled.transpose(0, 2, 3, 1, 4, 5).reshape(h, wb)


def build_ampere_platform_blob(total_size: int, gobs_per_block: int) -> bytes:
    log2_g = gobs_per_block.bit_length() - 1
    blob = bytearray(92)
    struct.pack_into("<IIII", blob, 0, 2, 0x33, log2_g, 0x000100C9)
    struct.pack_into("<II", blob, 84, total_size, total_size)
    return bytes(blob)


def _decode_dxt_color_blocks(np, blocks, has_punchthrough: bool):
    """Vectorized DXT1/BC1 color block decoder. blocks: (bh, bw, 8) uint8 -> (bh, bw, 4, 4, 4) uint8."""
    c0 = blocks[..., 0].astype(np.uint16) | (blocks[..., 1].astype(np.uint16) << 8)
    c1 = blocks[..., 2].astype(np.uint16) | (blocks[..., 3].astype(np.uint16) << 8)

    r0 = (((c0 >> 11) & 0x1F) * 255 + 15) // 31
    g0 = (((c0 >> 5) & 0x3F) * 255 + 31) // 63
    b0 = ((c0 & 0x1F) * 255 + 15) // 31
    r1 = (((c1 >> 11) & 0x1F) * 255 + 15) // 31
    g1 = (((c1 >> 5) & 0x3F) * 255 + 31) // 63
    b1 = ((c1 & 0x1F) * 255 + 15) // 31

    gt = (c0 > c1) if has_punchthrough else np.ones_like(c0, dtype=bool)
    r2 = np.where(gt, (2 * r0 + r1 + 1) // 3, (r0 + r1) // 2)
    g2 = np.where(gt, (2 * g0 + g1 + 1) // 3, (g0 + g1) // 2)
    b2 = np.where(gt, (2 * b0 + b1 + 1) // 3, (b0 + b1) // 2)
    r3 = np.where(gt, (r0 + 2 * r1 + 1) // 3, 0)
    g3 = np.where(gt, (g0 + 2 * g1 + 1) // 3, 0)
    b3 = np.where(gt, (b0 + 2 * b1 + 1) // 3, 0)
    a3 = np.where(gt, 255, 0)
    a255 = np.full_like(r0, 255)

    pal = np.stack([
        np.stack([r0, g0, b0, a255], axis=-1),
        np.stack([r1, g1, b1, a255], axis=-1),
        np.stack([r2, g2, b2, a255], axis=-1),
        np.stack([r3, g3, b3, a3], axis=-1),
    ], axis=-2).astype(np.uint8)  # (bh, bw, 4, 4)

    bits = (
        blocks[..., 4].astype(np.uint32)
        | (blocks[..., 5].astype(np.uint32) << 8)
        | (blocks[..., 6].astype(np.uint32) << 16)
        | (blocks[..., 7].astype(np.uint32) << 24)
    )
    shifts = np.arange(0, 32, 2, dtype=np.uint32)
    idx = ((bits[..., None] >> shifts) & 3).astype(np.intp)  # (bh, bw, 16)
    out = np.take_along_axis(pal, idx[..., None], axis=-2)  # (bh, bw, 16, 4)
    return out.reshape(blocks.shape[0], blocks.shape[1], 4, 4, 4)


def _decode_dxt5_alpha_blocks(np, blocks):
    """Vectorized DXT5/BC3 alpha block decoder. blocks: (bh, bw, 8) uint8 -> (bh, bw, 4, 4) uint8."""
    a0 = blocks[..., 0].astype(np.uint16)
    a1 = blocks[..., 1].astype(np.uint16)
    gt = a0 > a1

    pal = np.empty((*a0.shape, 8), dtype=np.uint16)
    pal[..., 0] = a0
    pal[..., 1] = a1
    pal[..., 2] = np.where(gt, (6 * a0 + 1 * a1 + 3) // 7, (4 * a0 + 1 * a1 + 2) // 5)
    pal[..., 3] = np.where(gt, (5 * a0 + 2 * a1 + 3) // 7, (3 * a0 + 2 * a1 + 2) // 5)
    pal[..., 4] = np.where(gt, (4 * a0 + 3 * a1 + 3) // 7, (2 * a0 + 3 * a1 + 2) // 5)
    pal[..., 5] = np.where(gt, (3 * a0 + 4 * a1 + 3) // 7, (1 * a0 + 4 * a1 + 2) // 5)
    pal[..., 6] = np.where(gt, (2 * a0 + 5 * a1 + 3) // 7, 0)
    pal[..., 7] = np.where(gt, (1 * a0 + 6 * a1 + 3) // 7, 255)

    bits = (
        blocks[..., 2].astype(np.uint64)
        | (blocks[..., 3].astype(np.uint64) << 8)
        | (blocks[..., 4].astype(np.uint64) << 16)
        | (blocks[..., 5].astype(np.uint64) << 24)
        | (blocks[..., 6].astype(np.uint64) << 32)
        | (blocks[..., 7].astype(np.uint64) << 40)
    )
    shifts = np.arange(0, 48, 3, dtype=np.uint64)
    idx = ((bits[..., None] >> shifts) & 7).astype(np.intp)
    out = np.take_along_axis(pal, idx, axis=-1).astype(np.uint8)
    return out.reshape(blocks.shape[0], blocks.shape[1], 4, 4)


_ASTC_BLOCK_DIMS = {
    48: (4, 4), 49: (5, 5), 50: (6, 6), 51: (8, 8), 52: (10, 10), 53: (12, 12),
    54: (4, 4), 55: (5, 5), 56: (6, 6), 57: (8, 8), 58: (10, 10), 59: (12, 12),
}


def _deswizzle_or_linear(np, raw_pixels: bytes, rows: int, row_bytes: int, gobs_per_block: int):
    if gobs_per_block > 0:
        h_pad = _align(rows, 8 * gobs_per_block)
        wb_pad = _align(row_bytes, 64)
        return deswizzle_ampere_2d(raw_pixels, h_pad, wb_pad, gobs_per_block)[:rows, :row_bytes]
    return np.frombuffer(raw_pixels[: rows * row_bytes], dtype=np.uint8).reshape(rows, row_bytes)


def decode_texture2d_to_image(info: Texture2DInfo, raw_pixels: bytes):
    np, Image = _need_imaging()
    w, h = info.width, info.height
    fmt = info.tex_format
    g = info.gobs_per_block

    if fmt in (28, 29):  # DXT1Crunched (28), DXT5Crunched (29)
        raw_pixels = texture2ddecoder.unpack_unity_crunch(raw_pixels)
        fmt = 10 if fmt == 28 else 12
        g = 0

    if fmt in (10, 12, 26, 27):  # DXT1 (10), DXT5 (12), BC4 (26), BC5 (27)
        bpb = 8 if fmt in (10, 26) else 16
        bw = max(1, (w + 3) // 4)
        bh = max(1, (h + 3) // 4)
        lin = _deswizzle_or_linear(np, raw_pixels, bh, bw * bpb, g)
        blocks = lin.reshape(bh, bw, bpb)
        if fmt == 10:
            rgba = _decode_dxt_color_blocks(np, blocks, has_punchthrough=True)
        elif fmt == 12:
            rgba = _decode_dxt_color_blocks(np, blocks[..., 8:16], has_punchthrough=False)
            rgba[..., 3] = _decode_dxt5_alpha_blocks(np, blocks[..., 0:8])
        elif fmt == 26:  # BC4: single channel
            r = _decode_dxt5_alpha_blocks(np, blocks)
            img_arr = r.transpose(0, 2, 1, 3).reshape(bh * 4, bw * 4)[:h, :w]
            return Image.fromarray(img_arr[::-1, :], mode="L")
        else:  # BC5 (27): two BC4 blocks -> R, G; reconstruct B normal
            r = _decode_dxt5_alpha_blocks(np, blocks[..., 0:8])
            gr = _decode_dxt5_alpha_blocks(np, blocks[..., 8:16])
            nx = r.astype(np.float32) * (2.0 / 255.0) - 1.0
            ny = gr.astype(np.float32) * (2.0 / 255.0) - 1.0
            nz = np.sqrt(np.clip(1.0 - nx * nx - ny * ny, 0.0, 1.0))
            b_ch = np.clip((nz * 0.5 + 0.5) * 255.0 + 0.5, 0, 255).astype(np.uint8)
            a_ch = np.full_like(r, 255)
            rgba = np.stack([r, gr, b_ch, a_ch], axis=-1)
        img_arr = rgba.transpose(0, 2, 1, 3, 4).reshape(bh * 4, bw * 4, 4)[:h, :w, :]
        return Image.fromarray(img_arr[::-1, :, :], mode="RGBA")

    if fmt in _ASTC_BLOCK_DIMS or fmt in (24, 25):  # ASTC / BC6H (24) / BC7 (25)
        if fmt in _ASTC_BLOCK_DIMS:
            bx, by = _ASTC_BLOCK_DIMS[fmt]
            bw = max(1, (w + bx - 1) // bx)
            bh = max(1, (h + by - 1) // by)
            lin = np.ascontiguousarray(_deswizzle_or_linear(np, raw_pixels, bh, bw * 16, g))
            bgra = texture2ddecoder.decode_astc(lin.tobytes(), w, h, bx, by)
        else:
            bw = max(1, (w + 3) // 4)
            bh = max(1, (h + 3) // 4)
            lin = np.ascontiguousarray(_deswizzle_or_linear(np, raw_pixels, bh, bw * 16, g))
            bgra = texture2ddecoder.decode_bc6(lin.tobytes(), w, h) if fmt == 24 else texture2ddecoder.decode_bc7(lin.tobytes(), w, h)
        arr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)[::-1, :, [2, 1, 0, 3]]
        return Image.fromarray(arr, mode="RGBA")

    if fmt == 17:  # RGBAHalf (4 x float16 = 8 bytes/pixel)
        lin = np.ascontiguousarray(_deswizzle_or_linear(np, raw_pixels, h, w * 8, g))
        f16 = lin.view("<f2").reshape(h, w, 4).astype(np.float32)
        rgba = np.clip(f16 * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        return Image.fromarray(rgba[::-1, :, :], mode="RGBA")

    if fmt == 62:  # RG16 (2 x uint8 = 2 bytes/pixel)
        lin = np.ascontiguousarray(_deswizzle_or_linear(np, raw_pixels, h, w * 2, g)).reshape(h, w, 2)
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[..., 0:2] = lin
        rgba[..., 3] = 255
        return Image.fromarray(rgba[::-1, :, :], mode="RGBA")

    bpp_map = {1: 1, 3: 3, 4: 4, 63: 1}  # Alpha8=1, RGB24=3, RGBA32=4, R8=63
    if fmt not in bpp_map:
        raise FormatError(
            f"unsupported TextureFormat {fmt} for direct PNG export "
            "(supported: Alpha8=1, RGB24=3, RGBA32=4, DXT1=10, DXT5=12, RGBAHalf=17, BC6H=24, BC7=25, BC4=26, BC5=27, DXT1/5Crunched=28/29, ASTC=48-59, RG16=62, R8=63)"
        )
    bpp = 4 if (fmt == 3 and g > 0) else bpp_map[fmt]
    lin = _deswizzle_or_linear(np, raw_pixels, h, w * bpp, g)
    if bpp == 1:
        return Image.fromarray(lin[::-1, :], mode="L")
    arr = lin.reshape(h, w, bpp)[::-1, :, :]
    if fmt == 3 and bpp == 4:  # Switch 2 Ampere-swizzled RGB24 is stored as 4 bpp RGBX
        return Image.fromarray(arr[:, :, :3], mode="RGB")
    return Image.fromarray(arr, mode="RGB" if bpp == 3 else "RGBA")


def _pad_to_blocks(np, arr, bx: int, by: int):
    h, w = arr.shape[:2]
    bw = max(1, (w + bx - 1) // bx)
    bh = max(1, (h + by - 1) // by)
    pad_h = bh * by - h
    pad_w = bw * bx - w
    if pad_h or pad_w:
        pad_spec = ((0, pad_h), (0, pad_w)) + ((0, 0),) * (arr.ndim - 2)
        arr = np.pad(arr, pad_spec, mode="edge")
    return arr, bw, bh


def _encode_bc4_blocks(np, vals):
    """Vectorized BC4/DXT5-alpha encoder. vals: (bh, bw, 4, 4) uint8 -> (bh, bw, 8) uint8."""
    bh, bw = vals.shape[:2]
    v = vals.reshape(-1, 16).astype(np.int32)
    a0 = v.max(axis=1)
    a1 = v.min(axis=1)

    pal = np.empty((v.shape[0], 8), dtype=np.int32)
    pal[:, 0] = a0
    pal[:, 1] = a1
    pal[:, 2] = (6 * a0 + 1 * a1 + 3) // 7
    pal[:, 3] = (5 * a0 + 2 * a1 + 3) // 7
    pal[:, 4] = (4 * a0 + 3 * a1 + 3) // 7
    pal[:, 5] = (3 * a0 + 4 * a1 + 3) // 7
    pal[:, 6] = (2 * a0 + 5 * a1 + 3) // 7
    pal[:, 7] = (1 * a0 + 6 * a1 + 3) // 7

    idx = np.argmin(np.abs(v[:, :, None] - pal[:, None, :]), axis=2).astype(np.uint64)
    idx[a0 == a1] = 0
    shifts = np.arange(0, 48, 3, dtype=np.uint64)
    bits = np.sum(idx << shifts[None, :], axis=1)

    out = np.empty((v.shape[0], 8), dtype=np.uint8)
    out[:, 0] = a0.astype(np.uint8)
    out[:, 1] = a1.astype(np.uint8)
    for k in range(6):
        out[:, 2 + k] = ((bits >> (8 * k)) & 0xFF).astype(np.uint8)
    return out.reshape(bh, bw, 8)


def _encode_bc1_blocks(np, rgba_blocks, allow_punchthrough: bool):
    """Vectorized BC1/DXT1 color block encoder. rgba_blocks: (bh, bw, 4, 4, 4) uint8 -> (bh, bw, 8) uint8."""
    bh, bw = rgba_blocks.shape[:2]
    flat = rgba_blocks.reshape(-1, 16, 4)
    n = flat.shape[0]
    rgb_i = flat[..., :3].astype(np.int32)
    rgb = flat[..., :3].astype(np.float32)
    alpha = flat[..., 3]

    if allow_punchthrough:
        trans = alpha < 128
        has_trans = trans.any(axis=1)
        op_f = (~trans).astype(np.float32)
        cnt = np.maximum(op_f.sum(axis=1, keepdims=True), 1.0)
        mu = (rgb * op_f[:, :, None]).sum(axis=1, keepdims=True) / cnt[:, :, None]
        d = (rgb - mu) * op_f[:, :, None]
    else:
        trans = np.zeros((n, 16), dtype=bool)
        has_trans = np.zeros(n, dtype=bool)
        mu = rgb.mean(axis=1, keepdims=True)
        d = rgb - mu

    # Principal axis via 4-step power iteration on 3x3 covariance
    cov = np.einsum("npi,npj->nij", d, d)
    axis = rgb.max(axis=1) - rgb.min(axis=1)
    norm = np.linalg.norm(axis, axis=1, keepdims=True)
    axis = np.where(norm > 1e-5, axis / np.maximum(norm, 1e-5), np.array([0.57735, 0.57735, 0.57735], dtype=np.float32))
    for _ in range(4):
        nxt = np.einsum("nij,nj->ni", cov, axis)
        nn = np.linalg.norm(nxt, axis=1, keepdims=True)
        axis = np.where(nn > 1e-5, nxt / np.maximum(nn, 1e-5), axis)

    proj = np.einsum("npi,ni->np", d, axis)
    if allow_punchthrough:
        proj_max = np.where(trans, -1e9, proj)
        proj_min = np.where(trans, 1e9, proj)
        i_max = np.argmax(proj_max, axis=1)
        i_min = np.argmin(proj_min, axis=1)
    else:
        i_max = np.argmax(proj, axis=1)
        i_min = np.argmin(proj, axis=1)

    ar = np.arange(n)
    end0 = rgb_i[ar, i_max]  # (n, 3)
    end1 = rgb_i[ar, i_min]  # (n, 3)

    def _to565(c):
        r5 = np.clip((c[:, 0] * 31 + 127) // 255, 0, 31)
        g6 = np.clip((c[:, 1] * 63 + 127) // 255, 0, 63)
        b5 = np.clip((c[:, 2] * 31 + 127) // 255, 0, 31)
        return (r5 << 11) | (g6 << 5) | b5

    c0 = _to565(end0)
    c1 = _to565(end1)

    # Order endpoints: opaque -> c0 >= c1 (4-color); punchthrough -> c0 <= c1 (3-color + transparent)
    need_swap = np.where(has_trans, c0 > c1, c0 < c1)
    c0_new = np.where(need_swap, c1, c0)
    c1_new = np.where(need_swap, c0, c1)
    c0, c1 = c0_new, c1_new

    def _from565(c):
        r = (((c >> 11) & 0x1F) * 255 + 15) // 31
        g = (((c >> 5) & 0x3F) * 255 + 31) // 63
        b = ((c & 0x1F) * 255 + 15) // 31
        return np.stack([r, g, b], axis=-1)

    p0 = _from565(c0)
    p1 = _from565(c1)
    gt = (~has_trans) & (c0 > c1) if allow_punchthrough else np.ones(n, dtype=bool)
    p2 = np.where(gt[:, None], (2 * p0 + p1 + 1) // 3, (p0 + p1) // 2)
    p3 = np.where(gt[:, None], (p0 + 2 * p1 + 1) // 3, p0)
    pal = np.stack([p0, p1, p2, p3], axis=1)  # (n, 4, 3)

    diff = rgb_i[:, :, None, :] - pal[:, None, :, :]
    dist = (diff * diff).sum(axis=-1)  # (n, 16, 4)
    if allow_punchthrough:
        dist[has_trans, :, 3] = 1 << 30
    idx = np.argmin(dist, axis=2).astype(np.uint32)
    if allow_punchthrough:
        idx[trans] = 3
    idx[(~has_trans) & (c0 == c1)] = 0

    shifts = np.arange(0, 32, 2, dtype=np.uint32)
    bits = np.sum(idx << shifts[None, :], axis=1)

    out = np.empty((n, 8), dtype=np.uint8)
    out[:, 0] = (c0 & 0xFF).astype(np.uint8)
    out[:, 1] = ((c0 >> 8) & 0xFF).astype(np.uint8)
    out[:, 2] = (c1 & 0xFF).astype(np.uint8)
    out[:, 3] = ((c1 >> 8) & 0xFF).astype(np.uint8)
    out[:, 4] = (bits & 0xFF).astype(np.uint8)
    out[:, 5] = ((bits >> 8) & 0xFF).astype(np.uint8)
    out[:, 6] = ((bits >> 16) & 0xFF).astype(np.uint8)
    out[:, 7] = ((bits >> 24) & 0xFF).astype(np.uint8)
    return out.reshape(bh, bw, 8)


def _get_astc_context(bx: int, by: int) -> ASTCContext:
    cache: dict[tuple[int, int], ASTCContext] | None = getattr(_TLS, "astc_ctx", None)
    if cache is None:
        cache = {}
        _TLS.astc_ctx = cache
    key = (bx, by)
    ctx = cache.get(key)
    if ctx is None:
        ctx = ASTCContext(ASTCConfig(ASTCProfile.LDR, bx, by), 1)
        cache[key] = ctx
    return ctx


def _encode_png_payload(
    png_path: Path,
    fmt: int,
    use_swizzle: bool,
    orig_name: str,
) -> tuple[int, int, int, bytes, bytes, int]:
    """Encode PNG to (w, h, out_fmt, pixel_bytes, platform_blob, is_preprocessed)."""
    np, Image = _need_imaging()
    raw_img = Image.open(png_path)
    w, h = raw_img.size
    out_fmt = fmt

    if fmt == 1:  # Alpha8
        if raw_img.mode in ("RGBA", "LA"):
            rgba_a = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)
            if np.ptp(rgba_a[..., 3]) > 0 and np.ptp(rgba_a[..., :3]) == 0:
                a_ch = rgba_a[..., 3]
            else:
                a_ch = np.asarray(raw_img.convert("L"), dtype=np.uint8)
        else:
            a_ch = np.asarray(raw_img.convert("L"), dtype=np.uint8)
        lin = np.ascontiguousarray(a_ch[::-1, :])
    elif fmt == 3:  # RGB24 (Switch 2 Ampere swizzle pads RGB24 to 4 bpp RGBX)
        rgb = np.asarray(raw_img.convert("RGB"), dtype=np.uint8)[::-1, :, :]
        if use_swizzle:
            rgbx = np.concatenate([rgb, np.full((h, w, 1), 255, dtype=np.uint8)], axis=-1)
            lin = np.ascontiguousarray(rgbx).reshape(h, w * 4)
        else:
            lin = np.ascontiguousarray(rgb).reshape(h, w * 3)
    elif fmt == 4:  # RGBA32
        rgba = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)
        lin = np.ascontiguousarray(rgba[::-1, :, :]).reshape(h, w * 4)
    elif fmt == 17:  # RGBAHalf
        rgba = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)[::-1, :, :]
        f16 = (rgba.astype(np.float32) / 255.0).astype("<f2")
        lin = np.ascontiguousarray(f16).view(np.uint8).reshape(h, w * 8)
    elif fmt == 62:  # RG16
        rgba = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)[::-1, :, :2]
        lin = np.ascontiguousarray(rgba).reshape(h, w * 2)
    elif fmt == 63:  # R8
        l_ch = np.asarray(raw_img.convert("L"), dtype=np.uint8)
        lin = np.ascontiguousarray(l_ch[::-1, :])
    elif fmt in (10, 28):  # DXT1 / DXT1Crunched -> DXT1 (10)
        out_fmt = 10
        rgba = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)[::-1, :, :]
        pad, bw, bh = _pad_to_blocks(np, rgba, 4, 4)
        blocks = pad.reshape(bh, 4, bw, 4, 4).transpose(0, 2, 1, 3, 4)
        lin = _encode_bc1_blocks(np, blocks, allow_punchthrough=True).reshape(bh, bw * 8)
    elif fmt in (12, 29):  # DXT5 / DXT5Crunched -> DXT5 (12)
        out_fmt = 12
        rgba = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)[::-1, :, :]
        pad, bw, bh = _pad_to_blocks(np, rgba, 4, 4)
        blocks = pad.reshape(bh, 4, bw, 4, 4).transpose(0, 2, 1, 3, 4)
        a_blk = _encode_bc4_blocks(np, blocks[..., 3])
        c_blk = _encode_bc1_blocks(np, blocks, allow_punchthrough=False)
        lin = np.concatenate([a_blk, c_blk], axis=-1).reshape(bh, bw * 16)
    elif fmt == 26:  # BC4 (single channel)
        l_arr = np.asarray(raw_img.convert("L"), dtype=np.uint8)[::-1, :]
        pad, bw, bh = _pad_to_blocks(np, l_arr, 4, 4)
        blocks = pad.reshape(bh, 4, bw, 4).transpose(0, 2, 1, 3)
        lin = _encode_bc4_blocks(np, blocks).reshape(bh, bw * 8)
    elif fmt == 27:  # BC5 (two channels: R, G)
        rgba = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)[::-1, :, :]
        pad, bw, bh = _pad_to_blocks(np, rgba, 4, 4)
        blocks = pad.reshape(bh, 4, bw, 4, 4).transpose(0, 2, 1, 3, 4)
        r_blk = _encode_bc4_blocks(np, blocks[..., 0])
        g_blk = _encode_bc4_blocks(np, blocks[..., 1])
        lin = np.concatenate([r_blk, g_blk], axis=-1).reshape(bh, bw * 16)
    elif fmt in _ASTC_BLOCK_DIMS:  # ASTC
        bx, by = _ASTC_BLOCK_DIMS[fmt]
        bw = max(1, (w + bx - 1) // bx)
        bh = max(1, (h + by - 1) // by)
        rgba_bu = np.ascontiguousarray(np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)[::-1, :, :])
        ctx = _get_astc_context(bx, by)
        comp = ctx.compress(ASTCImage(ASTCType.U8, w, h, data=rgba_bu.tobytes()), ASTCSwizzle.from_str("RGBA"))
        lin = np.frombuffer(comp, dtype=np.uint8).reshape(bh, bw * 16)
    else:
        print(f"[warn] TextureFormat {fmt} ({orig_name}) has no native encoder; falling back to RGBA32")
        out_fmt = 4
        rgba = np.asarray(raw_img.convert("RGBA"), dtype=np.uint8)
        lin = np.ascontiguousarray(rgba[::-1, :, :]).reshape(h, w * 4)

    if use_swizzle:
        rows, row_bytes = lin.shape
        g = choose_gobs_per_block(rows)
        h_pad = _align(rows, 8 * g)
        wb_pad = _align(row_bytes, 64)
        padded = np.zeros((h_pad, wb_pad), dtype=np.uint8)
        padded[:rows, :row_bytes] = lin
        pixel_bytes = swizzle_ampere_2d(padded, g)
        new_blob = build_ampere_platform_blob(len(pixel_bytes), g)
        is_pre = 1
    else:
        pixel_bytes = np.ascontiguousarray(lin).tobytes()
        new_blob = b""
        is_pre = 0
    return w, h, out_fmt, pixel_bytes, new_blob, is_pre


def encode_png_for_texture2d(
    png_path: Path,
    orig_info: Texture2DInfo,
    stream_path: str,
    stream_offset: int,
    ress_alloc: Callable[[bytes], int] | None = None,
    tex_cache: tuple[dict, threading.Lock] | None = None,
) -> tuple[bytes, bytes]:
    fmt = orig_info.tex_format
    use_swizzle = orig_info.gobs_per_block > 0 or orig_info.is_preprocessed == 1
    if tex_cache is not None:
        cache_dict, cache_lock = tex_cache
        ckey = (str(png_path), fmt, use_swizzle)
        with cache_lock:
            cached = cache_dict.get(ckey)
        if cached is None:
            cached = _encode_png_payload(png_path, fmt, use_swizzle, orig_info.name)
            with cache_lock:
                cache_dict[ckey] = cached
        w, h, out_fmt, pixel_bytes, new_blob, is_pre = cached
    else:
        w, h, out_fmt, pixel_bytes, new_blob, is_pre = _encode_png_payload(
            png_path, fmt, use_swizzle, orig_info.name
        )

    e = orig_info.endian
    prefix = bytearray(orig_info.raw[: orig_info.platform_blob_off])
    p = orig_info.body_start
    struct.pack_into(e + "6I", prefix, p + 4, w, h, len(pixel_bytes), 0, out_fmt, 1)
    prefix[p + 0x1D] = is_pre

    out = bytearray(prefix)
    out += struct.pack(e + "I", len(new_blob)) + new_blob + b"\0" * (_align(len(new_blob), 4) - len(new_blob))
    if stream_path:
        if ress_alloc is not None:
            stream_offset = ress_alloc(pixel_bytes)
        out += struct.pack(e + "I", 0)
        sp_b = stream_path.encode("utf-8")
        out += struct.pack(e + "QII", stream_offset, len(pixel_bytes), len(sp_b)) + sp_b
        out += b"\0" * (_align(len(sp_b), 4) - len(sp_b))
        out += orig_info.tail
        return bytes(out), pixel_bytes
    out += struct.pack(e + "I", len(pixel_bytes)) + pixel_bytes + b"\0" * (_align(len(pixel_bytes), 4) - len(pixel_bytes))
    out += struct.pack(e + "QII", 0, 0, 0) + orig_info.tail
    return bytes(out), b""




# =============================================================================
# Unity 6000.0 Mesh (43) <-> glTF 2.0 (.glb) Export & Import
# =============================================================================
_VTX_FMT_INFO = {
    # Unity VertexAttributeFormat: (numpy_dtype_str, byte_size, is_norm, norm_scale)
    0: ("<f4", 4, False, 1.0),    # Float32
    1: ("<f2", 2, False, 1.0),    # Float16
    2: ("u1", 1, True, 255.0),    # UNorm8
    3: ("i1", 1, True, 127.0),    # SNorm8
    4: ("<u2", 2, True, 65535.0), # UNorm16
    5: ("<i2", 2, True, 32767.0), # SNorm16
    6: ("u1", 1, False, 1.0),     # UInt8
    7: ("i1", 1, False, 1.0),     # SInt8
    8: ("<u2", 2, False, 1.0),    # UInt16
    9: ("<i2", 2, False, 1.0),    # SInt16
    10: ("<u4", 4, False, 1.0),   # UInt32
    11: ("<i4", 4, False, 1.0),   # SInt32
}


class MeshInfo:
    """Lossless Unity 6000.0 Mesh (class 43) parser and rebuilder."""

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

        def rstr() -> str:
            nonlocal o
            n = u32()
            s = raw[o : o + n].decode("utf-8", "replace")
            o = _align(o + n, 4)
            return s

        self.name = rstr()
        self.submeshes_off = o
        n_sub = u32()
        self.submeshes: list[dict] = []
        for _ in range(n_sub):
            fb, ic, topo, bv, fv, vc = struct.unpack_from(e + "IIiIII", raw, o)
            aabb = struct.unpack_from(e + "6f", raw, o + 24)
            o += 48
            self.submeshes.append({
                "first_byte": fb, "index_count": ic, "topology": topo,
                "base_vertex": bv, "first_vertex": fv, "vertex_count": vc, "aabb": aabb,
            })

        # BlendShapeData m_Shapes
        self.shapes_off = o
        n_sv = u32()
        self.shape_verts_raw = raw[o : o + n_sv * 40]; o += n_sv * 40
        n_sh = u32()
        self.shapes: list[tuple[int, int, int, int]] = []
        for _ in range(n_sh):
            fv, vc, hn, ht = struct.unpack_from(e + "IIBB", raw, o); o += 12
            self.shapes.append((fv, vc, hn, ht))
        n_ch = u32()
        self.shape_channels: list[tuple[str, int, int, int]] = []
        for _ in range(n_ch):
            cn = rstr()
            chash, fidx, fcnt = struct.unpack_from(e + "Iii", raw, o); o += 12
            self.shape_channels.append((cn, chash, fidx, fcnt))
        n_fw = u32()
        self.shape_full_weights = list(struct.unpack_from(e + f"{n_fw}f", raw, o)); o += n_fw * 4
        self.shapes_end = o

        # BindPose + Bone hashes + BonesAABB + VariableBoneCountWeights
        self.bindpose_off = o
        n_bp = u32()
        self.bindposes_raw = raw[o : o + n_bp * 64]; o += n_bp * 64
        self.num_bones = n_bp
        n_bh = u32(); o += n_bh * 4
        o += 4  # m_RootBoneNameHash
        n_ba = u32(); o += n_ba * 24
        n_vw = u32(); o += n_vw * 4
        self.mid_section = raw[self.bindpose_off : o]

        self.mesh_compression = raw[o]
        self.is_readable = raw[o + 1]
        self.keep_vertices = raw[o + 2]
        self.keep_indices = raw[o + 3]
        self.flags_raw = raw[o : o + 4]
        o += 4

        self.index_format = i32()  # 0=u16, 1=u32
        idx_len = u32()
        self.index_buffer = raw[o : o + idx_len]
        o = _align(o + idx_len, 4)

        self.vertex_count = u32()
        n_chan = u32()
        self.channels: list[tuple[int, int, int, int]] = []
        for _ in range(n_chan):
            self.channels.append((raw[o], raw[o + 1], raw[o + 2], raw[o + 3]))
            o += 4
        vdata_len = u32()
        self.vertex_data = raw[o : o + vdata_len]
        o = _align(o + vdata_len, 4)

        # CompressedMesh (preserve verbatim)
        comp_start = o
        for pi in range(10):
            _ = u32()
            if pi in (0, 1, 2, 3, 7):
                o += 8
            dlen = u32(); o = _align(o + dlen, 4)
            o += 4
        o += 4  # m_UVInfo
        self.compressed_mesh_raw = raw[comp_start:o]

        self.local_aabb = struct.unpack_from(e + "6f", raw, o); o += 24
        self.post_aabb_start = o
        o += 8  # m_MeshUsageFlags + m_CookingOptions
        c1 = u32(); o = _align(o + c1, 4)
        c2 = u32(); o = _align(o + c2, 4)
        o += 8  # m_MeshMetrics[0..1]
        self.post_aabb_raw = raw[self.post_aabb_start : o]

        self.stream_offset, self.stream_size = struct.unpack_from(e + "QI", raw, o); o += 12
        self.stream_path = rstr()
        self.tail = raw[o:]

    def get_vertex_buffer(self, ress_bytes: bytes | None) -> bytes:
        if self.vertex_data:
            return self.vertex_data
        if self.stream_size > 0 and ress_bytes is not None:
            return ress_bytes[self.stream_offset : self.stream_offset + self.stream_size]
        return b""

    def decode_attributes(self, vbuf: bytes) -> dict[int, "object"]:
        np, _ = _need_imaging()
        if not vbuf or self.vertex_count == 0:
            return {}
        # Compute stream strides
        stream_strides: dict[int, int] = {}
        for ch_idx, (st, off, fmt, dim_raw) in enumerate(self.channels):
            dim = dim_raw & 0x0F
            if dim == 0:
                continue
            esz = _VTX_FMT_INFO[fmt][1]
            stream_strides[st] = max(stream_strides.get(st, 0), off + dim * esz)
        stream_offsets: dict[int, int] = {}
        cur = 0
        for st in sorted(stream_strides):
            stream_offsets[st] = cur
            cur = _align(cur + stream_strides[st] * self.vertex_count, 16)

        attrs: dict[int, object] = {}
        for ch_idx, (st, off, fmt, dim_raw) in enumerate(self.channels):
            dim = dim_raw & 0x0F
            if dim == 0:
                continue
            dt_str, esz, is_norm, scale = _VTX_FMT_INFO[fmt]
            stride = stream_strides[st]
            base = stream_offsets[st]
            arr_bytes = np.frombuffer(vbuf, dtype=np.uint8, count=stride * self.vertex_count, offset=base)
            arr_2d = arr_bytes.reshape(self.vertex_count, stride)[:, off : off + dim * esz]
            vals = np.ascontiguousarray(arr_2d).view(np.dtype(dt_str)).reshape(self.vertex_count, dim)
            if is_norm:
                vals = vals.astype(np.float32) / scale
            elif fmt == 1:
                vals = vals.astype(np.float32)
            attrs[ch_idx] = vals
        return attrs

    def decode_indices(self):
        np, _ = _need_imaging()
        dt = np.dtype(self.endian + ("u4" if self.index_format == 1 else "u2"))
        return np.frombuffer(self.index_buffer, dtype=dt)

    def decode_blendshapes(self):
        """Return list of (name, dpos(V,3), dnorm(V,3)|None, dtan(V,3)|None) in Unity coords."""
        np, _ = _need_imaging()
        if not self.shape_channels or not self.shape_verts_raw:
            return []
        sv_dt = np.dtype([
            ("pos", "<f4", (3,)), ("norm", "<f4", (3,)), ("tan", "<f4", (3,)), ("idx", "<u4"),
        ])
        sv = np.frombuffer(self.shape_verts_raw, dtype=sv_dt)
        out = []
        for cname, _, fidx, fcnt in self.shape_channels:
            if fcnt <= 0 or fidx >= len(self.shapes):
                continue
            fv, vc, hn, ht = self.shapes[fidx + fcnt - 1]
            dpos = np.zeros((self.vertex_count, 3), dtype=np.float32)
            dnorm = np.zeros((self.vertex_count, 3), dtype=np.float32) if hn else None
            dtan = np.zeros((self.vertex_count, 3), dtype=np.float32) if ht else None
            if vc > 0:
                sl = sv[fv : fv + vc]
                idxs = sl["idx"]
                valid = idxs < self.vertex_count
                idxs = idxs[valid]
                dpos[idxs] = sl["pos"][valid]
                if dnorm is not None:
                    dnorm[idxs] = sl["norm"][valid]
                if dtan is not None:
                    dtan[idxs] = sl["tan"][valid]
            out.append((cname, dpos, dnorm, dtan))
        return out


def _parse_go_name(raw: bytes, e: str = "<") -> str:
    try:
        n_comp = struct.unpack_from(e + "i", raw, 0)[0]
        o = 4 + n_comp * 12 + 4
        n = struct.unpack_from(e + "I", raw, o)[0]
        return raw[o + 4 : o + 4 + n].decode("utf-8", "replace")
    except Exception:
        return ""


def _parse_transform(raw: bytes, e: str = "<"):
    go_fid, go_pid = struct.unpack_from(e + "iq", raw, 0)
    rot = struct.unpack_from(e + "4f", raw, 12)
    pos = struct.unpack_from(e + "3f", raw, 28)
    scl = struct.unpack_from(e + "3f", raw, 40)
    nc = struct.unpack_from(e + "i", raw, 52)[0]
    o = 56
    children = []
    for _ in range(nc):
        cf, cp = struct.unpack_from(e + "iq", raw, o); o += 12
        children.append((cf, cp))
    pf, pp = struct.unpack_from(e + "iq", raw, o)
    return go_pid, pos, rot, scl, children, (pf, pp)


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
            n = u32(); s = raw[o : o + n].decode("utf-8", "replace"); o = _align(o + n, 4); return s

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

    def to_dict(self, tex_names: dict[int, str] | None = None) -> dict:
        tex_d: dict[str, dict] = {}
        for prop, fid, pid, scl, off in self.texenvs:
            entry: dict = {"scale": scl, "offset": off, "file_id": fid, "path_id": pid}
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

    def patch_from_dict(self, data: dict) -> bytes:
        e = self.endian

        def wstr(s: str) -> bytes:
            b = s.encode("utf-8")
            return struct.pack(e + "I", len(b)) + b + b"\0" * (_align(len(b), 4) - len(b))

        prefix = bytearray(self.prefix)
        if "render_queue" in data:
            struct.pack_into(e + "i", prefix, self.render_queue_off, int(data["render_queue"]))

        tex_edits = data.get("textures") or {}
        new_texenvs = []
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
        new_colors = []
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


def _parse_material_texenvs(raw: bytes, e: str = "<") -> tuple[str, list[tuple[str, int, int]]]:
    mi = MaterialInfo(raw, e)
    return mi.name, [(prop, fid, pid) for prop, fid, pid, _, _ in mi.texenvs if pid != 0]


def _parse_renderer_materials(raw: bytes, e: str = "<") -> list[tuple[int, int]]:
    """Locate m_Materials vector<PPtr<Material>> inside Renderer (23 or 137)."""
    # In Unity 6000.0 Renderer base:
    # m_GameObject(12), m_Enabled(1), m_CastShadows(1), m_ReceiveShadows(1), m_DynamicOccludee(1),
    # m_StaticShadowCaster(1), m_MotionVectors(1), m_LightProbeUsage(1), m_ReflectionProbeUsage(1),
    # m_RayTracingMode(1), m_RayTraceProcedural(1), m_RayTracingAccelStructBuildFlagsOverride(1), pad(1),
    # m_RayTracingAccelStructBuildFlags(4), m_SmallMeshCulling(1), pad(3),
    # m_RenderingLayerMask(4), m_RendererPriority(4), m_LightmapIndex(2), m_LightmapIndexDynamic(2),
    # m_LightmapTilingOffset(16), m_LightmapTilingOffsetDynamic(16), m_Materials(vector<PPtr>)
    # Total before m_Materials is 72 bytes; verify sanity and scan nearby if layout differs slightly.
    for base in (72, 68, 76, 64, 80):
        if base + 4 > len(raw):
            continue
        cnt = struct.unpack_from(e + "i", raw, base)[0]
        if 1 <= cnt <= 64 and base + 4 + cnt * 12 <= len(raw):
            mats = []
            ok = True
            for k in range(cnt):
                fid, pid = struct.unpack_from(e + "iq", raw, base + 4 + k * 12)
                if not (0 <= fid <= 64):
                    ok = False; break
                mats.append((fid, pid))
            if ok and any(pid != 0 for _, pid in mats):
                return mats
    return []


def _find_mesh_context(sf: Serialized, mesh_pid: int):
    """Find (bones_transform_pids, material_pptrs, go_names, transforms) for a Mesh in the same SerializedFile."""
    e = sf.endian
    needle = struct.pack(e + "iq", 0, mesh_pid)
    go_names: dict[int, str] = {}
    transforms: dict[int, tuple] = {}
    mf_go_to_mesh: dict[int, int] = {}
    mr_go_to_mats: dict[int, list[tuple[int, int]]] = {}
    smr_bones: list[int] = []
    smr_mats: list[tuple[int, int]] = []

    for i, obj in enumerate(sf.objects):
        cid = obj["class_id"]
        if cid == CLASS_GAMEOBJECT:
            go_names[obj["path_id"]] = _parse_go_name(sf.raw(i), e)
        elif cid == CLASS_TRANSFORM:
            transforms[obj["path_id"]] = _parse_transform(sf.raw(i), e)
        elif cid == CLASS_SKINNEDMESHRENDERER and not smr_bones:
            raw = sf.raw(i)
            pos = raw.find(needle)
            if pos != -1 and pos + 16 <= len(raw):
                nb = struct.unpack_from(e + "i", raw, pos + 12)[0]
                if 0 <= nb <= 2048 and pos + 16 + nb * 12 <= len(raw):
                    smr_bones = [struct.unpack_from(e + "iq", raw, pos + 16 + k * 12)[1] for k in range(nb)]
                    smr_mats = _parse_renderer_materials(raw, e)
        elif cid == CLASS_MESHFILTER:
            raw = sf.raw(i)
            if len(raw) >= 24:
                go_pid = struct.unpack_from(e + "iq", raw, 0)[1]
                m_fid, m_pid = struct.unpack_from(e + "iq", raw, 12)
                if m_fid == 0 and m_pid == mesh_pid:
                    mf_go_to_mesh[go_pid] = mesh_pid
        elif cid == CLASS_MESHRENDERER:
            raw = sf.raw(i)
            go_pid = struct.unpack_from(e + "iq", raw, 0)[1]
            mr_go_to_mats[go_pid] = _parse_renderer_materials(raw, e)

    mats = smr_mats
    if not mats:
        for gpid in mf_go_to_mesh:
            if gpid in mr_go_to_mats:
                mats = mr_go_to_mats[gpid]
                break
    return smr_bones, mats, go_names, transforms


def _resolve_external_pptr(
    db: sqlite3.Connection, raw_dir: Path, sf: Serialized, file_id: int, path_id: int, cache: dict
) -> tuple[bytes, str, str, str, str] | None:
    """Resolve PPtr(file_id, path_id) -> (obj_raw, endian, rel_path, kind, ress_bytes_or_none_marker)."""
    if file_id == 0:
        idx = sf.path_to_idx.get(path_id)
        if idx is not None:
            return sf.raw(idx), sf.endian, "", "", ""
        return None
    if not (1 <= file_id <= len(sf.externals)):
        return None
    ext_path = sf.externals[file_id - 1]
    cab = ext_path.rsplit("/", 1)[-1]
    row = db.execute(
        "SELECT b.rel_path, b.kind, c.node_idx FROM cabs c JOIN bundles b ON c.bundle_id=b.id WHERE c.cab_name=? LIMIT 1",
        (cab,),
    ).fetchone()
    if row is None:
        return None
    rel, kind, ni = row
    try:
        raw_obj, endian = _read_asset_raw(raw_dir, rel, kind, ni, path_id, cache, max_entries=16)
        return raw_obj, endian, rel, kind, cab
    except Exception:
        return None


def _decode_texture_for_pptr(
    db: sqlite3.Connection, raw_dir: Path, cur_rel: str, cur_kind: str, cur_sf: Serialized,
    cur_bundle: Bundle | None, fid: int, pid: int, cache: dict
):
    """Resolve and decode a Texture2D PPtr to (PIL.Image, name, rel_path, pid) or None."""
    try:
        if fid == 0:
            idx = cur_sf.path_to_idx.get(pid)
            if idx is None:
                return None
            raw_obj = cur_sf.raw(idx)
            ti = Texture2DInfo(raw_obj, cur_sf.endian)
            rel, kind, b_obj = cur_rel, cur_kind, cur_bundle
        else:
            res = _resolve_external_pptr(db, raw_dir, cur_sf, fid, pid, cache)
            if res is None:
                return None
            raw_obj, endian, rel, kind, _ = res
            ti = Texture2DInfo(raw_obj, endian)
            b_obj = cache[rel][1] if (rel in cache and cache[rel][0] == "bundle") else None
        if ti.width == 0 or ti.height == 0:
            return None
        if ti.image_data:
            px = ti.image_data
        elif ti.stream_path:
            if kind == "bundle" and b_obj is not None:
                rname = ti.stream_path.rsplit("/", 1)[-1].encode("utf-8")
                rdata = next((pl for pl, nd in zip(b_obj.payloads, b_obj.nodes) if nd[3].endswith(rname)), None)
                if rdata is None:
                    return None
                px = rdata[ti.stream_offset : ti.stream_offset + ti.stream_size]
            else:
                rp = (raw_dir / rel).parent / Path(ti.stream_path).name
                if not rp.is_file():
                    return None
                with rp.open("rb") as fh:
                    fh.seek(ti.stream_offset); px = fh.read(ti.stream_size)
        else:
            return None
        return decode_texture2d_to_image(ti, px), ti.name, rel, pid
    except Exception:
        return None


def export_mesh_to_glb(
    mi: MeshInfo,
    ress_bytes: bytes | None,
    out_glb: Path,
    bones_tids: list[int] | None = None,
    go_names: dict[int, str] | None = None,
    transforms: dict[int, tuple] | None = None,
    mat_textures: list[tuple[str, bytes | None]] | None = None,
) -> None:
    """Export Unity MeshInfo (+ optional skeleton, blendshapes, and baseColor PNGs) to binary glTF 2.0 (.glb)."""
    import io
    np, _ = _need_imaging()
    vbuf = mi.get_vertex_buffer(ress_bytes)
    attrs = mi.decode_attributes(vbuf)
    if 0 not in attrs:
        raise FormatError(f"Mesh {mi.name} has no POSITION attribute")

    pos = np.asarray(attrs[0], dtype=np.float32)[:, :3].copy()
    pos[:, 0] = -pos[:, 0]  # Unity LH -> glTF RH

    norm = None
    if 1 in attrs:
        norm = np.asarray(attrs[1], dtype=np.float32)[:, :3].copy()
        norm[:, 0] = -norm[:, 0]
        nlen = np.linalg.norm(norm, axis=1, keepdims=True)
        norm = np.where(nlen > 1e-6, norm / np.maximum(nlen, 1e-6), np.array([0.0, 1.0, 0.0], dtype=np.float32))

    tan = None
    if 2 in attrs:
        tan = np.asarray(attrs[2], dtype=np.float32)[:, :4].copy()
        tan[:, 0] = -tan[:, 0]
        tan[:, 3] = -tan[:, 3]

    uv0 = None
    if 4 in attrs:
        uv0 = np.asarray(attrs[4], dtype=np.float32)[:, :2].copy()
        uv0[:, 1] = 1.0 - uv0[:, 1]

    uv1 = None
    if 5 in attrs:
        uv1 = np.asarray(attrs[5], dtype=np.float32)[:, :2].copy()
        uv1[:, 1] = 1.0 - uv1[:, 1]

    color0 = None
    if 3 in attrs:
        c = np.asarray(attrs[3], dtype=np.float32)
        if c.shape[1] == 3:
            c = np.concatenate([c, np.ones((len(c), 1), dtype=np.float32)], axis=1)
        color0 = np.clip(c[:, :4], 0.0, 1.0)

    joints0 = weights0 = None
    if 13 in attrs and mi.num_bones > 0:
        ji = np.asarray(attrs[13], dtype=np.uint32)
        if ji.shape[1] < 4:
            pad_j = np.zeros((len(ji), 4), dtype=np.uint16)
            pad_j[:, : ji.shape[1]] = ji.astype(np.uint16)
            joints0 = pad_j
        else:
            joints0 = ji[:, :4].astype(np.uint16)
        if 12 in attrs:
            w = np.asarray(attrs[12], dtype=np.float32)
            if w.shape[1] < 4:
                pad_w = np.zeros((len(w), 4), dtype=np.float32)
                pad_w[:, : w.shape[1]] = w
                weights0 = pad_w
            else:
                weights0 = w[:, :4].copy()
        else:
            weights0 = np.zeros((len(joints0), 4), dtype=np.float32)
            weights0[:, 0] = 1.0
        wsum = weights0.sum(axis=1, keepdims=True)
        weights0 = np.where(wsum > 1e-6, weights0 / np.maximum(wsum, 1e-6), np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))

    all_idx = mi.decode_indices()
    idx_elem_bytes = 4 if mi.index_format == 1 else 2

    bin_buf = bytearray()
    buffer_views: list[dict] = []
    accessors: list[dict] = []

    def add_view(raw_b: bytes, target: int | None = None) -> int:
        while len(bin_buf) % 4:
            bin_buf.append(0)
        off = len(bin_buf)
        bin_buf.extend(raw_b)
        bv = {"buffer": 0, "byteOffset": off, "byteLength": len(raw_b)}
        if target is not None:
            bv["target"] = target
        buffer_views.append(bv)
        return len(buffer_views) - 1

    def add_accessor(arr, comp_type: int, acc_type: str, target: int | None = None, calc_minmax: bool = False) -> int:
        arr = np.ascontiguousarray(arr)
        bv = add_view(arr.tobytes(), target)
        acc: dict = {"bufferView": bv, "componentType": comp_type, "count": int(arr.shape[0]), "type": acc_type}
        if calc_minmax and arr.shape[0] > 0:
            if arr.ndim == 1:
                acc["min"] = [float(arr.min())]
                acc["max"] = [float(arr.max())]
            else:
                acc["min"] = [float(x) for x in arr.min(axis=0)]
                acc["max"] = [float(x) for x in arr.max(axis=0)]
        accessors.append(acc)
        return len(accessors) - 1

    # Shared vertex attributes
    base_attrs: dict[str, int] = {
        "POSITION": add_accessor(pos, 5126, "VEC3", 34962, calc_minmax=True),
    }
    if norm is not None:
        base_attrs["NORMAL"] = add_accessor(norm, 5126, "VEC3", 34962)
    if tan is not None:
        base_attrs["TANGENT"] = add_accessor(tan, 5126, "VEC4", 34962)
    if uv0 is not None:
        base_attrs["TEXCOORD_0"] = add_accessor(uv0, 5126, "VEC2", 34962)
    if uv1 is not None:
        base_attrs["TEXCOORD_1"] = add_accessor(uv1, 5126, "VEC2", 34962)
    if color0 is not None:
        base_attrs["COLOR_0"] = add_accessor(color0, 5126, "VEC4", 34962)
    if joints0 is not None and weights0 is not None:
        base_attrs["JOINTS_0"] = add_accessor(joints0, 5123, "VEC4", 34962)
        base_attrs["WEIGHTS_0"] = add_accessor(weights0, 5126, "VEC4", 34962)

    # BlendShapes -> glTF Morph Targets
    blendshapes = mi.decode_blendshapes()
    morph_targets: list[dict[str, int]] = []
    target_names: list[str] = []
    for bs_name, dpos, dnorm, dtan in blendshapes:
        dp = dpos.copy(); dp[:, 0] = -dp[:, 0]
        t_dict: dict[str, int] = {"POSITION": add_accessor(dp, 5126, "VEC3", 34962, calc_minmax=True)}
        if dnorm is not None:
            dn = dnorm.copy(); dn[:, 0] = -dn[:, 0]
            t_dict["NORMAL"] = add_accessor(dn, 5126, "VEC3", 34962)
        if dtan is not None:
            dt = dtan.copy(); dt[:, 0] = -dt[:, 0]
            t_dict["TANGENT"] = add_accessor(dt, 5126, "VEC3", 34962)
        morph_targets.append(t_dict)
        target_names.append(bs_name)

    # Materials & embedded PNG textures
    materials: list[dict] = []
    textures: list[dict] = []
    images: list[dict] = []
    if mat_textures:
        for mname, png_bytes in mat_textures:
            mat_def: dict = {"name": mname, "pbrMetallicRoughness": {"metallicFactor": 0.0, "roughnessFactor": 0.9}}
            if png_bytes:
                bv_idx = add_view(png_bytes)
                img_idx = len(images)
                images.append({"bufferView": bv_idx, "mimeType": "image/png"})
                tex_idx = len(textures)
                textures.append({"source": img_idx})
                mat_def["pbrMetallicRoughness"]["baseColorTexture"] = {"index": tex_idx}
            materials.append(mat_def)

    # SubMeshes -> primitives
    primitives: list[dict] = []
    for si, sm in enumerate(mi.submeshes):
        start_i = sm["first_byte"] // idx_elem_bytes
        cnt_i = sm["index_count"]
        sub_idx = all_idx[start_i : start_i + cnt_i].copy()
        if sm["base_vertex"]:
            sub_idx = sub_idx.astype(np.uint32) + np.uint32(sm["base_vertex"])
        if len(sub_idx) % 3 == 0:
            sub_idx = sub_idx.reshape(-1, 3)[:, [0, 2, 1]].reshape(-1)  # flip winding
        use_u32 = bool(sub_idx.max(initial=0) >= 65535)
        idx_acc = add_accessor(sub_idx.astype(np.uint32 if use_u32 else np.uint16), 5125 if use_u32 else 5123, "SCALAR", 34963)
        prim: dict = {"attributes": dict(base_attrs), "indices": idx_acc, "mode": 4}
        if morph_targets:
            prim["targets"] = morph_targets
        if si < len(materials):
            prim["material"] = si
        primitives.append(prim)

    mesh_obj: dict = {"name": mi.name, "primitives": primitives}
    if target_names:
        mesh_obj["weights"] = [0.0] * len(target_names)
        mesh_obj["extras"] = {"targetNames": target_names}

    nodes: list[dict] = [{"name": mi.name, "mesh": 0}]
    scene_nodes = [0]
    skins: list[dict] = []

    # Optional skeleton export for skinned meshes
    if joints0 is not None and mi.num_bones > 0 and bones_tids and len(bones_tids) == mi.num_bones and transforms and go_names:
        # Collect full ancestor closure of bone transforms so hierarchy is intact
        needed_tids: list[int] = []
        seen_t: set[int] = set()
        for tid in bones_tids:
            cur = tid
            chain = []
            while cur and cur in transforms and cur not in seen_t:
                chain.append(cur)
                seen_t.add(cur)
                pf, pp = transforms[cur][5]
                cur = pp if pf == 0 else 0
            needed_tids.extend(reversed(chain))

        tid_to_node: dict[int, int] = {}
        for tid in needed_tids:
            go_pid, tpos, trot, tscl, _, _ = transforms[tid]
            nidx = len(nodes)
            tid_to_node[tid] = nidx
            nodes.append({
                "name": go_names.get(go_pid, f"bone_{tid}"),
                "translation": [-float(tpos[0]), float(tpos[1]), float(tpos[2])],
                "rotation": [float(trot[0]), -float(trot[1]), -float(trot[2]), float(trot[3])],
                "scale": [float(tscl[0]), float(tscl[1]), float(tscl[2])],
            })
        for tid in needed_tids:
            pf, pp = transforms[tid][5]
            pnode = tid_to_node.get(pp) if pf == 0 else None
            if pnode is not None:
                nodes[pnode].setdefault("children", []).append(tid_to_node[tid])
            else:
                scene_nodes.append(tid_to_node[tid])

        # Convert Unity BindPoses (column-major 4x4) to glTF RH: S * M * S
        bp = np.frombuffer(mi.bindposes_raw, dtype="<f4").reshape(mi.num_bones, 4, 4).copy()
        # In column-major storage, bp[k, col, row] -> flip row 0 (except [0,0]) and col 0 (except [0,0])
        bp[:, 0, 1:] *= -1.0
        bp[:, 1:, 0] *= -1.0
        ibm_acc = add_accessor(bp.reshape(mi.num_bones, 16), 5126, "MAT4")
        joint_nodes = [tid_to_node[tid] for tid in bones_tids]
        skins.append({"name": f"{mi.name}_skin", "inverseBindMatrices": ibm_acc, "joints": joint_nodes})
        nodes[0]["skin"] = 0

    while len(bin_buf) % 4:
        bin_buf.append(0)

    gltf: dict = {
        "asset": {"version": "2.0", "generator": "sp_tool.py"},
        "scene": 0,
        "scenes": [{"nodes": scene_nodes}],
        "nodes": nodes,
        "meshes": [mesh_obj],
        "buffers": [{"byteLength": len(bin_buf)}],
        "bufferViews": buffer_views,
        "accessors": accessors,
    }
    if skins:
        gltf["skins"] = skins
    if materials:
        gltf["materials"] = materials
    if textures:
        gltf["textures"] = textures
    if images:
        gltf["images"] = images

    json_b = json.dumps(gltf, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    while len(json_b) % 4:
        json_b += b" "

    total_len = 12 + 8 + len(json_b) + 8 + len(bin_buf)
    glb = (
        struct.pack("<III", 0x46546C67, 2, total_len)
        + struct.pack("<II", len(json_b), 0x4E4F534A)
        + json_b
        + struct.pack("<II", len(bin_buf), 0x004E4942)
        + bytes(bin_buf)
    )
    out_glb.parent.mkdir(parents=True, exist_ok=True)
    out_glb.write_bytes(glb)


def _read_glb(glb_path: Path) -> tuple[dict, bytes]:
    raw = glb_path.read_bytes()
    if len(raw) < 20 or struct.unpack_from("<I", raw, 0)[0] != 0x46546C67:
        raise FormatError(f"not a valid .glb file: {glb_path}")
    o = 12
    gltf_json = None
    bin_chunk = b""
    while o + 8 <= len(raw):
        clen, ctype = struct.unpack_from("<II", raw, o); o += 8
        cdata = raw[o : o + clen]; o += clen
        if ctype == 0x4E4F534A:
            gltf_json = json.loads(cdata.decode("utf-8"))
        elif ctype == 0x004E4942:
            bin_chunk = cdata
    if gltf_json is None:
        raise FormatError(f"missing JSON chunk in .glb: {glb_path}")
    return gltf_json, bin_chunk


def _read_gltf_accessor(np, gltf: dict, bin_chunk: bytes, acc_idx: int):
    acc = gltf["accessors"][acc_idx]
    bv = gltf["bufferViews"][acc["bufferView"]]
    ct_map = {5120: ("i1", 1, 127.0), 5121: ("u1", 1, 255.0), 5122: ("<i2", 2, 32767.0), 5123: ("<u2", 2, 65535.0), 5125: ("<u4", 4, 1.0), 5126: ("<f4", 4, 1.0)}
    dim_map = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}
    dt_str, esz, scale = ct_map[acc["componentType"]]
    dim = dim_map[acc["type"]]
    count = acc["count"]
    off = bv.get("byteOffset", 0) + acc.get("byteOffset", 0)
    stride = bv.get("byteStride", dim * esz)
    if stride == dim * esz:
        arr = np.frombuffer(bin_chunk, dtype=np.dtype(dt_str), count=count * dim, offset=off).reshape(count, dim)
    else:
        raw_b = np.frombuffer(bin_chunk, dtype=np.uint8, count=count * stride, offset=off).reshape(count, stride)
        arr = np.ascontiguousarray(raw_b[:, : dim * esz]).view(np.dtype(dt_str)).reshape(count, dim)
    if acc.get("normalized") and acc["componentType"] != 5126:
        arr = arr.astype(np.float32) / scale
    return arr[:, 0] if dim == 1 else arr


def patch_mesh_from_glb(
    glb_path: Path,
    orig: MeshInfo,
    orig_bone_names: list[str] | None,
    stream_path: str,
    stream_offset: int,
    ress_alloc: Callable[[bytes], int] | None = None,
) -> tuple[bytes, bytes]:
    """Rebuild Unity 6000.0 Mesh binary from a .glb file, preserving skeleton/material/shape bindings."""
    np, _ = _need_imaging()
    gltf, bin_chunk = _read_glb(glb_path)
    if not gltf.get("meshes"):
        raise FormatError(f"no meshes found in {glb_path}")
    gmesh = gltf["meshes"][0]
    prims = gmesh["primitives"]

    # Optional bone index remapping if Blender reordered skeleton joints
    bone_remap = None
    if orig_bone_names and gltf.get("skins"):
        g_nodes = gltf.get("nodes", [])
        g_joints = gltf["skins"][0].get("joints", [])
        orig_idx_by_name = {nm: idx for idx, nm in enumerate(orig_bone_names)}
        if g_joints:
            bone_remap = np.array(
                [orig_idx_by_name.get(g_nodes[jn].get("name", ""), i if i < len(orig_bone_names) else 0) for i, jn in enumerate(g_joints)],
                dtype=np.uint32,
            )

    pos_list, norm_list, tan_list, col_list, uv0_list, uv1_list, w_list, j_list = [], [], [], [], [], [], [], []
    sub_indices: list[tuple[object, int, int]] = []  # (idx_arr, first_vertex, vertex_count)
    bs_accum: dict[str, list[tuple[object, object | None, object | None]]] = collections.defaultdict(list)
    g_target_names = gmesh.get("extras", {}).get("targetNames") or []

    v_cursor = 0
    has_norm = has_tan = has_col = has_uv0 = has_uv1 = has_skin = False
    for prim in prims:
        pa = prim["attributes"]
        if "NORMAL" in pa: has_norm = True
        if "TANGENT" in pa: has_tan = True
        if "COLOR_0" in pa: has_col = True
        if "TEXCOORD_0" in pa: has_uv0 = True
        if "TEXCOORD_1" in pa: has_uv1 = True
        if "JOINTS_0" in pa and orig.num_bones > 0: has_skin = True

    for prim in prims:
        pa = prim["attributes"]
        p_pos = _read_gltf_accessor(np, gltf, bin_chunk, pa["POSITION"]).astype(np.float32).copy()
        p_pos[:, 0] = -p_pos[:, 0]  # glTF RH -> Unity LH
        nv = len(p_pos)
        pos_list.append(p_pos)

        if has_norm:
            if "NORMAL" in pa:
                pn = _read_gltf_accessor(np, gltf, bin_chunk, pa["NORMAL"]).astype(np.float32).copy()
                pn[:, 0] = -pn[:, 0]
            else:
                pn = np.tile(np.array([0.0, 1.0, 0.0], dtype=np.float32), (nv, 1))
            norm_list.append(pn)
        if has_tan:
            if "TANGENT" in pa:
                pt = _read_gltf_accessor(np, gltf, bin_chunk, pa["TANGENT"]).astype(np.float32).copy()
                pt[:, 0] = -pt[:, 0]; pt[:, 3] = -pt[:, 3]
            else:
                pt = np.tile(np.array([1.0, 0.0, 0.0, 1.0], dtype=np.float32), (nv, 1))
            tan_list.append(pt)
        if has_col:
            if "COLOR_0" in pa:
                pc = _read_gltf_accessor(np, gltf, bin_chunk, pa["COLOR_0"]).astype(np.float32)
                if pc.shape[1] == 3:
                    pc = np.concatenate([pc, np.ones((nv, 1), dtype=np.float32)], axis=1)
                pc = np.clip(pc[:, :4] * 255.0 + 0.5, 0, 255).astype(np.uint8)
            else:
                pc = np.full((nv, 4), 255, dtype=np.uint8)
            col_list.append(pc)
        if has_uv0:
            if "TEXCOORD_0" in pa:
                pu = _read_gltf_accessor(np, gltf, bin_chunk, pa["TEXCOORD_0"]).astype(np.float32).copy()
                pu[:, 1] = 1.0 - pu[:, 1]
            else:
                pu = np.zeros((nv, 2), dtype=np.float32)
            uv0_list.append(pu)
        if has_uv1:
            if "TEXCOORD_1" in pa:
                pu1 = _read_gltf_accessor(np, gltf, bin_chunk, pa["TEXCOORD_1"]).astype(np.float32).copy()
                pu1[:, 1] = 1.0 - pu1[:, 1]
            else:
                pu1 = np.zeros((nv, 2), dtype=np.float32)
            uv1_list.append(pu1)
        if has_skin:
            if "JOINTS_0" in pa:
                pj = _read_gltf_accessor(np, gltf, bin_chunk, pa["JOINTS_0"]).astype(np.uint32)
                if bone_remap is not None:
                    pj = bone_remap[np.clip(pj, 0, len(bone_remap) - 1)]
            else:
                pj = np.zeros((nv, 4), dtype=np.uint32)
            if "WEIGHTS_0" in pa:
                pw = _read_gltf_accessor(np, gltf, bin_chunk, pa["WEIGHTS_0"]).astype(np.float32)
            else:
                pw = np.zeros((nv, 4), dtype=np.float32); pw[:, 0] = 1.0
            j_list.append(pj[:, :4])
            w_list.append(pw[:, :4])

        # Morph targets
        for ti, tgt in enumerate(prim.get("targets", [])):
            tname = g_target_names[ti] if ti < len(g_target_names) else f"target_{ti}"
            dp = _read_gltf_accessor(np, gltf, bin_chunk, tgt["POSITION"]).astype(np.float32).copy()
            dp[:, 0] = -dp[:, 0]
            dn = None
            if "NORMAL" in tgt:
                dn = _read_gltf_accessor(np, gltf, bin_chunk, tgt["NORMAL"]).astype(np.float32).copy()
                dn[:, 0] = -dn[:, 0]
            dt = None
            if "TANGENT" in tgt:
                dt = _read_gltf_accessor(np, gltf, bin_chunk, tgt["TANGENT"]).astype(np.float32).copy()
                dt[:, 0] = -dt[:, 0]
            bs_accum[tname].append((dp, dn, dt))

        if "indices" in prim:
            pidx = _read_gltf_accessor(np, gltf, bin_chunk, prim["indices"]).astype(np.uint32) + np.uint32(v_cursor)
        else:
            pidx = np.arange(v_cursor, v_cursor + nv, dtype=np.uint32)
        if len(pidx) % 3 == 0:
            pidx = pidx.reshape(-1, 3)[:, [0, 2, 1]].reshape(-1)
        sub_indices.append((pidx, v_cursor, nv))
        v_cursor += nv

    all_pos = np.concatenate(pos_list, axis=0)
    vcount = len(all_pos)
    use_u32 = vcount > 65535
    idx_fmt = 1 if use_u32 else 0
    idx_elem = 4 if use_u32 else 2

    # Build index buffer & SubMeshes
    e = orig.endian
    idx_buf = bytearray()
    new_submeshes_buf = bytearray(struct.pack(e + "I", len(sub_indices)))
    for pidx, fv, vc in sub_indices:
        fb = len(idx_buf)
        idx_buf += np.ascontiguousarray(pidx.astype(e + ("u4" if use_u32 else "u2"))).tobytes()
        spos = all_pos[fv : fv + vc]
        smin, smax = spos.min(axis=0), spos.max(axis=0)
        scenter, sext = (smin + smax) * 0.5, (smax - smin) * 0.5
        new_submeshes_buf += struct.pack(e + "IIiIII6f", fb, len(pidx), 0, 0, fv, vc, *scenter, *sext)

    # Rebuild BlendShapeData (preserve original channel order if orig had shapes)
    if orig.shape_channels or bs_accum:
        ch_order = orig.shape_channels if orig.shape_channels else [(tn, zlib.crc32(tn.encode()) & 0xFFFFFFFF, i, 1) for i, tn in enumerate(bs_accum)]
        sv_buf = bytearray()
        sh_buf = bytearray()
        ch_buf = bytearray()
        fw_buf = bytearray()
        sv_cnt = 0
        for ci, (cname, chash, _, _) in enumerate(ch_order):
            first_v = sv_cnt
            hn = ht = 0
            if cname in bs_accum and len(bs_accum[cname]) == len(prims):
                dp_all = np.concatenate([x[0] for x in bs_accum[cname]], axis=0)
                dn_all = np.concatenate([x[1] for x in bs_accum[cname]], axis=0) if all(x[1] is not None for x in bs_accum[cname]) else None
                dt_all = np.concatenate([x[2] for x in bs_accum[cname]], axis=0) if all(x[2] is not None for x in bs_accum[cname]) else None
                mag = np.abs(dp_all).max(axis=1)
                nz = np.nonzero(mag > 1e-6)[0]
                hn = 1 if dn_all is not None else 0
                ht = 1 if dt_all is not None else 0
                if len(nz) > 0:
                    sv_dt = np.dtype([
                        ("pos", e + "f4", (3,)),
                        ("norm", e + "f4", (3,)),
                        ("tan", e + "f4", (3,)),
                        ("idx", e + "u4"),
                    ])
                    sv_arr = np.zeros(len(nz), dtype=sv_dt)
                    sv_arr["pos"] = dp_all[nz]
                    if dn_all is not None:
                        sv_arr["norm"] = dn_all[nz]
                    if dt_all is not None:
                        sv_arr["tan"] = dt_all[nz]
                    sv_arr["idx"] = nz.astype(np.uint32)
                    sv_buf += sv_arr.tobytes()
                sv_cnt += len(nz)
            sh_buf += struct.pack(e + "IIBBH", first_v, sv_cnt - first_v, hn, ht, 0)
            cb = cname.encode("utf-8")
            ch_buf += struct.pack(e + "I", len(cb)) + cb + b"\0" * (_align(len(cb), 4) - len(cb))
            ch_buf += struct.pack(e + "Iii", chash, ci, 1)
            fw_buf += struct.pack(e + "f", 100.0)
        shapes_bytes = (
            struct.pack(e + "I", sv_cnt) + bytes(sv_buf)
            + struct.pack(e + "I", len(ch_order)) + bytes(sh_buf)
            + struct.pack(e + "I", len(ch_order)) + bytes(ch_buf)
            + struct.pack(e + "I", len(ch_order)) + bytes(fw_buf)
        )
    else:
        shapes_bytes = struct.pack(e + "4I", 0, 0, 0, 0)

    # Pack VertexData into clean Unity 6000.0 streams (0: Pos/Norm/Tan, 1: Col/UV0/UV1, 2: Skin)
    channels = [(0, 0, 0, 0)] * 14
    s0_parts = [all_pos.astype(e + "f4").view(np.uint8).reshape(vcount, 12)]
    channels[0] = (0, 0, 0, 3)
    s0_off = 12
    if has_norm:
        s0_parts.append(np.concatenate(norm_list, axis=0).astype(e + "f4").view(np.uint8).reshape(vcount, 12))
        channels[1] = (0, s0_off, 0, 3); s0_off += 12
    if has_tan:
        s0_parts.append(np.concatenate(tan_list, axis=0).astype(e + "f4").view(np.uint8).reshape(vcount, 16))
        channels[2] = (0, s0_off, 0, 4); s0_off += 16
    stream_blobs = [np.ascontiguousarray(np.concatenate(s0_parts, axis=1)).tobytes()]

    s1_parts = []
    s1_off = 0
    if has_col:
        s1_parts.append(np.concatenate(col_list, axis=0).reshape(vcount, 4))
        channels[3] = (1, s1_off, 2, 4); s1_off += 4
    if has_uv0:
        s1_parts.append(np.concatenate(uv0_list, axis=0).astype(e + "f4").view(np.uint8).reshape(vcount, 8))
        channels[4] = (1, s1_off, 0, 2); s1_off += 8
    if has_uv1:
        s1_parts.append(np.concatenate(uv1_list, axis=0).astype(e + "f4").view(np.uint8).reshape(vcount, 8))
        channels[5] = (1, s1_off, 0, 2); s1_off += 8
    if s1_parts:
        stream_blobs.append(np.ascontiguousarray(np.concatenate(s1_parts, axis=1)).tobytes())

    if has_skin:
        st_idx = len(stream_blobs)
        w_b = np.concatenate(w_list, axis=0).astype(e + "f4").view(np.uint8).reshape(vcount, 16)
        j_b = np.concatenate(j_list, axis=0).astype(e + "u4").view(np.uint8).reshape(vcount, 16)
        channels[12] = (st_idx, 0, 0, 4)
        channels[13] = (st_idx, 16, 10, 4)
        stream_blobs.append(np.ascontiguousarray(np.concatenate([w_b, j_b], axis=1)).tobytes())

    vbuf_out = bytearray()
    for sb in stream_blobs:
        if len(vbuf_out) % 16:
            vbuf_out += b"\0" * (16 - len(vbuf_out) % 16)
        vbuf_out += sb
    vbuf_bytes = bytes(vbuf_out)

    # Local AABB
    amin, amax = all_pos.min(axis=0), all_pos.max(axis=0)
    acenter, aext = (amin + amax) * 0.5, (amax - amin) * 0.5

    # Assemble Mesh binary
    name_b = orig.name.encode("utf-8")
    out = bytearray()
    out += struct.pack(e + "I", len(name_b)) + name_b + b"\0" * (_align(len(name_b), 4) - len(name_b))
    out += new_submeshes_buf
    out += shapes_bytes
    out += orig.mid_section
    out += bytes([0, orig.is_readable, orig.keep_vertices, orig.keep_indices])
    out += struct.pack(e + "iI", idx_fmt, len(idx_buf)) + idx_buf + b"\0" * (_align(len(idx_buf), 4) - len(idx_buf))
    out += struct.pack(e + "II", vcount, len(channels))
    for st, off, fmt, dim in channels:
        out += bytes([st, off, fmt, dim])

    if stream_path:
        if ress_alloc is not None:
            stream_offset = ress_alloc(vbuf_bytes)
        out += struct.pack(e + "I", 0)  # empty inline vertex data
        out += orig.compressed_mesh_raw
        out += struct.pack(e + "6f", *acenter, *aext)
        out += orig.post_aabb_raw
        sp_b = stream_path.encode("utf-8")
        out += struct.pack(e + "QII", stream_offset, len(vbuf_bytes), len(sp_b)) + sp_b
        out += b"\0" * (_align(len(sp_b), 4) - len(sp_b))
        out += orig.tail
        return bytes(out), vbuf_bytes

    out += struct.pack(e + "I", len(vbuf_bytes)) + vbuf_bytes + b"\0" * (_align(len(vbuf_bytes), 4) - len(vbuf_bytes))
    out += orig.compressed_mesh_raw
    out += struct.pack(e + "6f", *acenter, *aext)
    out += orig.post_aabb_raw
    out += struct.pack(e + "QII", 0, 0, 0) + orig.tail
    return bytes(out), b""


# =============================================================================
# TextAsset Handlers: MESG, JSON, Queen.Table
# =============================================================================
def is_mesg(data: bytes) -> bool:
    return data[:4] == b"MESG"


def is_json_captions(data: bytes) -> bool:
    s = data.lstrip(b"\xef\xbb\xbf")
    return s[:1] == b"[" and b'"MsgIdName"' in data[:4096]


def is_qtable(data: bytes) -> bool:
    if len(data) < 64:
        return False
    _, _, ta_st, ta_sz, td_st, td_sz, rel_st, rel_num, _, _, _ = struct.unpack_from("<11I", data, 0)
    return (
        ta_st == 0x40
        and ta_sz > 0
        and ta_st + ta_sz <= len(data)
        and td_st >= ta_st + ta_sz
        and td_st + td_sz <= len(data)
        and rel_st + rel_num * 4 <= len(data)
    )


def _mesg_decode(raw: bytes) -> str:
    if MESG_SPECIAL_RE.search(raw) is None:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    out, p, buf = [], 0, bytearray()
    def flush():
        nonlocal buf
        if not buf:
            return
        try:
            out.append(buf.decode("utf-8"))
        except UnicodeDecodeError:
            out.extend(f"{{{{RAW:{b:02X}}}}}" for b in buf)
        buf = bytearray()
    while p < len(raw):
        b = raw[p]
        if b == 0xFF and p + 1 < len(raw) and raw[p + 1] in MESG_CTRL_LEN:
            flush()
            c = raw[p + 1]; n = MESG_CTRL_LEN[c]
            pl = raw[p + 2 : p + 2 + n]
            out.append(f"{{{{{c:02X}{':' + pl.hex().upper() if n else ''}}}}}")
            p += 2 + n
        elif (b < 0x20 and b not in (0x0A, 0x09)) or b == 0xFF:
            flush()
            out.append(f"{{{{RAW:{b:02X}}}}}")
            p += 1
        else:
            buf.append(b); p += 1
    flush()
    return "".join(out)


def _mesg_encode(text: str) -> bytes:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out, pos = bytearray(), 0
    for m in MESG_TOKEN_RE.finditer(text):
        out += text[pos : m.start()].encode("utf-8")
        tok = m.group()[2:-2]
        if tok.startswith("RAW:"):
            out.append(int(tok[4:], 16))
        else:
            code, _, payload = tok.partition(":")
            c = int(code, 16)
            pl = bytes.fromhex(payload) if payload else b""
            if len(pl) != MESG_CTRL_LEN.get(c, -1):
                raise ValueError(f"bad control token {{{{{tok}}}}}")
            out += bytes([0xFF, c]) + pl
        pos = m.end()
    out += text[pos:].encode("utf-8")
    return bytes(out)


def mesg_extract(name: str, data: bytes) -> list[tuple[str, str, str]]:
    cnt = struct.unpack_from("<I", data, 0x14)[0]
    ents = [struct.unpack_from("<II", data, MESG_HEADER_LEN + 8 * i) for i in range(cnt)]
    offs = [o for _, o in ents] + [len(data)]
    rows = []
    for k, (eid, _) in enumerate(ents):
        b = data[offs[k] : offs[k + 1]]
        txt = _mesg_decode(b[:-1] if b.endswith(b"\0") else b)
        if name.startswith("ODR") and re.fullmatch(r"else|\w+\(\d+\)", txt):
            kind = "command"
        elif re.fullmatch(r"(\{\{[^{}]*\}\})+", txt):
            kind = "codes-only"
        else:
            kind = "text"
        rows.append((str(eid), kind, txt))
    return rows


def mesg_patch(name: str, data: bytes, edits: dict[str, str], ignore_tokens: tuple[str, ...] = ()) -> tuple[bytes, int, list[str]]:
    cnt = struct.unpack_from("<I", data, 0x14)[0]
    ents = [struct.unpack_from("<II", data, MESG_HEADER_LEN + 8 * i) for i in range(cnt)]
    offs = [o for _, o in ents] + [len(data)]
    ids = [i for i, _ in ents]
    raws = [data[offs[k] : offs[k + 1]][:-1] for k in range(cnt)]
    new_raws: list[bytes] = []
    applied = 0
    warns: list[str] = []
    for eid, raw in zip(ids, raws):
        tr = edits.get(str(eid))
        if not tr:
            new_raws.append(raw)
            continue
        src = _mesg_decode(raw)
        if name.startswith("ODR") and re.fullmatch(r"else|\w+\(\d+\)", src):
            warns.append(f"{name}#{eid}: skipped script command")
            new_raws.append(raw)
            continue
        a = collections.Counter(MESG_LOCK_RE.findall(src))
        b = collections.Counter(MESG_LOCK_RE.findall(tr))
        for tk in ignore_tokens:
            a.pop(tk, None); b.pop(tk, None)
        if a != b:
            warns.append(f"{name}#{eid}: locked token mismatch (kept Japanese)")
            new_raws.append(raw)
            continue
        new_raws.append(_mesg_encode(tr))
        applied += 1
    tab_end = MESG_HEADER_LEN + 8 * len(ids)
    out = bytearray(data[:MESG_HEADER_LEN])
    body = bytearray()
    for i, r in zip(ids, new_raws):
        out += struct.pack("<II", i, tab_end + len(body))
        body += r + b"\0"
    out += body
    struct.pack_into("<I", out, 4, len(out))
    return bytes(out), applied, warns


def json_extract(data: bytes) -> list[tuple[str, str, str]]:
    items = json.loads(data.decode("utf-8-sig"))
    return [(str(it["MsgIdName"]), "text", str(it["Message"])) for it in items]


def json_patch(data: bytes, edits: dict[str, str]) -> tuple[bytes, int]:
    items = json.loads(data.decode("utf-8-sig"))
    applied = 0
    for it in items:
        tr = edits.get(str(it["MsgIdName"]))
        if tr:
            it["Message"] = tr
            applied += 1
    parts = []
    for it in items:
        msg = json.dumps(it["Message"].replace("\n", "\ue000"), ensure_ascii=False).replace("\ue000", "\\u000a")
        key = json.dumps(it["MsgIdName"], ensure_ascii=False)
        parts.append('\t{\r\n\t\t"Message":%s,\r\n\t\t"MsgIdName":%s\r\n\t}' % (msg, key))
    text = "\ufeff[\r\n" + ",\r\n".join(parts) + "\r\n]\r\n"
    return text.encode("utf-8"), applied


def qtable_extract(data: bytes) -> list[tuple[str, str, str]]:
    _, recsz, ta_st, ta_sz, td_st, _, rel_st, rel_num, _, _, _ = struct.unpack_from("<11I", data, 0)
    if rel_num == 0 or recsz == 0:
        return []
    rows = []
    for r_i in range(rel_num):
        ptr_off = struct.unpack_from("<I", data, rel_st + r_i * 4)[0]
        str_off = struct.unpack_from("<I", data, ptr_off)[0]
        if ta_st <= str_off < ta_st + ta_sz:
            end = data.index(b"\0", str_off)
            txt = data[str_off:end].decode("utf-8", "replace")
            rel_in_td = ptr_off - td_st
            row_idx, col_off = divmod(rel_in_td, recsz)
            rows.append((f"r{row_idx}_c{col_off}", "qtable", txt))
    return rows


def qtable_patch(data: bytes, edits: dict[str, str]) -> tuple[bytes, int]:
    hdr = list(struct.unpack_from("<16I", data, 0))
    _, recsz, ta_st, _, td_st, td_sz, rel_st, rel_num, _, tname_off, gname_off = hdr[:11]
    u38 = hdr[14]
    rel_offs = list(struct.unpack_from(f"<{rel_num}I", data, rel_st))

    tname_end = data.index(b"\0", ta_st + tname_off)
    tname_bytes = data[ta_st + tname_off : tname_end + 1]
    gname_end = data.index(b"\0", ta_st + gname_off)
    gname_bytes = data[ta_st + gname_off : gname_end + 1]

    new_ta = bytearray()
    td_buf = bytearray(data[td_st : td_st + td_sz])
    applied = 0
    new_rel_ptrs: list[int] = []
    for ptr_off in rel_offs:
        rel_in_td = ptr_off - td_st
        new_rel_ptrs.append(rel_in_td)
        old_str_off = struct.unpack_from("<I", data, ptr_off)[0]
        old_end = data.index(b"\0", old_str_off)
        old_txt = data[old_str_off:old_end].decode("utf-8", "replace")
        row_idx, col_off = divmod(rel_in_td, recsz)
        tr = edits.get(f"r{row_idx}_c{col_off}")
        if tr:
            val_bytes = tr.encode("utf-8") + b"\0"
            applied += 1
        else:
            val_bytes = old_txt.encode("utf-8") + b"\0"
        new_str_abs = ta_st + len(new_ta)
        new_ta += val_bytes
        struct.pack_into("<I", td_buf, rel_in_td, new_str_abs)

    new_tname_off = len(new_ta); new_ta += tname_bytes
    new_gname_off = len(new_ta); new_ta += gname_bytes

    new_ta_sz = len(new_ta)
    new_td_st = _align(ta_st + new_ta_sz, 16)
    new_rel_st = _align(new_td_st + td_sz, 16)
    new_rel_end = _align(new_rel_st + rel_num * 4, 16)
    old_tail = data[u38:] if (u38 and u38 <= len(data)) else b""
    new_u38 = new_rel_end if u38 else 0

    hdr[3], hdr[4], hdr[6], hdr[9], hdr[10], hdr[14] = new_ta_sz, new_td_st, new_rel_st, new_tname_off, new_gname_off, new_u38

    out = bytearray(struct.pack("<16I", *hdr))
    out += new_ta
    out += b"\0" * (new_td_st - len(out))
    out += td_buf
    out += b"\0" * (new_rel_st - len(out))
    for rel_in_td in new_rel_ptrs:
        out += struct.pack("<I", new_td_st + rel_in_td)
    if old_tail:
        out += b"\0" * (new_rel_end - len(out))
        out += old_tail
    else:
        out += b"\0" * (_align(len(out), 16) - len(out))
    return bytes(out), applied


# =============================================================================
# MonoBehaviour Schema-Driven Text Handlers
# =============================================================================
_MB_SCHEMA_PATH = Path(__file__).resolve().parent / "mb_schemas.json"


def _load_mb_schemas() -> tuple[dict[int, dict], dict[str, dict], dict[str, dict]]:
    """Load declarative MonoBehaviour schemas -> (by_script_pid, by_full_name, by_subtype)."""
    if not _MB_SCHEMA_PATH.is_file():
        return {}, {}, {}
    cfg = json.loads(_MB_SCHEMA_PATH.read_text("utf-8"))
    by_pid: dict[int, dict] = {}
    by_full: dict[str, dict] = {}
    by_sub: dict[str, dict] = {}
    for entry in cfg.get("scripts", ()):
        if "script_path_id" in entry:
            by_pid[int(entry["script_path_id"])] = entry
        for pid in entry.get("script_path_ids", ()):
            by_pid[int(pid)] = entry
        if entry.get("full_name"):
            by_full[entry["full_name"]] = entry
        by_sub[entry["subtype"]] = entry
    return by_pid, by_full, by_sub


_MB_BY_SCRIPT_PID, _MB_BY_FULL_NAME, _MB_BY_SUBTYPE = _load_mb_schemas()
MB_SUBTYPES = tuple(_MB_BY_SUBTYPE.keys())


def _read_u_str(buf: bytes, off: int, endian: str = "<") -> tuple[str, int]:
    """Read a length-prefixed, 4-byte-aligned UTF-8 Unity string."""
    if off + 4 > len(buf):
        raise ValueError("truncated string length")
    slen = struct.unpack_from(endian + "I", buf, off)[0]
    end = off + 4 + slen
    if end > len(buf):
        raise ValueError("truncated string body")
    txt = buf[off + 4 : end].decode("utf-8", "strict")
    return txt, off + 4 + _align(slen, 4)


def _pack_u_str(text: str, endian: str = "<") -> bytes:
    """Encode a UTF-8 string with u32 length prefix and 4-byte zero padding."""
    raw = text.encode("utf-8")
    pad = _align(len(raw), 4) - len(raw)
    return struct.pack(endian + "I", len(raw)) + raw + (b"\0" * pad)


def _parse_mb_header(raw: bytes, endian: str = "<") -> tuple[int, str, int] | None:
    """Return (m_Script.pathID, m_Name, body_offset) for a MonoBehaviour object."""
    if len(raw) < 32:
        return None
    try:
        script_pid = struct.unpack_from(endian + "q", raw, 20)[0]
        m_name, body_off = _read_u_str(raw, 28, endian)
        return script_pid, m_name, body_off
    except Exception:
        return None


def _parse_monoscript_full_name(raw: bytes, endian: str = "<") -> str:
    """Extract Namespace.ClassName from a MonoScript (115) serialized object."""
    try:
        _, off = _read_u_str(raw, 0, endian)
        off += 20  # m_ExecutionOrder (4) + m_PropertiesHash (16)
        cls, off = _read_u_str(raw, off, endian)
        ns, _ = _read_u_str(raw, off, endian)
        return f"{ns}.{cls}" if ns else cls
    except Exception:
        return ""


def classify_monobehaviour(
    raw: bytes,
    pid: int,
    endian: str = "<",
    script_full_name: str = "",
) -> tuple[str, str] | None:
    """Identify supported translatable MonoBehaviour -> (subtype, unique_asset_name)."""
    hdr = _parse_mb_header(raw, endian)
    if hdr is None:
        return None
    script_pid, _, _ = hdr
    schema = (_MB_BY_FULL_NAME.get(script_full_name) if script_full_name else None) or _MB_BY_SCRIPT_PID.get(script_pid)
    if schema is None:
        return None
    return schema["subtype"], f"{schema['name']}#{pid}"


def _walk_mb_fields(
    fields: list[dict],
    raw: bytes,
    off: int,
    endian: str,
    slots: list[tuple[str, int, int, str]],
    idx_ctx: int | None = None,
) -> int:
    """Recursively walk declarative MonoBehaviour fields, collecting string slots."""
    for f in fields:
        op = f["op"]
        if op == "skip":
            off += int(f["size"])
            if off > len(raw):
                raise ValueError("MonoBehaviour skip past EOF")
        elif op == "str":
            eid = f["id"].format(i=idx_ctx) if idx_ctx is not None else f["id"]
            txt, nxt = _read_u_str(raw, off, endian)
            slots.append((eid, off, nxt, txt))
            off = nxt
        elif op == "list":
            if off + 4 > len(raw):
                raise ValueError("truncated MonoBehaviour list count")
            cnt = struct.unpack_from(endian + "I", raw, off)[0]
            off += 4
            elem_fields = f["elem"]
            for i in range(cnt):
                off = _walk_mb_fields(elem_fields, raw, off, endian, slots, i)
        else:
            raise ValueError(f"unknown schema op: {op}")
    return off


def _iter_mb_string_slots(subtype: str, raw: bytes, endian: str = "<") -> list[tuple[str, int, int, str]]:
    """Return [(entry_id, str_off, next_off, text)] for a schema-registered MonoBehaviour."""
    schema = _MB_BY_SUBTYPE.get(subtype)
    if schema is None:
        raise ValueError(f"unknown MonoBehaviour subtype: {subtype}")
    hdr = _parse_mb_header(raw, endian)
    if hdr is None:
        return []
    _, _, body_off = hdr
    slots: list[tuple[str, int, int, str]] = []
    end_off = _walk_mb_fields(schema["fields"], raw, body_off, endian, slots)
    expected_tail = int(schema.get("tail", 0))
    if len(raw) - end_off != expected_tail:
        raise ValueError(f"unexpected {schema['name']} tail={len(raw) - end_off} (expected {expected_tail})")
    return slots


def mb_extract(subtype: str, raw: bytes, endian: str = "<") -> list[tuple[str, str, str]]:
    """Extract non-empty translatable strings from a supported MonoBehaviour."""
    return [
        (eid, "mb", txt)
        for eid, _, _, txt in _iter_mb_string_slots(subtype, raw, endian)
        if txt.strip()
    ]


def mb_patch(subtype: str, raw: bytes, edits: dict[str, str], endian: str = "<") -> tuple[bytes, int]:
    """Patch translated strings in a supported MonoBehaviour -> (new_bytes, applied_count)."""
    slots = _iter_mb_string_slots(subtype, raw, endian)
    out = bytearray()
    prev = 0
    applied = 0
    for eid, str_off, nxt, old_txt in slots:
        tr = edits.get(eid)
        if tr is not None and tr != old_txt:
            out += raw[prev:str_off]
            out += _pack_u_str(tr, endian)
            prev = nxt
            applied += 1
    if applied == 0:
        return raw, 0
    out += raw[prev:]
    return bytes(out), applied


# =============================================================================
# Speaker Resolution (AdvSpeakerDefine + *ScriptAsset MonoBehaviour)
# =============================================================================


def parse_adv_speaker_define(sc: bytes) -> dict[int, str]:
    """Parse Queen.Table AdvSpeakerDefine -> {speaker_uid: display_name}."""
    out: dict[int, str] = {}
    if len(sc) < 64:
        return out
    tnum, recsz, ta_st, ta_sz, td_st, _ = struct.unpack_from("<6I", sc, 0)
    if recsz < 8 or td_st + tnum * recsz > len(sc):
        return out
    for r in range(tnum):
        uid, name_off = struct.unpack_from("<II", sc, td_st + r * recsz)
        if uid and ta_st <= name_off < ta_st + ta_sz:
            sname = sc[name_off : sc.index(b"\0", name_off)].decode("utf-8", "replace")
            out[uid] = sname
    return out


def _looks_like_script_monobehaviour(raw: bytes, endian: str = "<") -> tuple[str, str] | None:
    """Quick check if a MonoBehaviour (114) starts with AdventureScriptAssetBase (m_Name + ScenarioMessageFileName)."""
    if len(raw) < 48:
        return None
    try:
        nlen = struct.unpack_from(endian + "I", raw, 28)[0]
        if not (1 <= nlen <= 96) or 32 + nlen > len(raw):
            return None
        mname = raw[32 : 32 + nlen].decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9_@.-]+", mname):
            return None
        pos = _align(32 + nlen, 4)
        if pos + 4 > len(raw):
            return None
        slen = struct.unpack_from(endian + "I", raw, pos)[0]
        if not (1 <= slen <= 96) or pos + 4 + slen > len(raw):
            return None
        msg_file = raw[pos + 4 : pos + 4 + slen].decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", msg_file):
            return None
        return mname, msg_file
    except Exception:
        return None


def extract_script_speakers(raw: bytes, speaker_map: dict[int, str], endian: str = "<") -> tuple[str, dict[str, str]]:
    """Scan *ScriptAsset MonoBehaviour for SerializableMessageUnit lists -> (msg_stem, {uid_str: speaker_name})."""
    hdr = _looks_like_script_monobehaviour(raw, endian)
    if hdr is None:
        return "", {}
    _, msg_file = hdr
    nlen = struct.unpack_from(endian + "I", raw, 28)[0]
    pos = _align(32 + nlen, 4)
    slen = struct.unpack_from(endian + "I", raw, pos)[0]
    off = _align(pos + 4 + slen, 4)
    res: dict[str, str] = {}
    end = len(raw) - 16
    while off < end:
        cnt = struct.unpack_from(endian + "I", raw, off)[0]
        if 1 <= cnt <= 8 and off + 4 + cnt * 12 + 4 <= len(raw):
            ok = True
            pairs: list[tuple[int, int]] = []
            for k in range(cnt):
                uid, nid, b0, b1, pad = struct.unpack_from(endian + "IIBBH", raw, off + 4 + k * 12)
                if not (1 <= uid <= 1000000 and nid in speaker_map and nid != 0 and b0 <= 1 and b1 <= 1 and pad == 0):
                    ok = False
                    break
                pairs.append((uid, nid))
            if ok:
                se_off = off + 4 + cnt * 12
                se_len = struct.unpack_from(endian + "I", raw, se_off)[0]
                if se_len <= 64 and se_off + 4 + se_len <= len(raw):
                    try:
                        se_str = raw[se_off + 4 : se_off + 4 + se_len].decode("utf-8")
                        if se_len == 0 or se_str.isprintable():
                            for uid, nid in pairs:
                                res[str(uid)] = speaker_map[nid]
                            off = _align(se_off + 4 + se_len, 4)
                            continue
                    except UnicodeDecodeError:
                        pass
        off += 4
    return msg_file, res


# =============================================================================
# Fast Parallel Scanner -> SQLite Index (with CABs & Addressables Catalog)
# =============================================================================
def _looks_like_serialized(head: bytes, size: int) -> bool:
    if len(head) < 48 or head[:8] == SIG:
        return False
    if struct.unpack_from(">I", head, 8)[0] != 22:
        return False
    fs, off = struct.unpack_from(">QQ", head, 24)
    return 0 < off <= fs <= size


def _peek_bundle_info(path: Path, size: int) -> tuple[bool, list[tuple[int, str, int, int]]]:
    """Read bundle header & SerializedFile object table only; returns (has_targets, cabs)."""
    cabs: list[tuple[int, str, int, int]] = []
    try:
        with path.open("rb") as fh:
            head = fh.read(min(size, 8192))
            ver = struct.unpack_from(">I", head, 8)[0]
            o = head.index(b"\0", 12) + 1
            o = head.index(b"\0", o) + 1
            _, csize, usize, flags = struct.unpack_from(">QIII", head, o); o += 20
            if ver >= 7:
                o = _align(o, 16)
            if (flags & 0x80) or csize > (4 << 20):
                return True, cabs
            if o + csize > len(head):
                fh.seek(0); head = fh.read(o + csize)
            info = head[o : o + csize]
            c = flags & 0x3F
            if c in (2, 3):
                info = lz4.decompress(info, uncompressed_size=usize)
            elif c != 0:
                return True, cabs
            nb = struct.unpack_from(">I", info, 16)[0]
            p, blocks = 20, []
            for _ in range(nb):
                blocks.append(struct.unpack_from(">IIH", info, p)); p += 10
            nn = struct.unpack_from(">I", info, p)[0]; p += 4
            nodes = []
            for ni in range(nn):
                off, sz, fl = struct.unpack_from(">qqI", info, p); p += 20
                end = info.index(b"\0", p)
                npath = info[p:end].decode("utf-8", "replace")
                p = end + 1
                nodes.append((off, sz, fl))
                cabs.append((ni, npath, sz, fl))
            ser = [nd for nd in nodes if nd[2] & 4]
            if len(ser) != 1:
                return bool(ser), cabs
            data_start = _align(o + csize, 16) if (flags & 0x200) else o + csize
            soff = ser[0][0]
            def read_prefix(upto: int) -> bytes:
                out, fpos = bytearray(), data_start
                for u, cs, bf in blocks:
                    if len(out) >= upto:
                        break
                    k = bf & 0x3F
                    fh.seek(fpos)
                    if k == 0:
                        out += fh.read(min(u, upto - len(out)))
                    elif k in (2, 3):
                        out += lz4.decompress(fh.read(cs), uncompressed_size=u)
                    else:
                        return b""
                    fpos += cs
                return bytes(out)
            buf = read_prefix(soff + 4096)
            if len(buf) < soff + 48:
                return True, cabs
            meta_end = struct.unpack_from(">Q", buf, soff + 32)[0]
            if meta_end > (8 << 20):
                return True, cabs
            if soff + meta_end > len(buf):
                buf = read_prefix(soff + meta_end)
            sf = Serialized(buf[soff : soff + meta_end], strict=False)
            has_targets = any(obj["class_id"] in (CLASS_MATERIAL, CLASS_TEXTASSET, CLASS_TEXTURE2D, CLASS_MESH, CLASS_MONOBEHAVIOUR) for obj in sf.objects)
            return has_targets, cabs
    except Exception:
        return True, cabs


def _scan_one_file(args: tuple[str, str, int, float, str]) -> tuple[str, str, int, float, list[tuple], list[tuple]]:
    abs_path, rel, size, mtime, kind = args
    p = Path(abs_path)
    assets: list[tuple] = []
    cabs: list[tuple] = []
    try:
        if kind == "bundle":
            has_targets, cabs = _peek_bundle_info(p, size)
            if not has_targets:
                return rel, kind, size, mtime, assets, cabs
            b = Bundle(p.read_bytes())
            cabs = [(ni, nd[3].decode("utf-8", "replace"), nd[1], nd[2]) for ni, nd in enumerate(b.nodes)]
            cab_to_ni = {nd[3].decode("utf-8", "replace").lower(): ni for ni, nd in enumerate(b.nodes)}
            sfs_by_ni = {
                ni: Serialized(pl)
                for ni, (pl, node) in enumerate(zip(b.payloads, b.nodes))
                if node[2] & 4
            }
            ms_by_ni_pid: dict[tuple[int, int], str] = {}
            for s_ni, s_sf in sfs_by_ni.items():
                for s_i, s_obj in enumerate(s_sf.objects):
                    if s_obj["class_id"] == CLASS_MONOSCRIPT:
                        fn = _parse_monoscript_full_name(s_sf.raw(s_i), s_sf.endian)
                        if fn:
                            ms_by_ni_pid[(s_ni, s_obj["path_id"])] = fn
            for ni, sf in sfs_by_ni.items():
                cmap: dict[int, str] = {}
                for i, obj in enumerate(sf.objects):
                    if obj["class_id"] == CLASS_ASSETBUNDLE:
                        cmap.update(parse_assetbundle_container(sf.raw(i), sf.endian))
                for i, obj in enumerate(sf.objects):
                    cid = obj["class_id"]
                    if cid == CLASS_TEXTASSET:
                        name, sc, _, _ = parse_textasset(sf.raw(i), sf.endian)
                        sub = "mesg" if is_mesg(sc) else ("json" if is_json_captions(sc) else ("qtable" if is_qtable(sc) else "raw"))
                        assets.append((ni, obj["path_id"], cid, sub, name, cmap.get(obj["path_id"], ""), len(sc), hashlib.sha1(sc).hexdigest()))
                    elif cid == CLASS_TEXTURE2D:
                        ti = Texture2DInfo(sf.raw(i), sf.endian)
                        extra = f"{ti.width}x{ti.height}:fmt{ti.tex_format}:g{ti.gobs_per_block}"
                        tcrc = zlib.crc32(struct.pack("<3I", ti.width, ti.height, ti.tex_format))
                        if ti.image_data:
                            tcrc = zlib.crc32(ti.image_data, tcrc)
                        elif ti.stream_path:
                            rn = ti.stream_path.rsplit("/", 1)[-1].encode("utf-8")
                            rd = next((rpl for rpl, rnd in zip(b.payloads, b.nodes) if rnd[3].endswith(rn)), None)
                            if rd is not None:
                                tcrc = zlib.crc32(rd[ti.stream_offset : ti.stream_offset + ti.stream_size], tcrc)
                        assets.append((ni, obj["path_id"], cid, extra, ti.name, cmap.get(obj["path_id"], ""), ti.complete_size, f"{tcrc & 0xFFFFFFFF:08x}"))
                    elif cid == CLASS_MESH:
                        mraw = sf.raw(i)
                        mnlen = struct.unpack_from(sf.endian + "I", mraw, 0)[0]
                        mname = mraw[4 : 4 + mnlen].decode("utf-8", "replace")
                        mp = _align(4 + mnlen, 4)
                        msub = struct.unpack_from(sf.endian + "I", mraw, mp)[0]
                        mextra = f"sub{msub}:{'resS' if b'.resS' in mraw[-256:] else 'inline'}"
                        mcrc = f"{zlib.crc32(mraw) & 0xFFFFFFFF:08x}"
                        assets.append((ni, obj["path_id"], cid, mextra, mname, cmap.get(obj["path_id"], ""), obj["size"], mcrc))
                    elif cid == CLASS_MATERIAL:
                        mat_raw = sf.raw(i)
                        mnlen = struct.unpack_from(sf.endian + "I", mat_raw, 0)[0]
                        mname = mat_raw[4 : 4 + mnlen].decode("utf-8", "replace")
                        acrc = f"{zlib.crc32(mat_raw) & 0xFFFFFFFF:08x}"
                        assets.append((ni, obj["path_id"], cid, "mat", mname, cmap.get(obj["path_id"], ""), obj["size"], acrc))
                    elif cid == CLASS_MONOBEHAVIOUR:
                        mraw = sf.raw(i)
                        scr_fid, scr_pid = struct.unpack_from(sf.endian + "iq", mraw, 16)
                        if scr_fid == 0:
                            t_ni: int | None = ni
                        elif 1 <= scr_fid <= len(sf.externals):
                            t_ni = cab_to_ni.get(sf.externals[scr_fid - 1].rsplit("/", 1)[-1].lower())
                        else:
                            t_ni = None
                        scr_full = ms_by_ni_pid.get((t_ni, scr_pid), "") if t_ni is not None else ""
                        mb = classify_monobehaviour(mraw, obj["path_id"], sf.endian, scr_full)
                        if mb is not None:
                            mcrc = f"{zlib.crc32(mraw) & 0xFFFFFFFF:08x}"
                            assets.append((ni, obj["path_id"], cid, mb[0], mb[1], cmap.get(obj["path_id"], ""), obj["size"], mcrc))
                        else:
                            scr = _looks_like_script_monobehaviour(mraw, sf.endian)
                            if scr is not None:
                                assets.append((ni, obj["path_id"], cid, "script", scr[0], scr[1], obj["size"], ""))
        else:
            with p.open("rb") as fh:
                head = fh.read(64)
                meta_end = struct.unpack_from(">Q", head, 32)[0]
                fh.seek(0)
                sf = Serialized(fh.read(meta_end), strict=False)
                for obj in sf.objects:
                    cid = obj["class_id"]
                    if cid not in (CLASS_TEXTASSET, CLASS_TEXTURE2D, CLASS_MATERIAL):
                        continue
                    fh.seek(sf.data_offset + obj["start"])
                    raw = fh.read(obj["size"])
                    if cid == CLASS_TEXTASSET:
                        name, sc, _, _ = parse_textasset(raw, sf.endian)
                        sub = "mesg" if is_mesg(sc) else ("json" if is_json_captions(sc) else ("qtable" if is_qtable(sc) else "raw"))
                        assets.append((0, obj["path_id"], cid, sub, name, "", len(sc), hashlib.sha1(sc).hexdigest()))
                    elif cid == CLASS_TEXTURE2D:
                        ti = Texture2DInfo(raw, sf.endian)
                        extra = f"{ti.width}x{ti.height}:fmt{ti.tex_format}:g{ti.gobs_per_block}"
                        tcrc = zlib.crc32(struct.pack("<3I", ti.width, ti.height, ti.tex_format))
                        if ti.image_data:
                            tcrc = zlib.crc32(ti.image_data, tcrc)
                        elif ti.stream_path:
                            rp = p.parent / Path(ti.stream_path).name
                            if rp.is_file():
                                with rp.open("rb") as rfh:
                                    rfh.seek(ti.stream_offset)
                                    tcrc = zlib.crc32(rfh.read(ti.stream_size), tcrc)
                        assets.append((0, obj["path_id"], cid, extra, ti.name, "", ti.complete_size, f"{tcrc & 0xFFFFFFFF:08x}"))
                    elif cid == CLASS_MATERIAL:
                        mnlen = struct.unpack_from(sf.endian + "I", raw, 0)[0]
                        mname = raw[4 : 4 + mnlen].decode("utf-8", "replace")
                        acrc = f"{zlib.crc32(raw) & 0xFFFFFFFF:08x}"
                        assets.append((0, obj["path_id"], cid, "mat", mname, "", obj["size"], acrc))
    except Exception:
        pass
    return rel, kind, size, mtime, assets, cabs


def _open_db(index_path: Path, create: bool = False) -> sqlite3.Connection:
    if not create and not index_path.is_file():
        sys.exit(f"error: index database not found: {index_path}")
    if create:
        index_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(index_path)
    if create:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS bundles (
                id INTEGER PRIMARY KEY,
                rel_path TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime REAL NOT NULL,
                address TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS cabs (
                bundle_id INTEGER NOT NULL,
                node_idx INTEGER NOT NULL,
                cab_name TEXT NOT NULL,
                node_size INTEGER NOT NULL,
                flags INTEGER NOT NULL,
                FOREIGN KEY(bundle_id) REFERENCES bundles(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS assets (
                bundle_id INTEGER NOT NULL,
                node_idx INTEGER NOT NULL,
                path_id INTEGER NOT NULL,
                class_id INTEGER NOT NULL,
                subtype TEXT NOT NULL,
                name TEXT NOT NULL,
                container TEXT NOT NULL,
                address TEXT NOT NULL DEFAULT '',
                byte_size INTEGER NOT NULL,
                sha1 TEXT NOT NULL,
                FOREIGN KEY(bundle_id) REFERENCES bundles(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_assets_name ON assets(name);
            CREATE INDEX IF NOT EXISTS idx_assets_class ON assets(class_id, subtype);
            CREATE INDEX IF NOT EXISTS idx_cabs_name ON cabs(cab_name);
            """
        )
        # Schema migration for older databases lacking `address` column
        for tbl in ("bundles", "assets"):
            cols = {r[1] for r in db.execute(f"PRAGMA table_info({tbl})")}
            if "address" not in cols:
                db.execute(f"ALTER TABLE {tbl} ADD COLUMN address TEXT NOT NULL DEFAULT ''")
    return db


def ensure_index(
    raw_dir: Path,
    index_path: Path,
    workers: int = os.cpu_count() or 4,
    max_size: int = 512 * 1024 * 1024,
    rescan: bool = False,
) -> sqlite3.Connection:
    """Incrementally sync raw_dir into index_path SQLite cache (fast stat-check when unchanged)."""
    t0 = time.time()
    raw_dir = raw_dir.resolve()
    if not raw_dir.is_dir():
        sys.exit(f"error: --raw directory not found: {raw_dir}")
    db = _open_db(index_path, create=True)
    if not rescan:
        missing_crc = db.execute(
            "SELECT 1 FROM assets WHERE class_id IN (?, ?, ?) AND sha1 = '' LIMIT 1",
            (CLASS_TEXTURE2D, CLASS_MESH, CLASS_MATERIAL),
        ).fetchone() is not None
        db_ver = db.execute("PRAGMA user_version").fetchone()[0]
        if missing_crc:
            print("[index] upgrading index to populate asset content CRC-32...")
            rescan = True
        elif db_ver < 2:
            print("[index] upgrading index to index MonoBehaviour text assets...")
            rescan = True
    if rescan:
        db.execute("PRAGMA user_version = 2")
    existing = {r[0]: (r[1], r[2], r[3]) for r in db.execute("SELECT rel_path, id, size, mtime FROM bundles")}

    jobs: list[tuple[str, str, int, float, str]] = []
    seen_rels: set[str] = set()
    skipped_unchanged = 0
    raw_prefix = str(raw_dir)
    if not raw_prefix.endswith(os.sep):
        raw_prefix += os.sep
    dir_stack: list[str] = [str(raw_dir)]
    while dir_stack:
        cur_dir = dir_stack.pop()
        try:
            entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        except OSError:
            continue
        subdirs: list[str] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append(entry.path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat(follow_symlinks=False)
                if st.st_size < 48:
                    continue
                rel = entry.path[len(raw_prefix):].replace("\\", "/")
                prev = existing.get(rel)
                if not rescan and prev and prev[1] == st.st_size and abs(prev[2] - st.st_mtime) < 1e-3:
                    seen_rels.add(rel)
                    skipped_unchanged += 1
                    continue
                with open(entry.path, "rb") as fh:
                    head = fh.read(64)
            except OSError:
                continue
            if head[:8] == SIG:
                if st.st_size > max_size:
                    continue
                kind = "bundle"
            elif _looks_like_serialized(head, st.st_size):
                kind = "serialized"
            else:
                continue
            seen_rels.add(rel)
            jobs.append((entry.path, rel, st.st_size, st.st_mtime, kind))
        dir_stack.extend(reversed(subdirs))

    removed = [old_rel for old_rel in existing if old_rel not in seen_rels]
    for old_rel in removed:
        bid = existing[old_rel][0]
        db.execute("DELETE FROM assets WHERE bundle_id=?", (bid,))
        db.execute("DELETE FROM cabs WHERE bundle_id=?", (bid,))
        db.execute("DELETE FROM bundles WHERE id=?", (bid,))

    has_addr = db.execute("SELECT 1 FROM bundles WHERE address != '' LIMIT 1").fetchone() is not None
    if not jobs and not removed and has_addr:
        return db

    print(f"[index] syncing {len(seen_rels)} Unity files ({len(jobs)} to scan, {skipped_unchanged} cached, {len(removed)} removed), workers={workers}")
    done = 0
    if jobs:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_scan_one_file, j) for j in jobs]
            for fut in as_completed(futs):
                rel, kind, size, mtime, assets, cabs = fut.result()
                cur = db.execute("SELECT id FROM bundles WHERE rel_path=?", (rel,)).fetchone()
                if cur:
                    bid = cur[0]
                    db.execute("UPDATE bundles SET kind=?, size=?, mtime=? WHERE id=?", (kind, size, mtime, bid))
                    db.execute("DELETE FROM assets WHERE bundle_id=?", (bid,))
                    db.execute("DELETE FROM cabs WHERE bundle_id=?", (bid,))
                else:
                    bid = db.execute(
                        "INSERT INTO bundles(rel_path, kind, size, mtime) VALUES (?, ?, ?, ?)", (rel, kind, size, mtime)
                    ).lastrowid
                if cabs:
                    db.executemany(
                        "INSERT INTO cabs(bundle_id, node_idx, cab_name, node_size, flags) VALUES (?, ?, ?, ?, ?)",
                        [(bid, *c) for c in cabs],
                    )
                if assets:
                    db.executemany(
                        "INSERT INTO assets(bundle_id, node_idx, path_id, class_id, subtype, name, container, byte_size, sha1) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [(bid, *a) for a in assets],
                    )
                done += 1
                if done % 200 == 0 or done == len(jobs):
                    print(f"  scanned {done}/{len(jobs)} ({time.time() - t0:.1f}s)")

    cmap, bmap, n_cats = load_all_catalogs(raw_dir)
    if n_cats:
        b_updates = []
        for bid, rel in db.execute("SELECT id, rel_path FROM bundles WHERE kind='bundle'"):
            addr = bmap.get(rel.rsplit("/", 1)[-1], "")
            if addr:
                b_updates.append((addr, bid))
        if b_updates:
            db.executemany("UPDATE bundles SET address=? WHERE id=?", b_updates)
        a_updates = []
        for rowid, cont in db.execute("SELECT rowid, container FROM assets WHERE container != ''"):
            addr = cmap.get(cont, "")
            if addr:
                a_updates.append((addr, rowid))
        if a_updates:
            db.executemany("UPDATE assets SET address=? WHERE rowid=?", a_updates)
        print(f"[index] parsed {n_cats} catalog*.bin -> mapped {len(b_updates)} bundles, {len(a_updates)} assets")

    db.commit()
    n_ta = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=?", (CLASS_TEXTASSET,)).fetchone()[0]
    n_tex = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=?", (CLASS_TEXTURE2D,)).fetchone()[0]
    n_mesg = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=? AND subtype='mesg'", (CLASS_TEXTASSET,)).fetchone()[0]
    n_qt = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=? AND subtype='qtable'", (CLASS_TEXTASSET,)).fetchone()[0]
    n_cab = db.execute("SELECT COUNT(*) FROM cabs").fetchone()[0]
    print(f"[index] synced in {time.time() - t0:.1f}s -> {index_path} | "
          f"TextAsset={n_ta} (mesg={n_mesg}, qtable={n_qt}), Texture2D={n_tex}, CABs={n_cab}")
    return db


# =============================================================================
# Export Text -> Single CSV
# =============================================================================
def _read_asset_raw(
    raw_dir: Path,
    rel_path: str,
    kind: str,
    node_idx: int,
    path_id: int,
    cache: dict,
    max_entries: int = 1,
) -> tuple[bytes, str]:
    p = raw_dir / rel_path
    if rel_path not in cache:
        while len(cache) >= max_entries:
            cache.pop(next(iter(cache)))
        if kind == "bundle":
            b = Bundle(p.read_bytes())
            cache[rel_path] = ("bundle", b, {ni: Serialized(pl) for ni, (pl, nd) in enumerate(zip(b.payloads, b.nodes)) if nd[2] & 4})
        else:
            with p.open("rb") as fh:
                meta_end = struct.unpack_from(">Q", fh.read(64), 32)[0]
                fh.seek(0)
                sf = Serialized(fh.read(meta_end), strict=False)
            cache[rel_path] = ("serialized", p, sf)
    entry = cache[rel_path]
    if entry[0] == "bundle":
        sf = entry[2][node_idx]
        idx = sf.path_to_idx.get(path_id)
        if idx is not None:
            return sf.raw(idx), sf.endian
    else:
        _, fp, sf = entry
        idx = sf.path_to_idx.get(path_id)
        if idx is not None:
            obj = sf.objects[idx]
            with fp.open("rb") as fh:
                fh.seek(sf.data_offset + obj["start"])
                return fh.read(obj["size"]), sf.endian
    raise FormatError(f"PathID {path_id} not found in {rel_path}")


def _load_speakers(db: sqlite3.Connection, raw_dir: Path, workers: int = 1) -> dict[tuple[str, str], str]:
    """Build {(msg_stem, uid_str): speaker_name} from AdvSpeakerDefine + *ScriptAsset MonoBehaviours."""
    spk_def_row = db.execute(
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
        "WHERE a.class_id=? AND a.name='AdvSpeakerDefine' LIMIT 1",
        (CLASS_TEXTASSET,),
    ).fetchone()
    if spk_def_row is None:
        return {}
    raw_obj, endian = _read_asset_raw(raw_dir, *spk_def_row, {})
    _, sc, _, _ = parse_textasset(raw_obj, endian)
    speaker_map = parse_adv_speaker_define(sc)
    if not speaker_map:
        return {}
    scr_rows = db.execute(
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
        "WHERE a.class_id=? AND a.subtype='script' ORDER BY b.rel_path",
        (CLASS_MONOBEHAVIOUR,),
    ).fetchall()
    by_rel: dict[str, list[tuple[str, str, int, int]]] = collections.defaultdict(list)
    for row in scr_rows:
        by_rel[row[0]].append(row)

    def _scan_rel(items: list[tuple[str, str, int, int]]) -> list[tuple[tuple[str, str], str]]:
        local_cache: dict = {}
        found: list[tuple[tuple[str, str], str]] = []
        for rel, kind, ni, pid in items:
            try:
                raw_mb, mb_endian = _read_asset_raw(raw_dir, rel, kind, ni, pid, local_cache)
                msg_file, spk = extract_script_speakers(raw_mb, speaker_map, mb_endian)
                for uid_s, sname in spk.items():
                    found.append(((msg_file, uid_s), sname))
            except Exception:
                continue
        return found

    speakers: dict[tuple[str, str], str] = {}
    groups = list(by_rel.values())
    if workers > 1 and len(groups) > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for pairs in pool.map(_scan_rel, groups):
                for k, v in pairs:
                    speakers[k] = v
    else:
        for grp in groups:
            for k, v in _scan_rel(grp):
                speakers[k] = v
    return speakers


def _do_export_text(db: sqlite3.Connection, args: argparse.Namespace, out_csv: Path) -> None:
    qtable_allow = set(x.strip() for x in args.qtable.split(",") if x.strip()) if args.qtable else set()
    mb_allow = set(x.strip() for x in args.mb.split(",") if x.strip()) if args.mb else set()

    old_tr: dict[tuple[str, str, str], tuple[str, str]] = {}
    if out_csv.is_file() and not args.fresh:
        with out_csv.open("r", encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                prev_tr = r.get("translation", "")
                if prev_tr or r.get("notes"):
                    old_tr[(r["handler"], r["asset"], r["entry_id"])] = (prev_tr or "", r.get("notes", ""))

    speakers = _load_speakers(db, args.raw, workers=args.workers)
    if speakers:
        print(f"[export-text] resolved {len(speakers)} exact speaker mappings from script assets")

    mb_ph = ",".join("?" for _ in MB_SUBTYPES)
    if MB_SUBTYPES:
        query = (
            "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.subtype, a.name, a.sha1 "
            "FROM assets a JOIN bundles b ON a.bundle_id=b.id "
            "WHERE (a.class_id=? AND a.subtype IN ('mesg', 'json', 'qtable')) "
            f"   OR (a.class_id=? AND a.subtype IN ({mb_ph})) "
            "ORDER BY a.subtype, a.name, b.rel_path"
        )
        rows_db = db.execute(query, (CLASS_TEXTASSET, CLASS_MONOBEHAVIOUR, *MB_SUBTYPES)).fetchall()
    else:
        query = (
            "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.subtype, a.name, a.sha1 "
            "FROM assets a JOIN bundles b ON a.bundle_id=b.id "
            "WHERE a.class_id=? AND a.subtype IN ('mesg', 'json', 'qtable') "
            "ORDER BY a.subtype, a.name, b.rel_path"
        )
        rows_db = db.execute(query, (CLASS_TEXTASSET,)).fetchall()
    grouped: dict[tuple[str, str, str], list[tuple]] = collections.OrderedDict()
    for r in rows_db:
        rel, kind, ni, pid, sub, name, sha1 = r
        if sub == "qtable" and not args.include_all_qtables and name not in qtable_allow:
            continue
        if sub in MB_SUBTYPES and not args.include_all_mbs and name.split("#", 1)[0] not in mb_allow:
            continue
        grouped.setdefault((sub, name, sha1), []).append(r)

    # Group unique text assets by rel_path so each bundle is read/decompressed once
    by_rel: dict[str, list[tuple[tuple[str, str, str], str, str, int, int]]] = collections.defaultdict(list)
    for key, copies in grouped.items():
        rel, kind, ni, pid, _, _, _ = copies[0]
        by_rel[rel].append((key, rel, kind, ni, pid))

    def _extract_rel(items: list[tuple[tuple[str, str, str], str, str, int, int]]) -> dict[tuple[str, str, str], list[tuple[str, str, str]]]:
        local_cache: dict = {}
        out_map: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
        for key, rel, kind, ni, pid in items:
            sub, name, _ = key
            raw_obj, endian = _read_asset_raw(args.raw, rel, kind, ni, pid, local_cache)
            if sub in MB_SUBTYPES:
                out_map[key] = mb_extract(sub, raw_obj, endian)
                continue
            _, script, _, _ = parse_textasset(raw_obj, endian)
            if sub == "mesg":
                out_map[key] = mesg_extract(name, script)
            elif sub == "json":
                out_map[key] = json_extract(script)
            else:
                out_map[key] = qtable_extract(script)
        return out_map

    extracted_by_key: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
    groups = list(by_rel.values())
    if args.workers > 1 and len(groups) > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for part in pool.map(_extract_rel, groups):
                extracted_by_key.update(part)
    else:
        for grp in groups:
            extracted_by_key.update(_extract_rel(grp))

    csv_rows: list[dict[str, str]] = []
    for key in grouped:
        sub, name, _ = key
        handler = "mb" if sub in MB_SUBTYPES else sub
        stem = re.sub(r"_ja$", "", name.split("@")[0])
        for eid, ekind, txt in extracted_by_key[key]:
            tr, notes = old_tr.get((handler, name, eid), ("", ""))
            spk = speakers.get((stem, eid), "") if handler == "mesg" else ""
            csv_rows.append(
                {
                    "handler": handler,
                    "asset": name,
                    "entry_id": eid,
                    "kind": ekind,
                    "speaker": spk,
                    "text": txt,
                    "translation": tr,
                    "notes": notes,
                }
            )

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["handler", "asset", "entry_id", "kind", "speaker", "text", "translation", "notes"])
        w.writeheader()
        w.writerows(csv_rows)
    print(f"[export-text] wrote {len(csv_rows)} rows ({len(grouped)} unique text assets) -> {out_csv}")


# =============================================================================
# Translation Validation (non-blocking warnings during build)
# =============================================================================
def _check_csv_rows(rows: list[dict[str, str]], ignore_tokens: tuple[str, ...] = ()) -> None:
    """Print non-blocking warnings for placeholder count mismatch, >3-line story dialogue, and extra \n in non-story entries."""
    story_assets = {r.get("asset", "") for r in rows if (r.get("speaker") or "").strip()}
    warns = 0
    for r in rows:
        tr_raw = r.get("translation", "")
        tr = (tr_raw or "").replace("\r\n", "\n").replace("\r", "\n")
        if not tr.strip():
            continue
        src_raw = r.get("text", "")
        src = (src_raw or "").replace("\r\n", "\n").replace("\r", "\n")
        asset = r.get("asset", "")
        eid = r.get("entry_id", "")

        a = collections.Counter(MESG_LOCK_RE.findall(src))
        b = collections.Counter(MESG_LOCK_RE.findall(tr))
        for tk in ignore_tokens:
            a.pop(tk, None)
            b.pop(tk, None)
        if a != b:
            diffs = [
                f"{tk!r} (text={a[tk]} != translation={b[tk]})"
                for tk in sorted(set(a) | set(b))
                if a[tk] != b[tk]
            ]
            warns += 1
            print(f"  WARN (placeholder): {asset}#{eid}: {', '.join(diffs)}")

        if asset in story_assets:
            n_lines = tr.count("\n") + 1
            if n_lines > 3:
                warns += 1
                preview = " / ".join(tr.split("\n"))
                if len(preview) > 60:
                    preview = preview[:60] + "..."
                print(f"  WARN (>3 lines): {asset}#{eid} ({n_lines} lines): {preview}")
        else:
            c_src_nl, c_tr_nl = src.count("\n"), tr.count("\n")
            if c_tr_nl > c_src_nl:
                warns += 1
                print(f"  WARN (extra \\n): {asset}#{eid}: text={c_src_nl} < translation={c_tr_nl}")
    if warns:
        print(f"[import] warning: {warns} translation check warning(s) (imported anyway)")


# =============================================================================
# Export Texture2D -> PNG (Alpha8, RGB24, RGBA32, DXT1, DXT5)
# =============================================================================
def _safe_filename(s: str) -> str:
    return re.sub(r'[<>:"/\\|?*]+', "_", s).strip(" .") or "_unnamed"




def _do_export_tex(db: sqlite3.Connection, args: argparse.Namespace, out_dir: Path) -> None:
    _need_imaging()
    q = (
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.name, a.sha1 "
        "FROM assets a JOIN bundles b ON a.bundle_id=b.id WHERE a.class_id=?"
    )
    params: list = [CLASS_TEXTURE2D]
    if args.filter:
        q += " AND (a.name LIKE ? OR a.address LIKE ? OR b.address LIKE ?)"
        pat = f"%{args.filter}%"
        params.extend([pat, pat, pat])
    rows = db.execute(q + " ORDER BY a.name, a.sha1, b.rel_path", params).fetchall()

    # Deduplicate identical copies sharing (safe_name, content_crc)
    unique_rows = []
    seen_nc: set[tuple[str, str]] = set()
    for r in rows:
        key = (_safe_filename(r[4]).lower(), r[5].lower())
        if key not in seen_nc:
            seen_nc.add(key)
            unique_rows.append(r)

    out_dir.mkdir(parents=True, exist_ok=True)
    by_rel: dict[str, list[tuple]] = collections.defaultdict(list)
    for row in unique_rows:
        by_rel[row[0]].append(row)

    def _export_tex_rel(items: list[tuple]) -> tuple[int, int, list[str]]:
        local_cache: dict = {}
        ok_n = skip_n = 0
        logs: list[str] = []
        for rel, kind, ni, pid, name, crc8 in items:
            raw_obj, endian = _read_asset_raw(args.raw, rel, kind, ni, pid, local_cache)
            ti = Texture2DInfo(raw_obj, endian)
            if ti.width == 0 or ti.height == 0:
                skip_n += 1
                continue
            if ti.image_data:
                px = ti.image_data
            elif ti.stream_path:
                if kind == "bundle":
                    b = local_cache[rel][1]
                    ress_name = ti.stream_path.rsplit("/", 1)[-1].encode("utf-8")
                    ress_data = next((pl for pl, nd in zip(b.payloads, b.nodes) if nd[3].endswith(ress_name)), None)
                    if ress_data is None:
                        skip_n += 1; continue
                    px = ress_data[ti.stream_offset : ti.stream_offset + ti.stream_size]
                else:
                    ress_p = (args.raw / rel).parent / Path(ti.stream_path).name
                    if not ress_p.is_file():
                        skip_n += 1; continue
                    with ress_p.open("rb") as fh:
                        fh.seek(ti.stream_offset)
                        px = fh.read(ti.stream_size)
            else:
                skip_n += 1; continue
            try:
                img = decode_texture2d_to_image(ti, px)
            except FormatError as ex:
                logs.append(f"  skip {name} (pid={pid}): {ex}")
                skip_n += 1
                continue

            out_png = out_dir / f"{_safe_filename(name)}#{crc8}.png"
            img.save(out_png, compress_level=1)
            ok_n += 1
            logs.append(f"  exported {out_png.name} ({ti.width}x{ti.height}, fmt={ti.tex_format}, gobs={ti.gobs_per_block})")
        return ok_n, skip_n, logs

    ok = skipped = 0
    groups = list(by_rel.values())
    if args.workers > 1 and len(groups) > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for ok_n, skip_n, logs in pool.map(_export_tex_rel, groups):
                ok += ok_n
                skipped += skip_n
                for line in logs:
                    print(line)
    else:
        for grp in groups:
            ok_n, skip_n, logs = _export_tex_rel(grp)
            ok += ok_n
            skipped += skip_n
            for line in logs:
                print(line)
    print(f"[export-tex] done: {ok} exported, {skipped} skipped -> {out_dir}")




# =============================================================================
# Export Mesh -> glTF 2.0 (.glb) with Skeleton, BlendShapes & Linked Textures
# =============================================================================
def _do_export_mesh(db: sqlite3.Connection, args: argparse.Namespace, out_dir: Path) -> None:
    import io
    _need_imaging()
    q = (
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.name, a.sha1 "
        "FROM assets a JOIN bundles b ON a.bundle_id=b.id WHERE a.class_id=?"
    )
    params: list = [CLASS_MESH]
    if args.filter:
        q += " AND (a.name LIKE ? OR a.address LIKE ? OR b.address LIKE ?)"
        pat = f"%{args.filter}%"
        params.extend([pat, pat, pat])
    rows = db.execute(q + " ORDER BY a.name, a.sha1, b.rel_path", params).fetchall()

    unique_rows = []
    seen_nc: set[tuple[str, str]] = set()
    for r in rows:
        key = (_safe_filename(r[4]).lower(), r[5].lower())
        if key not in seen_nc:
            seen_nc.add(key)
            unique_rows.append(r)

    # Sort by rel_path so each bundle is read/decompressed once
    unique_rows.sort(key=lambda r: (r[0], r[2], r[3]))
    out_dir.mkdir(parents=True, exist_ok=True)
    cache: dict = {}
    ext_cache: dict = {}
    tex_png_cache: dict[tuple[str, int, int, int], tuple[str, bytes] | None] = {}
    ok = skipped = 0
    for rel, kind, ni, pid, name, crc8 in unique_rows:
        raw_obj, endian = _read_asset_raw(args.raw, rel, kind, ni, pid, cache)
        mi = MeshInfo(raw_obj, endian)
        if mi.vertex_count == 0 or mi.mesh_compression != 0:
            print(f"  skip {name} (pid={pid}): empty or compressed (comp={mi.mesh_compression})")
            skipped += 1
            continue

        entry = cache[rel]
        cur_bundle = entry[1] if entry[0] == "bundle" else None
        cur_sf = entry[2][ni] if entry[0] == "bundle" else entry[2]
        ress_bytes = None
        if mi.stream_size > 0 and mi.stream_path:
            if cur_bundle is not None:
                rname = mi.stream_path.rsplit("/", 1)[-1].encode("utf-8")
                ress_bytes = next((pl for pl, nd in zip(cur_bundle.payloads, cur_bundle.nodes) if nd[3].endswith(rname)), None)
            else:
                rp = (args.raw / rel).parent / Path(mi.stream_path).name
                if rp.is_file():
                    ress_bytes = rp.read_bytes()

        bones_tids, mat_pptrs, go_names, transforms = _find_mesh_context(cur_sf, pid)

        # Resolve linked Materials -> BaseColor Texture2D PNGs (same-bundle or cross-bundle via cabs)
        mat_textures: list[tuple[str, bytes | None]] = []
        for mfid, mpid in mat_pptrs:
            mres = _resolve_external_pptr(db, args.raw, cur_sf, mfid, mpid, ext_cache)
            if mres is None:
                mat_textures.append((f"Mat_{mpid}", None))
                continue
            mraw, mend, mrel, mkind, _ = mres
            mname, texenvs = _parse_material_texenvs(mraw, mend)
            m_sf = cur_sf if mfid == 0 else ext_cache[mrel][2][0]
            m_b = cur_bundle if mfid == 0 else (ext_cache[mrel][1] if ext_cache[mrel][0] == "bundle" else None)
            m_rel_use = rel if mfid == 0 else mrel
            m_kind_use = kind if mfid == 0 else mkind

            # Prefer main albedo property
            albedo_env = None
            for pref in ("_BaseColorRGB", "_BaseMap", "_MainTex", "_ColorTex"):
                albedo_env = next((te for te in texenvs if te[0] == pref), None)
                if albedo_env is not None:
                    break
            if albedo_env is None and texenvs:
                albedo_env = texenvs[0]

            png_bytes = None
            if albedo_env is not None:
                _, tfid, tpid = albedo_env
                tkey = (m_rel_use, ni if mfid == 0 else 0, tfid, tpid)
                if tkey not in tex_png_cache:
                    dec = _decode_texture_for_pptr(db, args.raw, m_rel_use, m_kind_use, m_sf, m_b, tfid, tpid, ext_cache)
                    if dec is not None:
                        img, tname, _, _ = dec
                        buf = io.BytesIO()
                        img.save(buf, format="PNG", compress_level=1)
                        tex_png_cache[tkey] = (tname, buf.getvalue())
                    else:
                        tex_png_cache[tkey] = None
                cached_tex = tex_png_cache[tkey]
                if cached_tex is not None:
                    tname, png_bytes = cached_tex
                    if args.with_tex:
                        tex_dir = out_dir / "textures"
                        tex_dir.mkdir(parents=True, exist_ok=True)
                        out_tex_p = tex_dir / f"{_safe_filename(tname)}.png"
                        if not out_tex_p.exists():
                            out_tex_p.write_bytes(png_bytes)
            mat_textures.append((mname, png_bytes))

        out_glb = out_dir / f"{_safe_filename(name)}#{crc8}.glb"
        try:
            export_mesh_to_glb(mi, ress_bytes, out_glb, bones_tids, go_names, transforms, mat_textures)
            ok += 1
            print(f"  exported {out_glb.name} (v={mi.vertex_count}, sub={len(mi.submeshes)}, bones={mi.num_bones}, shapes={len(mi.shape_channels)}, mats={len(mat_textures)})")
        except Exception as ex:
            print(f"  skip {name} (pid={pid}): {ex}")
            skipped += 1
    print(f"[export-mesh] done: {ok} exported, {skipped} skipped -> {out_dir}")


# =============================================================================
# Export Material -> JSON (.mat.json)
# =============================================================================
def _do_export_mat(db: sqlite3.Connection, args: argparse.Namespace, out_dir: Path) -> None:
    q = (
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.name, a.sha1 "
        "FROM assets a JOIN bundles b ON a.bundle_id=b.id WHERE a.class_id=?"
    )
    params: list = [CLASS_MATERIAL]
    if args.filter:
        q += " AND (a.name LIKE ? OR a.address LIKE ? OR b.address LIKE ?)"
        pat = f"%{args.filter}%"
        params.extend([pat, pat, pat])
    rows = db.execute(q + " ORDER BY a.name, a.sha1, b.rel_path", params).fetchall()

    unique_rows = []
    seen_nc: set[tuple[str, str]] = set()
    for r in rows:
        key = (_safe_filename(r[4]).lower(), r[5].lower())
        if key not in seen_nc:
            seen_nc.add(key)
            unique_rows.append(r)

    out_dir.mkdir(parents=True, exist_ok=True)
    by_rel: dict[str, list[tuple]] = collections.defaultdict(list)
    for row in unique_rows:
        by_rel[row[0]].append(row)

    def _export_mat_rel(items: list[tuple]) -> tuple[int, list[str]]:
        local_cache: dict = {}
        tex_names_cache: dict[tuple[str, int], dict[int, str]] = {}
        ok_n = 0
        logs: list[str] = []
        for rel, kind, ni, pid, name, crc8 in items:
            raw_obj, endian = _read_asset_raw(args.raw, rel, kind, ni, pid, local_cache)
            mi = MaterialInfo(raw_obj, endian)
            tk = (rel, ni)
            if tk not in tex_names_cache:
                entry = local_cache[rel]
                cur_sf = entry[2][ni] if entry[0] == "bundle" else entry[2]
                tmap: dict[int, str] = {}
                for i, o in enumerate(cur_sf.objects):
                    if o["class_id"] == CLASS_TEXTURE2D:
                        t_raw = cur_sf.raw(i)
                        if len(t_raw) >= 4:
                            tn = struct.unpack_from(cur_sf.endian + "I", t_raw, 0)[0]
                            tmap[o["path_id"]] = t_raw[4 : 4 + tn].decode("utf-8", "replace")
                tex_names_cache[tk] = tmap
            out_json = out_dir / f"{_safe_filename(name)}#{crc8}.mat.json"
            out_json.write_text(json.dumps(mi.to_dict(tex_names_cache[tk]), indent=2, ensure_ascii=False), encoding="utf-8")
            ok_n += 1
            logs.append(f"  exported {out_json.name} (colors={len(mi.colors)}, floats={len(mi.floats)}, tex={len(mi.texenvs)})")
        return ok_n, logs

    ok = 0
    groups = list(by_rel.values())
    if args.workers > 1 and len(groups) > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for ok_n, logs in pool.map(_export_mat_rel, groups):
                ok += ok_n
                for line in logs:
                    print(line)
    else:
        for grp in groups:
            ok_n, logs = _export_mat_rel(grp)
            ok += ok_n
            for line in logs:
                print(line)
    print(f"[export-mat] done: {ok} exported -> {out_dir}")


def cmd_export(args: argparse.Namespace) -> None:
    raw_types = [t.strip().lower() for t in args.type.split(",") if t.strip()]
    valid = {"text", "tex", "mesh", "mat", "all"}
    bad = [t for t in raw_types if t not in valid]
    if not raw_types or bad:
        sys.exit(f"error: invalid --type {args.type!r} (choose comma-separated from: text, tex, mesh, mat, all)")
    types = ["text", "tex", "mesh", "mat"] if "all" in raw_types else list(dict.fromkeys(raw_types))

    db = ensure_index(args.raw, args.index, workers=args.workers, rescan=args.rescan)
    out_root: Path = args.output
    if "text" in types:
        out_csv = out_root if (len(types) == 1 and out_root.suffix.lower() == ".csv") else (out_root / "text.csv")
        _do_export_text(db, args, out_csv)
    if "tex" in types:
        _do_export_tex(db, args, out_root / "textures")
    if "mesh" in types:
        _do_export_mesh(db, args, out_root / "meshes")
    if "mat" in types:
        _do_export_mat(db, args, out_root / "materials")


# =============================================================================
# Build: Unified Inputs (-i) -> LayeredFS romfs
# =============================================================================
def _expand_inputs(inputs: list[str]) -> tuple[list[Path], list[Path], list[Path], list[Path]]:
    """Classify mixed file/directory inputs by extension whitelist (.csv, .png, .glb, .mat.json)."""
    csv_files: list[Path] = []
    tex_files: list[Path] = []
    mesh_files: list[Path] = []
    mat_files: list[Path] = []

    raw_items: list[Path] = []
    for item in inputs:
        for part in item.split(","):
            part = part.strip()
            if part:
                raw_items.append(Path(part))

    for p in raw_items:
        if not p.exists():
            sys.exit(f"error: input path not found: {p}")
        files = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file())
        for f in files:
            name_l = f.name.lower()
            if name_l.endswith(".csv"):
                csv_files.append(f)
            elif name_l.endswith(".png"):
                tex_files.append(f)
            elif name_l.endswith(".glb"):
                mesh_files.append(f)
            elif name_l.endswith(".mat.json"):
                mat_files.append(f)

    def dedup(lst: list[Path]) -> list[Path]:
        seen: set[Path] = set()
        out: list[Path] = []
        for x in lst:
            rx = x.resolve()
            if rx not in seen:
                seen.add(rx)
                out.append(x)
        return out

    return dedup(csv_files), dedup(tex_files), dedup(mesh_files), dedup(mat_files)


def _build_asset_lookup(db: sqlite3.Connection, class_id: int) -> dict[tuple[str, str], list[tuple[str, int]]]:
    """Build O(1) lookup table for (<name>, <crc8>)."""
    by_name_crc: dict[tuple[str, str], list[tuple[str, int]]] = collections.defaultdict(list)
    for rel, pid, name, crc8 in db.execute(
        "SELECT b.rel_path, a.path_id, a.name, a.sha1 "
        "FROM assets a JOIN bundles b ON a.bundle_id=b.id WHERE a.class_id=?",
        (class_id,),
    ):
        by_name_crc[(_safe_filename(name).lower(), crc8.lower())].append((rel, pid))
    return by_name_crc


def _match_asset_rows(
    lookup: dict[tuple[str, str], list[tuple[str, int]]],
    path: Path,
) -> list[tuple[str, int]]:
    """Strictly match <name>#<8-hex-crc>."""
    stem = path.name[:-9] if path.name.lower().endswith(".mat.json") else path.stem
    m_crc = re.fullmatch(r"(.+)#([0-9a-fA-F]{8})", stem)
    if not m_crc:
        return []
    return lookup.get((m_crc.group(1).lower(), m_crc.group(2).lower()), [])


CSV_REQUIRED_COLS = ("handler", "asset", "entry_id", "translation")


def _filter_valid_csvs(csv_files: list[Path]) -> list[Path]:
    """Sort CSVs by filename and keep only those containing all required translation header columns."""
    valid: list[Path] = []
    for csv_path in sorted(csv_files, key=lambda p: (p.name.lower(), str(p).lower())):
        try:
            with csv_path.open("r", encoding="utf-8", newline="") as fh:
                reader = csv.reader(fh)
                header = next(reader, None)
        except (OSError, UnicodeDecodeError):
            continue
        if not header:
            continue
        field_set = {c.strip() for c in header}
        if all(c in field_set for c in CSV_REQUIRED_COLS):
            valid.append(csv_path)
    return valid


def _collect_overrides(
    db: sqlite3.Connection,
    csv_files: list[Path],
    tex_files: list[Path],
    mesh_files: list[Path],
    mat_files: list[Path],
    ignore_tokens: tuple[str, ...] = (),
):
    plans: dict[str, dict] = {}
    bundle_kinds = {r[0]: r[1] for r in db.execute("SELECT rel_path, kind FROM bundles")}

    def ensure(rel: str) -> dict:
        if rel not in plans:
            plans[rel] = {"kind": bundle_kinds[rel], "text": {}, "mb": {}, "tex": {}, "mesh": {}, "mat": {}}
        return plans[rel]

    text_targets: dict[tuple[str, str], list[tuple[str, int, str]]] = collections.defaultdict(list)
    if csv_files:
        for rel, pid, sub, name in db.execute(
            "SELECT b.rel_path, a.path_id, a.subtype, a.name FROM assets a JOIN bundles b ON a.bundle_id=b.id "
            "WHERE a.class_id=? AND a.subtype IN ('mesg', 'json', 'qtable')",
            (CLASS_TEXTASSET,),
        ):
            text_targets[(sub, name)].append((rel, pid, sub))
        if MB_SUBTYPES:
            mb_ph = ",".join("?" for _ in MB_SUBTYPES)
            for rel, pid, sub, name in db.execute(
                "SELECT b.rel_path, a.path_id, a.subtype, a.name FROM assets a JOIN bundles b ON a.bundle_id=b.id "
                f"WHERE a.class_id=? AND a.subtype IN ({mb_ph})",
                (CLASS_MONOBEHAVIOUR, *MB_SUBTYPES),
            ):
                text_targets[("mb", name)].append((rel, pid, sub))

    merged_rows: dict[tuple[str, str, str], dict[str, str]] = {}

    for csv_path in csv_files:
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for r in reader:
                handler = (r.get("handler") or "").strip()
                asset = (r.get("asset") or "").strip()
                eid = (r.get("entry_id") or "").strip()
                if not handler or not asset or not eid:
                    continue
                tr = (r.get("translation") or "").replace("\r\n", "\n").replace("\r", "\n")
                if not tr.strip():
                    continue
                merged_rows[(handler, asset, eid)] = {
                    "handler": handler,
                    "asset": asset,
                    "entry_id": eid,
                    "speaker": r.get("speaker") or "",
                    "text": r.get("text") or "",
                    "translation": tr,
                }

    if len(csv_files) > 1:
        print(f"[import] merged {len(csv_files)} csv files ({len(merged_rows)} translated entries)")

    if merged_rows:
        _check_csv_rows(list(merged_rows.values()), ignore_tokens)
        for (handler, asset, eid), r in merged_rows.items():
            tr = r["translation"]
            for rel, pid, sub in text_targets.get((handler, asset), ()):
                if rel not in bundle_kinds:
                    continue
                p = ensure(rel)
                if handler == "mb":
                    t_entry = p["mb"].setdefault(pid, (sub, asset, {}))
                else:
                    t_entry = p["text"].setdefault(pid, (handler, asset, {}))
                t_entry[2][eid] = tr

    for kind_key, cid, files in (
        ("tex", CLASS_TEXTURE2D, tex_files),
        ("mesh", CLASS_MESH, mesh_files),
        ("mat", CLASS_MATERIAL, mat_files),
    ):
        if not files:
            continue
        lookup = _build_asset_lookup(db, cid)
        for fp in files:
            matches = _match_asset_rows(lookup, fp)
            if not matches:
                print(f"  WARN: {kind_key} not found or invalid name (expected <name>#<crc8>, skipped): {fp}")
                continue
            for rel, pid in matches:
                prev = ensure(rel)[kind_key].get(pid)
                if prev is not None and prev != fp:
                    sys.exit(f"error: duplicate {kind_key} override for {rel}#{pid}: {prev} vs {fp}")
                ensure(rel)[kind_key][pid] = fp
    return plans


def _plan_fingerprint(plan: dict) -> str:
    h = hashlib.sha256()
    for pid, (handler, asset, edits) in sorted(plan["text"].items()):
        h.update(f"T:{pid}:{handler}:{asset}".encode())
        for k, v in sorted(edits.items()):
            h.update(f"{k}={v}\0".encode())
    for pid, (sub, asset, edits) in sorted(plan["mb"].items()):
        h.update(f"B:{pid}:{sub}:{asset}".encode())
        for k, v in sorted(edits.items()):
            h.update(f"{k}={v}\0".encode())
    for pid, pth in sorted(plan["tex"].items()):
        st = pth.stat()
        h.update(f"X:{pid}:{pth.name}:{st.st_size}:{st.st_mtime_ns}".encode())
    for pid, pth in sorted(plan["mesh"].items()):
        st = pth.stat()
        h.update(f"M:{pid}:{pth.name}:{st.st_size}:{st.st_mtime_ns}".encode())
    for pid, pth in sorted(plan["mat"].items()):
        st = pth.stat()
        h.update(f"A:{pid}:{pth.name}:{st.st_size}:{st.st_mtime_ns}".encode())
    return h.hexdigest()


def _build_one_target(
    raw_dir: Path,
    out_dir: Path,
    rel: str,
    plan: dict,
    modes: tuple[str, ...],
    ignore_tokens: tuple[str, ...],
    tex_cache: tuple[dict, threading.Lock],
) -> tuple[str, int, list[str]]:
    src_path = raw_dir / rel
    out_path = out_dir / rel
    orig_bytes = src_path.read_bytes()
    is_bundle = plan["kind"] == "bundle"

    if is_bundle:
        b = Bundle(orig_bytes)
        sfs = {ni: Serialized(pl) for ni, (pl, nd) in enumerate(zip(b.payloads, b.nodes)) if nd[2] & 4}
        ress_ni = next((ni for ni, nd in enumerate(b.nodes) if nd[3].endswith(b".resS")), None)
        ress_buf = bytearray(b.payloads[ress_ni]) if ress_ni is not None else None
        ress_dirty = False
    else:
        b = None
        sfs = {0: Serialized(orig_bytes)}
        ress_path_src = src_path.with_name(src_path.name + ".resS")
        ress_ni = None
        ress_buf = bytearray(ress_path_src.read_bytes()) if ress_path_src.is_file() else None
        ress_dirty = False

    def _alloc_ress(orig_off: int, orig_sz: int, payload: bytes) -> int:
        nonlocal ress_dirty
        assert ress_buf is not None
        if len(payload) <= orig_sz:
            new_off = orig_off
            ress_buf[new_off : new_off + len(payload)] = payload
        else:
            pad_len = _align(len(ress_buf), 16) - len(ress_buf)
            if pad_len:
                ress_buf.extend(b"\0" * pad_len)
            new_off = len(ress_buf)
            ress_buf.extend(payload)
        ress_dirty = True
        return new_off

    repl: dict[int, dict[int, bytes]] = collections.defaultdict(dict)
    changes = 0
    warns_out: list[str] = []

    for ni, sf in sfs.items():
        for idx, obj in enumerate(sf.objects):
            pid = obj["path_id"]
            cid = obj["class_id"]
            if cid == CLASS_MATERIAL and pid in plan["mat"]:
                mat_info = MaterialInfo(sf.raw(idx), sf.endian)
                mat_json = json.loads(plan["mat"][pid].read_text("utf-8"))
                new_mat = mat_info.patch_from_dict(mat_json)
                if new_mat != sf.raw(idx):
                    repl[ni][idx] = new_mat
                    changes += 1
            elif cid == CLASS_TEXTASSET and pid in plan["text"]:
                handler, asset, edits = plan["text"][pid]
                _, sc, _, _ = parse_textasset(sf.raw(idx), sf.endian)
                if handler == "mesg":
                    new_sc, n_app, warns = mesg_patch(asset, sc, edits, ignore_tokens)
                    for w in warns[:5]:
                        warns_out.append(f"  WARN: {w}")
                elif handler == "json":
                    new_sc, n_app = json_patch(sc, edits)
                else:
                    new_sc, n_app = qtable_patch(sc, edits)
                if n_app > 0 and new_sc != sc:
                    repl[ni][idx] = replace_textasset_script(sf.raw(idx), new_sc, sf.endian)
                    changes += n_app
            elif cid == CLASS_MONOBEHAVIOUR and pid in plan["mb"]:
                sub, _, edits = plan["mb"][pid]
                new_obj, n_app = mb_patch(sub, sf.raw(idx), edits, sf.endian)
                if n_app > 0 and new_obj != sf.raw(idx):
                    repl[ni][idx] = new_obj
                    changes += n_app
            elif cid == CLASS_MESH and pid in plan["mesh"]:
                mi = MeshInfo(sf.raw(idx), sf.endian)
                bones_tids, _, go_names, transforms = _find_mesh_context(sf, pid)
                bone_names = [go_names.get(transforms[tid][0], "") for tid in bones_tids if tid in transforms] if bones_tids else None
                if mi.stream_path and ress_buf is not None:
                    new_obj, _ = patch_mesh_from_glb(
                        plan["mesh"][pid],
                        mi,
                        bone_names,
                        mi.stream_path,
                        0,
                        ress_alloc=lambda vb, o=mi.stream_offset, s=mi.stream_size: _alloc_ress(o, s, vb),
                    )
                else:
                    new_obj, _ = patch_mesh_from_glb(plan["mesh"][pid], mi, bone_names, "", 0)
                repl[ni][idx] = new_obj
                changes += 1
            elif cid == CLASS_TEXTURE2D and pid in plan["tex"]:
                ti = Texture2DInfo(sf.raw(idx), sf.endian)
                if ti.stream_path and ress_buf is not None:
                    new_obj, _ = encode_png_for_texture2d(
                        plan["tex"][pid],
                        ti,
                        ti.stream_path,
                        0,
                        ress_alloc=lambda px, o=ti.stream_offset, s=ti.stream_size: _alloc_ress(o, s, px),
                        tex_cache=tex_cache,
                    )
                else:
                    new_obj, _ = encode_png_for_texture2d(
                        plan["tex"][pid],
                        ti,
                        "",
                        0,
                        tex_cache=tex_cache,
                    )
                repl[ni][idx] = new_obj
                changes += 1

    if changes == 0:
        return rel, 0, warns_out

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if is_bundle:
        assert b is not None
        payloads = list(b.payloads)
        for ni, rmap in repl.items():
            payloads[ni] = sfs[ni].with_objects(rmap)
        if ress_dirty and ress_ni is not None and ress_buf is not None:
            payloads[ress_ni] = bytes(ress_buf)
        forge, extra, pre_assembled = match_crc(b, payloads, orig_bytes, modes) if modes else (None, None, None)
        new_bundle = pre_assembled if pre_assembled is not None else b.assemble(payloads, forge, extra or b"")[0]
        out_path.write_bytes(new_bundle)
    else:
        out_path.write_bytes(sfs[0].with_objects(repl[0]))
        if ress_dirty and ress_buf is not None:
            out_path.with_name(out_path.name + ".resS").write_bytes(bytes(ress_buf))

    return rel, changes, warns_out


def cmd_import(args: argparse.Namespace) -> None:
    csv_files, tex_files, mesh_files, mat_files = _expand_inputs(args.input)
    csv_files = _filter_valid_csvs(csv_files)
    if not csv_files and not tex_files and not mesh_files and not mat_files:
        sys.exit("error: no valid overrides found in -i/--input (.csv, .png, .glb, .mat.json)")
    t0 = time.time()
    db = ensure_index(args.raw, args.index, workers=args.workers, rescan=args.rescan)
    build_cache: dict[str, str] = (
        json.loads(args.cache.read_text("utf-8")) if (args.cache and args.cache.is_file()) else {}
    )
    modes = {"both": ("data", "file"), "data": ("data",), "file": ("file",), "none": ()}[args.match_crc]
    ignore_tokens = ("$[僕]",) if args.not_check_pronoun else ()

    print(f"[import] inputs: {len(csv_files)} csv, {len(tex_files)} png, {len(mesh_files)} glb, {len(mat_files)} mat")
    if csv_files:
        print(f"[import] csv files: {', '.join(p.name for p in csv_files)}")
    plans = _collect_overrides(db, csv_files, tex_files, mesh_files, mat_files, ignore_tokens)
    print(f"[import] {len(plans)} target Unity file(s) with edits")
    built = skipped_cached = 0
    pending: list[tuple[str, dict, str]] = []
    for rel, plan in plans.items():
        fp = _plan_fingerprint(plan)
        out_path = args.output / rel
        if args.cache and not args.force and build_cache.get(rel) == fp and out_path.is_file():
            skipped_cached += 1
            continue
        pending.append((rel, plan, fp))

    # Schedule heaviest targets first (LPT) to avoid multi-core tail stragglers
    pending.sort(key=lambda item: (len(item[1]["tex"]) * 4 + len(item[1]["mesh"]) * 2 + len(item[1]["text"]) + len(item[1]["mb"])), reverse=True)
    tex_cache: tuple[dict, threading.Lock] = ({}, threading.Lock())

    if args.workers > 1 and len(pending) > 1:
        fp_by_rel = {rel: fp for rel, _, fp in pending}
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [
                pool.submit(_build_one_target, args.raw, args.output, rel, plan, modes, ignore_tokens, tex_cache)
                for rel, plan, _ in pending
            ]
            for fut in as_completed(futs):
                rel, changes, warns_out = fut.result()
                for w in warns_out:
                    print(w)
                if changes == 0:
                    continue
                build_cache[rel] = fp_by_rel[rel]
                built += 1
                print(f"  built {rel} ({changes} change(s))")
    else:
        for rel, plan, fp in pending:
            _, changes, warns_out = _build_one_target(
                args.raw, args.output, rel, plan, modes, ignore_tokens, tex_cache
            )
            for w in warns_out:
                print(w)
            if changes == 0:
                continue
            build_cache[rel] = fp
            built += 1
            print(f"  built {rel} ({changes} change(s))")

    if args.cache:
        args.cache.parent.mkdir(parents=True, exist_ok=True)
        args.cache.write_text(json.dumps(build_cache, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[import] done in {time.time() - t0:.1f}s | {built} rebuilt, {skipped_cached} up-to-date -> {args.output}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    ex = sp.add_parser("export", help="Export text (CSV), textures (PNG), meshes (GLB), and/or materials (.mat.json)")
    ex.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    ex.add_argument("--index", type=Path, required=True, help="SQLite index cache path (auto-created/synced)")
    ex.add_argument("--type", required=True, help="Comma-separated export types (required): text, tex, mesh, mat, or all")
    ex.add_argument("-o", "--output", type=Path, required=True, help="Output directory (or .csv path when --type text)")
    ex.add_argument("--filter", default="", help="Substring filter on asset name or catalog address (for tex/mesh)")
    ex.add_argument("--with-tex", action="store_true", help="When exporting mesh, also save linked baseColor PNGs")
    ex.add_argument("--qtable", default="", help="Comma-separated Queen.Table names to include (for text)")
    ex.add_argument("--include-all-qtables", action="store_true", help="Include all Queen.Table assets with strings (for text)")
    ex.add_argument("--mb", default="", help="Comma-separated MonoBehaviour script names to include (for text)")
    ex.add_argument("--include-all-mbs", action="store_true", help="Include all schema-supported MonoBehaviour assets (for text)")
    ex.add_argument("--fresh", action="store_true", help="Do not merge existing translations from output CSV (for text)")
    ex.add_argument("--workers", type=int, default=os.cpu_count() or 4)
    ex.add_argument("--rescan", action="store_true", help="Force full rescan of --raw into --index")

    b = sp.add_parser("import", help="Patch bundles/serialized files from unified inputs (-i) -> LayeredFS")
    b.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    b.add_argument("--index", type=Path, required=True, help="SQLite index cache path (auto-created/synced)")
    b.add_argument("-i", "--input", nargs="+", required=True, help="Files or directories (.csv, .png, .glb, .mat.json); comma-separated or multiple args")
    b.add_argument("--cache", type=Path, default=None, help="Optional JSON build cache path for incremental rebuilds")
    b.add_argument("-o", "--output", type=Path, required=True, help="Output LayeredFS directory")
    b.add_argument("--match-crc", choices=["both", "data", "file", "none"], default="both")
    b.add_argument("--not-check-pronoun", action="store_true")
    b.add_argument("--force", action="store_true")
    b.add_argument("--workers", type=int, default=os.cpu_count() or 4)
    b.add_argument("--rescan", action="store_true", help="Force full rescan of --raw into --index")

    args = ap.parse_args()
    {"export": cmd_export, "import": cmd_import}[args.cmd](args)


if __name__ == "__main__":
    main()