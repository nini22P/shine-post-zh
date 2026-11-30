#!/usr/bin/env python3
"""
sp_tool.py - Shine Post: Be Your IDOL! translation toolchain.

Explicit path arguments only (no implicit work_dir or default directories):
1. scan         --raw <game_dir> -o <index.sqlite>
2. export-text  --raw <game_dir> --index <index.sqlite> -o <text.csv>
3. export-tex   --raw <game_dir> --index <index.sqlite> -o <tex_dir> [--filter NAME]
4. build        --raw <game_dir> --index <index.sqlite> [--text <text.csv>] [--tex <tex_dir>] [--bin <bin_dir>] -o <out_dir>

Dependencies: Python 3.10+, lz4 (pip install lz4). Optional for Texture2D PNG export/import: numpy, Pillow.
"""
from __future__ import annotations

import argparse
import collections
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import time
import zlib

try:
    import lz4.block as _lz4
except ImportError:
    _lz4 = None

SIG = b"UnityFS\0"
CLASS_TEXTURE2D = 28
CLASS_TEXTASSET = 49
CLASS_MONOBEHAVIOUR = 114
CLASS_ASSETBUNDLE = 142
FORGE_LEN = 16

# MESG control codes
MESG_HEADER_LEN = 0x28
MESG_CTRL_LEN = {0x01: 4, 0x02: 0, 0x03: 2, 0x04: 0, 0x0F: 2, 0x10: 0, 0x11: 2}
MESG_TOKEN_RE = re.compile(r"\{\{(?:[0-9A-F]{2}(?::[0-9A-F]+)?|RAW:[0-9A-F]{2})\}\}")
MESG_LOCK_RE = re.compile(r"\{\{[^{}\n]*\}\}|\$\[[^\]\n]*\]|\$\([^)\n]*\)|</?[A-Za-z]+(?:=[^<>\s\n]*)?(?:\s+[A-Za-z0-9_-]+=[^<>\s\n]*)*>")

class FormatError(Exception):
    pass


def _align(n: int, a: int) -> int:
    return (n + a - 1) // a * a


def _need_lz4():
    if _lz4 is None:
        sys.exit("error: missing lz4 package (pip install lz4)")
    return _lz4


def _need_imaging():
    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        sys.exit(f"error: Texture2D PNG support requires numpy and Pillow ({exc})")
    return np, Image


# =============================================================================
# UnityFS & SerializedFile (format 22 / Unity 6000.0.x)
# =============================================================================
class Bundle:
    """UnityFS v7/v8 container with lossless layout-preserving reassembly."""

    def __init__(self, data: bytes) -> None:
        lz4 = _need_lz4()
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

    def assemble(self, payloads: list[bytes], forge: bytes | None = None, extra_trailer: bytes = b"") -> tuple[bytes, bytes]:
        lz4 = _need_lz4()
        stream_b, nodes = self.build_stream(payloads)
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
            for i in range(0, len(stream), chunk):
                part = bytes(stream[i : i + chunk])
                packed = lz4.compress(part, mode="high_compression", store_size=False)
                if len(packed) < len(part):
                    blocks.append((len(part), len(packed), flag0)); body += packed
                else:
                    blocks.append((len(part), len(part), flag0 & ~0x3F)); body += part
        info = bytearray(self.info_hash)
        info += struct.pack(">I", len(blocks))
        for u, cs, bf in blocks:
            info += struct.pack(">IIH", u, cs, bf)
        info += struct.pack(">I", len(nodes))
        for off, sz, fl, path in nodes:
            info += struct.pack(">qqI", off, sz, fl) + path + b"\0"
        ic = self.flags & 0x3F
        cinfo = lz4.compress(bytes(info), mode="high_compression", store_size=False) if ic in (2, 3) else bytes(info)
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
        for _ in range(cnt):
            o = _align(o, 4)
            pid, start, size, tid = struct.unpack_from(e + "qqIi", self.d, o)
            self.objects.append({"entry": o, "path_id": pid, "start": start, "size": size, "class_id": classes[tid]})
            o += 24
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
    bundle: Bundle, payloads: list[bytes], orig_bytes: bytes, modes: tuple[str, ...]
) -> tuple[bytes | None, bytes | None, bytes | None]:
    forge = extra = pre_assembled = None
    if "data" in modes:
        want_data = zlib.crc32(bundle.stream)
        stream_b, _ = bundle.build_stream(payloads)
        base_crc = zlib.crc32(stream_b)
        def crc_stream(fb: bytes) -> int:
            pad = bytearray(FORGE_LEN); pad[:4] = fb
            return zlib.crc32(pad, base_crc)
        pad = bytearray(FORGE_LEN); pad[:4] = _solve_crc32(crc_stream, want_data)
        forge = bytes(pad)
    if "file" in modes:
        want_file = zlib.crc32(orig_bytes)
        base_out = bundle.assemble(payloads, forge, b"\0\0\0\0")[0]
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
    struct.pack_into("<II", blob, 80, total_size, total_size)
    return bytes(blob)


def decode_texture2d_to_image(info: Texture2DInfo, raw_pixels: bytes):
    np, Image = _need_imaging()
    bpp_map = {1: 1, 3: 3, 4: 4}
    if info.tex_format not in bpp_map:
        raise FormatError(f"unsupported TextureFormat {info.tex_format} for direct PNG export (supported: Alpha8=1, RGB24=3, RGBA32=4)")
    bpp = bpp_map[info.tex_format]
    w, h = info.width, info.height
    if info.gobs_per_block > 0:
        g = info.gobs_per_block
        h_pad = _align(h, 8 * g)
        wb_pad = _align(w * bpp, 64)
        lin = deswizzle_ampere_2d(raw_pixels, h_pad, wb_pad, g)[:h, : w * bpp]
    else:
        lin = np.frombuffer(raw_pixels[: h * w * bpp], dtype=np.uint8).reshape(h, w * bpp)
    if bpp == 1:
        return Image.fromarray(lin[::-1, :], mode="L")
    arr = lin.reshape(h, w, bpp)[::-1, :, :]
    return Image.fromarray(arr, mode="RGB" if bpp == 3 else "RGBA")


def encode_png_for_texture2d(png_path: Path, orig_info: Texture2DInfo, stream_path: str, stream_offset: int) -> tuple[bytes, bytes]:
    np, Image = _need_imaging()
    img = Image.open(png_path).convert("RGBA")
    w, h = img.size
    rgba_bottom_up = np.asarray(img, dtype=np.uint8)[::-1, :, :].reshape(h, w * 4)

    use_swizzle = orig_info.gobs_per_block > 0 or orig_info.is_preprocessed == 1
    if use_swizzle:
        g = choose_gobs_per_block(h)
        h_pad = _align(h, 8 * g)
        wb_pad = _align(w * 4, 64)
        padded = np.zeros((h_pad, wb_pad), dtype=np.uint8)
        padded[:h, : w * 4] = rgba_bottom_up
        pixel_bytes = swizzle_ampere_2d(padded, g)
        new_blob = build_ampere_platform_blob(len(pixel_bytes), g)
        is_pre = 1
    else:
        pixel_bytes = np.ascontiguousarray(rgba_bottom_up).tobytes()
        new_blob = b""
        is_pre = 0

    e = orig_info.endian
    prefix = bytearray(orig_info.raw[: orig_info.platform_blob_off])
    p = orig_info.body_start
    struct.pack_into(e + "6I", prefix, p + 4, w, h, len(pixel_bytes), 0, 4, 1)
    prefix[p + 0x1D] = is_pre

    out = bytearray(prefix)
    out += struct.pack(e + "I", len(new_blob)) + new_blob + b"\0" * (_align(len(new_blob), 4) - len(new_blob))
    if stream_path:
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
# Speaker Resolution (AdvSpeakerDefine + *ScriptAsset MonoBehaviour)
# =============================================================================
_SPEAKER_ALIASES = {
    "空白": "旁白",
    "★ユーザ名依存差し替え": "主人公",
}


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
            out[uid] = _SPEAKER_ALIASES.get(sname, sname)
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
# Fast Parallel Scanner -> SQLite Index
# =============================================================================
def _looks_like_serialized(head: bytes, size: int) -> bool:
    if len(head) < 48 or head[:8] == SIG:
        return False
    if struct.unpack_from(">I", head, 8)[0] != 22:
        return False
    fs, off = struct.unpack_from(">QQ", head, 24)
    return 0 < off <= fs <= size


def _peek_bundle_has_targets(path: Path, size: int) -> bool:
    lz4 = _need_lz4()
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
                return True
            if o + csize > len(head):
                fh.seek(0); head = fh.read(o + csize)
            info = head[o : o + csize]
            c = flags & 0x3F
            if c in (2, 3):
                info = lz4.decompress(info, uncompressed_size=usize)
            elif c != 0:
                return True
            nb = struct.unpack_from(">I", info, 16)[0]
            p, blocks = 20, []
            for _ in range(nb):
                blocks.append(struct.unpack_from(">IIH", info, p)); p += 10
            nn = struct.unpack_from(">I", info, p)[0]; p += 4
            nodes = []
            for _ in range(nn):
                off, sz, fl = struct.unpack_from(">qqI", info, p); p += 20
                p = info.index(b"\0", p) + 1
                nodes.append((off, sz, fl))
            ser = [nd for nd in nodes if nd[2] & 4]
            if len(ser) != 1:
                return bool(ser)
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
                return True
            meta_end = struct.unpack_from(">Q", buf, soff + 32)[0]
            if meta_end > (8 << 20):
                return True
            if soff + meta_end > len(buf):
                buf = read_prefix(soff + meta_end)
            sf = Serialized(buf[soff : soff + meta_end], strict=False)
            return any(obj["class_id"] in (CLASS_TEXTASSET, CLASS_TEXTURE2D, CLASS_MONOBEHAVIOUR) for obj in sf.objects)
    except Exception:
        return True


def _scan_one_file(args: tuple[str, str, int, float, str]) -> tuple[str, str, int, float, list[tuple]]:
    abs_path, rel, size, mtime, kind = args
    p = Path(abs_path)
    assets: list[tuple] = []
    try:
        if kind == "bundle":
            if not _peek_bundle_has_targets(p, size):
                return rel, kind, size, mtime, []
            b = Bundle(p.read_bytes())
            for ni, (pl, node) in enumerate(zip(b.payloads, b.nodes)):
                if not (node[2] & 4):
                    continue
                sf = Serialized(pl)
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
                        assets.append((ni, obj["path_id"], cid, extra, ti.name, cmap.get(obj["path_id"], ""), ti.complete_size, ""))
                    elif cid == CLASS_MONOBEHAVIOUR:
                        scr = _looks_like_script_monobehaviour(sf.raw(i), sf.endian)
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
                    if cid not in (CLASS_TEXTASSET, CLASS_TEXTURE2D):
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
                        assets.append((0, obj["path_id"], cid, extra, ti.name, "", ti.complete_size, ""))
    except Exception:
        pass
    return rel, kind, size, mtime, assets


def _open_db(index_path: Path, create: bool = False) -> sqlite3.Connection:
    if not create and not index_path.is_file():
        sys.exit(f"error: index database not found: {index_path}")
    if create:
        index_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(index_path)
    if create:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS bundles (
                id INTEGER PRIMARY KEY,
                rel_path TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS assets (
                bundle_id INTEGER NOT NULL,
                node_idx INTEGER NOT NULL,
                path_id INTEGER NOT NULL,
                class_id INTEGER NOT NULL,
                subtype TEXT NOT NULL,
                name TEXT NOT NULL,
                container TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                sha1 TEXT NOT NULL,
                FOREIGN KEY(bundle_id) REFERENCES bundles(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_assets_name ON assets(name);
            CREATE INDEX IF NOT EXISTS idx_assets_class ON assets(class_id, subtype);
            """
        )
    return db


def cmd_scan(args: argparse.Namespace) -> None:
    _need_lz4()
    t0 = time.time()
    raw_dir = args.raw.resolve()
    if not raw_dir.is_dir():
        sys.exit(f"error: --raw directory not found: {raw_dir}")
    db = _open_db(args.output, create=True)
    existing = {r[0]: (r[1], r[2], r[3]) for r in db.execute("SELECT rel_path, id, size, mtime FROM bundles")}

    jobs: list[tuple[str, str, int, float, str]] = []
    seen_rels: set[str] = set()
    skipped_unchanged = 0
    for dp, dn, fn in os.walk(raw_dir):
        dn.sort()
        for f in sorted(fn):
            p = Path(dp) / f
            rel = p.relative_to(raw_dir).as_posix()
            try:
                st = p.stat()
                if st.st_size < 48:
                    continue
                with p.open("rb") as fh:
                    head = fh.read(64)
            except OSError:
                continue
            if head[:8] == SIG:
                if st.st_size > args.max_size:
                    continue
                kind = "bundle"
            elif _looks_like_serialized(head, st.st_size):
                kind = "serialized"
            else:
                continue
            seen_rels.add(rel)
            prev = existing.get(rel)
            if not args.rescan and prev and prev[1] == st.st_size and abs(prev[2] - st.st_mtime) < 1e-3:
                skipped_unchanged += 1
                continue
            jobs.append((str(p), rel, st.st_size, st.st_mtime, kind))

    for old_rel, (bid, _, _) in existing.items():
        if old_rel not in seen_rels:
            db.execute("DELETE FROM assets WHERE bundle_id=?", (bid,))
            db.execute("DELETE FROM bundles WHERE id=?", (bid,))

    print(f"[scan] {len(seen_rels)} Unity files ({len(jobs)} to scan, {skipped_unchanged} cached), workers={args.workers}")
    done = 0
    if jobs:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(_scan_one_file, j) for j in jobs]
            for fut in as_completed(futs):
                rel, kind, size, mtime, assets = fut.result()
                cur = db.execute("SELECT id FROM bundles WHERE rel_path=?", (rel,)).fetchone()
                if cur:
                    bid = cur[0]
                    db.execute("UPDATE bundles SET kind=?, size=?, mtime=? WHERE id=?", (kind, size, mtime, bid))
                    db.execute("DELETE FROM assets WHERE bundle_id=?", (bid,))
                else:
                    bid = db.execute(
                        "INSERT INTO bundles(rel_path, kind, size, mtime) VALUES (?, ?, ?, ?)", (rel, kind, size, mtime)
                    ).lastrowid
                if assets:
                    db.executemany(
                        "INSERT INTO assets(bundle_id, node_idx, path_id, class_id, subtype, name, container, byte_size, sha1) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [(bid, *a) for a in assets],
                    )
                done += 1
                if done % 200 == 0 or done == len(jobs):
                    print(f"  scanned {done}/{len(jobs)} ({time.time() - t0:.1f}s)")
    db.commit()
    n_ta = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=?", (CLASS_TEXTASSET,)).fetchone()[0]
    n_tex = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=?", (CLASS_TEXTURE2D,)).fetchone()[0]
    n_mesg = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=? AND subtype='mesg'", (CLASS_TEXTASSET,)).fetchone()[0]
    n_qt = db.execute("SELECT COUNT(*) FROM assets WHERE class_id=? AND subtype='qtable'", (CLASS_TEXTASSET,)).fetchone()[0]
    print(f"[scan] done in {time.time() - t0:.1f}s -> {args.output} | "
          f"TextAsset={n_ta} (mesg={n_mesg}, qtable={n_qt}), Texture2D={n_tex}")


# =============================================================================
# Export Text -> Single CSV
# =============================================================================
def _read_asset_raw(raw_dir: Path, rel_path: str, kind: str, node_idx: int, path_id: int, cache: dict) -> tuple[bytes, str]:
    p = raw_dir / rel_path
    if rel_path not in cache:
        cache.clear()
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
        for i, obj in enumerate(sf.objects):
            if obj["path_id"] == path_id:
                return sf.raw(i), sf.endian
    else:
        _, fp, sf = entry
        for obj in sf.objects:
            if obj["path_id"] == path_id:
                with fp.open("rb") as fh:
                    fh.seek(sf.data_offset + obj["start"])
                    return fh.read(obj["size"]), sf.endian
    raise FormatError(f"PathID {path_id} not found in {rel_path}")


def _load_speakers(db: sqlite3.Connection, raw_dir: Path, cache: dict) -> dict[tuple[str, str], str]:
    """Build {(msg_stem, uid_str): speaker_name} from AdvSpeakerDefine + *ScriptAsset MonoBehaviours."""
    spk_def_row = db.execute(
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
        "WHERE a.class_id=? AND a.name='AdvSpeakerDefine' LIMIT 1",
        (CLASS_TEXTASSET,),
    ).fetchone()
    if spk_def_row is None:
        return {}
    raw_obj, endian = _read_asset_raw(raw_dir, *spk_def_row, cache)
    _, sc, _, _ = parse_textasset(raw_obj, endian)
    speaker_map = parse_adv_speaker_define(sc)
    if not speaker_map:
        return {}
    scr_rows = db.execute(
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
        "WHERE a.class_id=? AND a.subtype='script'",
        (CLASS_MONOBEHAVIOUR,),
    ).fetchall()
    speakers: dict[tuple[str, str], str] = {}
    for rel, kind, ni, pid in scr_rows:
        try:
            raw_mb, mb_endian = _read_asset_raw(raw_dir, rel, kind, ni, pid, cache)
            msg_file, spk = extract_script_speakers(raw_mb, speaker_map, mb_endian)
            for uid_s, sname in spk.items():
                speakers[(msg_file, uid_s)] = sname
        except Exception:
            continue
    return speakers


def cmd_export_text(args: argparse.Namespace) -> None:
    db = _open_db(args.index, create=False)
    out_csv: Path = args.output
    qtable_allow = set(x.strip() for x in args.qtable.split(",") if x.strip()) if args.qtable else set()

    old_tr: dict[tuple[str, str, str], tuple[str, str]] = {}
    if out_csv.is_file() and not args.fresh:
        with out_csv.open("r", encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                prev_tr = r.get("translation") if "translation" in r else r.get("tr", "")
                if prev_tr or r.get("notes"):
                    old_tr[(r["handler"], r["asset"], r["entry_id"])] = (prev_tr or "", r.get("notes", ""))

    cache: dict = {}
    speakers = _load_speakers(db, args.raw, cache)
    if speakers:
        print(f"[export-text] resolved {len(speakers)} exact speaker mappings from script assets")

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
        grouped.setdefault((sub, name, sha1), []).append(r)

    csv_rows: list[dict[str, str]] = []
    for (sub, name, _), copies in grouped.items():
        rel, kind, ni, pid, _, _, _ = copies[0]
        raw_obj, endian = _read_asset_raw(args.raw, rel, kind, ni, pid, cache)
        _, script, _, _ = parse_textasset(raw_obj, endian)
        if sub == "mesg":
            extracted = mesg_extract(name, script)
        elif sub == "json":
            extracted = json_extract(script)
        else:
            extracted = qtable_extract(script)
        stem = re.sub(r"_ja$", "", name.split("@")[0])
        targets = "|".join(f"{c[0]}#{c[3]}" for c in copies)
        for eid, ekind, txt in extracted:
            tr, notes = old_tr.get((sub, name, eid), ("", ""))
            spk = speakers.get((stem, eid), "") if sub == "mesg" else ""
            csv_rows.append(
                {
                    "handler": sub,
                    "asset": name,
                    "entry_id": eid,
                    "kind": ekind,
                    "speaker": spk,
                    "text": txt,
                    "translation": tr,
                    "targets": targets,
                    "notes": notes,
                }
            )

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["handler", "asset", "entry_id", "kind", "speaker", "text", "translation", "targets", "notes"])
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
        tr_raw = r.get("translation") if "translation" in r else r.get("tr", "")
        tr = (tr_raw or "").replace("\r\n", "\n").replace("\r", "\n")
        if not tr.strip():
            continue
        src_raw = r.get("text") if "text" in r else r.get("ja", "")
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
        print(f"[build] warning: {warns} translation check warning(s) (imported anyway)")


# =============================================================================
# Export Texture2D -> PNG
# =============================================================================
def cmd_export_tex(args: argparse.Namespace) -> None:
    _need_imaging()
    db = _open_db(args.index, create=False)
    q = "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.name, a.subtype FROM assets a JOIN bundles b ON a.bundle_id=b.id WHERE a.class_id=?"
    params: list = [CLASS_TEXTURE2D]
    if args.filter:
        q += " AND a.name LIKE ?"
        params.append(f"%{args.filter}%")
    rows = db.execute(q + " ORDER BY a.name", params).fetchall()
    args.output.mkdir(parents=True, exist_ok=True)
    cache: dict = {}
    ok = skipped = 0
    for rel, kind, ni, pid, name, _ in rows:
        raw_obj, endian = _read_asset_raw(args.raw, rel, kind, ni, pid, cache)
        ti = Texture2DInfo(raw_obj, endian)
        if ti.width == 0 or ti.height == 0:
            skipped += 1
            continue
        if ti.image_data:
            px = ti.image_data
        elif ti.stream_path:
            if kind == "bundle":
                b = cache[rel][1]
                ress_name = ti.stream_path.rsplit("/", 1)[-1].encode("utf-8")
                ress_data = next((pl for pl, nd in zip(b.payloads, b.nodes) if nd[3].endswith(ress_name)), None)
                if ress_data is None:
                    skipped += 1; continue
                px = ress_data[ti.stream_offset : ti.stream_offset + ti.stream_size]
            else:
                ress_p = (args.raw / rel).parent / Path(ti.stream_path).name
                if not ress_p.is_file():
                    skipped += 1; continue
                with ress_p.open("rb") as fh:
                    fh.seek(ti.stream_offset)
                    px = fh.read(ti.stream_size)
        else:
            skipped += 1; continue
        try:
            img = decode_texture2d_to_image(ti, px)
        except FormatError as ex:
            print(f"  skip {name} (pid={pid}): {ex}")
            skipped += 1
            continue
        out_png = args.output / f"{name}__{pid}.png"
        img.save(out_png)
        ok += 1
        print(f"  exported {out_png.name} ({ti.width}x{ti.height}, fmt={ti.tex_format}, gobs={ti.gobs_per_block})")
    print(f"[export-tex] done: {ok} exported, {skipped} skipped -> {args.output}")


# =============================================================================
# Build: CSV + PNG/Binary Overrides -> LayeredFS romfs
# =============================================================================
def _collect_overrides(
    db: sqlite3.Connection,
    text_csv: Path | None,
    tex_dir: Path | None,
    bin_dir: Path | None,
    ignore_tokens: tuple[str, ...] = (),
):
    plans: dict[str, dict] = {}
    bundle_kinds = {r[0]: r[1] for r in db.execute("SELECT rel_path, kind FROM bundles")}

    def ensure(rel: str) -> dict:
        if rel not in plans:
            plans[rel] = {"kind": bundle_kinds[rel], "text": {}, "tex": {}, "bin": {}}
        return plans[rel]

    if text_csv is not None:
        if not text_csv.is_file():
            sys.exit(f"error: --text CSV not found: {text_csv}")
        with text_csv.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        _check_csv_rows(rows, ignore_tokens)
        for r in rows:
            tr_raw = r.get("translation") if "translation" in r else r.get("tr", "")
            tr = (tr_raw or "").replace("\r\n", "\n").replace("\r", "\n")
            if not tr.strip():
                continue
            handler, asset, eid = r["handler"], r["asset"], r["entry_id"]
            for tgt in r["targets"].split("|"):
                rel, pid_s = tgt.rsplit("#", 1)
                if rel not in bundle_kinds:
                    continue
                p = ensure(rel)
                t_entry = p["text"].setdefault(int(pid_s), (handler, asset, {}))
                t_entry[2][eid] = tr

    if tex_dir is not None:
        if not tex_dir.is_dir():
            sys.exit(f"error: --tex directory not found: {tex_dir}")
        for png in sorted(tex_dir.glob("*.png")):
            stem = png.stem
            if "__" in stem and stem.rsplit("__", 1)[1].lstrip("-").isdigit():
                name, pid_s = stem.rsplit("__", 1)
                matches = db.execute(
                    "SELECT b.rel_path, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
                    "WHERE a.class_id=? AND a.name=? AND a.path_id=?",
                    (CLASS_TEXTURE2D, name, int(pid_s)),
                ).fetchall()
            else:
                matches = db.execute(
                    "SELECT b.rel_path, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
                    "WHERE a.class_id=? AND a.name=?",
                    (CLASS_TEXTURE2D, stem),
                ).fetchall()
            for rel, pid in matches:
                ensure(rel)["tex"][pid] = png

    if bin_dir is not None:
        if not bin_dir.is_dir():
            sys.exit(f"error: --bin directory not found: {bin_dir}")
        for bf in sorted(bin_dir.iterdir()):
            if not bf.is_file():
                continue
            stem = bf.stem
            if "__" in stem and stem.rsplit("__", 1)[1].lstrip("-").isdigit():
                name, pid_s = stem.rsplit("__", 1)
                matches = db.execute(
                    "SELECT b.rel_path, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
                    "WHERE a.class_id=? AND a.name=? AND a.path_id=?",
                    (CLASS_TEXTASSET, name, int(pid_s)),
                ).fetchall()
            else:
                matches = db.execute(
                    "SELECT b.rel_path, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
                    "WHERE a.class_id=? AND a.name=?",
                    (CLASS_TEXTASSET, stem),
                ).fetchall()
            for rel, pid in matches:
                ensure(rel)["bin"][pid] = bf
    return plans


def _plan_fingerprint(plan: dict) -> str:
    h = hashlib.sha256()
    for pid, (handler, asset, edits) in sorted(plan["text"].items()):
        h.update(f"T:{pid}:{handler}:{asset}".encode())
        for k, v in sorted(edits.items()):
            h.update(f"{k}={v}\0".encode())
    for pid, pth in sorted(plan["tex"].items()):
        st = pth.stat()
        h.update(f"X:{pid}:{pth.name}:{st.st_size}:{st.st_mtime_ns}".encode())
    for pid, pth in sorted(plan["bin"].items()):
        st = pth.stat()
        h.update(f"B:{pid}:{pth.name}:{st.st_size}:{st.st_mtime_ns}".encode())
    return h.hexdigest()


def cmd_build(args: argparse.Namespace) -> None:
    _need_lz4()
    if args.text is None and args.tex is None and args.bin is None:
        sys.exit("error: specify at least one override source: --text, --tex, or --bin")
    t0 = time.time()
    db = _open_db(args.index, create=False)
    build_cache: dict[str, str] = (
        json.loads(args.cache.read_text("utf-8")) if (args.cache and args.cache.is_file()) else {}
    )
    modes = {"both": ("data", "file"), "data": ("data",), "file": ("file",), "none": ()}[args.match_crc]
    ignore_tokens = ("$[僕]",) if args.no_pronoun_system else ()

    plans = _collect_overrides(db, args.text, args.tex, args.bin, ignore_tokens)
    print(f"[build] {len(plans)} target Unity file(s) with edits")
    built = skipped_cached = 0
    for rel, plan in plans.items():
        fp = _plan_fingerprint(plan)
        out_path = args.output / rel
        if args.cache and not args.force and build_cache.get(rel) == fp and out_path.is_file():
            skipped_cached += 1
            continue

        src_path = args.raw / rel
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

        repl: dict[int, dict[int, bytes]] = collections.defaultdict(dict)
        changes = 0

        for ni, sf in sfs.items():
            for idx, obj in enumerate(sf.objects):
                pid = obj["path_id"]
                if pid in plan["bin"]:
                    new_sc = plan["bin"][pid].read_bytes()
                    repl[ni][idx] = replace_textasset_script(sf.raw(idx), new_sc, sf.endian)
                    changes += 1
                elif pid in plan["text"]:
                    handler, asset, edits = plan["text"][pid]
                    _, sc, _, _ = parse_textasset(sf.raw(idx), sf.endian)
                    if handler == "mesg":
                        new_sc, n_app, warns = mesg_patch(asset, sc, edits, ignore_tokens)
                        for w in warns[:5]:
                            print(f"  WARN: {w}")
                    elif handler == "json":
                        new_sc, n_app = json_patch(sc, edits)
                    else:
                        new_sc, n_app = qtable_patch(sc, edits)
                    if n_app > 0 and new_sc != sc:
                        repl[ni][idx] = replace_textasset_script(sf.raw(idx), new_sc, sf.endian)
                        changes += n_app
                elif pid in plan["tex"]:
                    ti = Texture2DInfo(sf.raw(idx), sf.endian)
                    if ti.stream_path and ress_buf is not None:
                        _, tmp_px = encode_png_for_texture2d(plan["tex"][pid], ti, ti.stream_path, 0)
                        if len(tmp_px) <= ti.stream_size:
                            new_off = ti.stream_offset
                            ress_buf[new_off : new_off + len(tmp_px)] = tmp_px
                        else:
                            ress_buf += b"\0" * (_align(len(ress_buf), 16) - len(ress_buf))
                            new_off = len(ress_buf)
                            ress_buf += tmp_px
                        new_obj, _ = encode_png_for_texture2d(plan["tex"][pid], ti, ti.stream_path, new_off)
                        ress_dirty = True
                    else:
                        new_obj, _ = encode_png_for_texture2d(plan["tex"][pid], ti, "", 0)
                    repl[ni][idx] = new_obj
                    changes += 1

        if changes == 0:
            continue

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

        build_cache[rel] = fp
        built += 1
        print(f"  built {rel} ({changes} change(s))")

    if args.cache:
        args.cache.parent.mkdir(parents=True, exist_ok=True)
        args.cache.write_text(json.dumps(build_cache, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[build] done in {time.time() - t0:.1f}s | {built} rebuilt, {skipped_cached} up-to-date -> {args.output}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("scan", help="Parallel metadata scan of bundles/serialized files into SQLite")
    s.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    s.add_argument("-o", "--output", type=Path, required=True, help="Output SQLite index path (e.g. index.sqlite)")
    s.add_argument("--workers", type=int, default=os.cpu_count() or 4)
    s.add_argument("--max-size", type=int, default=512 * 1024 * 1024)
    s.add_argument("--rescan", action="store_true")

    et = sp.add_parser("export-text", help="Aggregate MESG / JSON / Queen.Table TextAssets into one CSV")
    et.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    et.add_argument("--index", type=Path, required=True, help="SQLite index path")
    et.add_argument("-o", "--output", type=Path, required=True, help="Output CSV path")
    et.add_argument("--qtable", default="", help="Comma-separated Queen.Table names to include (e.g. SelfCallName)")
    et.add_argument("--include-all-qtables", action="store_true", help="Include all Queen.Table assets with strings")
    et.add_argument("--fresh", action="store_true", help="Do not merge existing translations from output CSV")

    ex = sp.add_parser("export-tex", help="Export Texture2D assets to PNG (Linear & Switch 2 Ampere)")
    ex.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    ex.add_argument("--index", type=Path, required=True, help="SQLite index path")
    ex.add_argument("-o", "--output", type=Path, required=True, help="Output PNG directory")
    ex.add_argument("--filter", default="", help="Substring filter on Texture2D name")

    b = sp.add_parser("build", help="Patch bundles/serialized files from CSV / PNG / raw overrides -> LayeredFS")
    b.add_argument("--raw", type=Path, required=True, help="Original game dump directory")
    b.add_argument("--index", type=Path, required=True, help="SQLite index path")
    b.add_argument("--text", type=Path, default=None, help="CSV file with translated rows")
    b.add_argument("--tex", type=Path, default=None, help="Directory containing PNG overrides (<Name>.png or <Name>__<PathID>.png)")
    b.add_argument("--bin", type=Path, default=None, help="Directory containing raw TextAsset binary overrides")
    b.add_argument("--cache", type=Path, default=None, help="Optional JSON build cache path for incremental rebuilds")
    b.add_argument("-o", "--output", type=Path, required=True, help="Output LayeredFS directory")
    b.add_argument("--match-crc", choices=["both", "data", "file", "none"], default="both")
    b.add_argument("--no-pronoun-system", action="store_true")
    b.add_argument("--force", action="store_true")

    args = ap.parse_args()
    {"scan": cmd_scan, "export-text": cmd_export_text, "export-tex": cmd_export_tex, "build": cmd_build}[args.cmd](args)


if __name__ == "__main__":
    main()