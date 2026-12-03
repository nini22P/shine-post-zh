"""Unity Texture2D (28) parser, Switch 2 Ampere swizzle/deswizzle, and PNG/ASTC/BCn codec."""
from __future__ import annotations

from pathlib import Path
import struct
import threading
from typing import Any, Callable

import texture2ddecoder  # type: ignore[import-untyped]
from astc_encoder import ASTCConfig, ASTCContext, ASTCImage, ASTCProfile, ASTCSwizzle, ASTCType  # type: ignore[import-untyped]

from .unity import FormatError, align, need_imaging

EncodedTexPayload = tuple[int, int, int, bytes, bytes, int]
TexCache = tuple[dict[tuple[str, int, bool], EncodedTexPayload], threading.Lock]

_TLS = threading.local()

class Texture2DInfo:
    """Parsed Unity 6000.0 Texture2D (class 28) with exact offsets for lossless patching."""

    def __init__(self, raw: bytes, endian: str = "<") -> None:
        self.raw = raw
        self.endian = endian
        nlen = struct.unpack_from(endian + "I", raw, 0)[0]
        self.name = raw[4 : 4 + nlen].decode("utf-8", "replace")
        p = align(4 + nlen, 4)
        self.body_start = p
        self.width, self.height, self.complete_size, self.mips_stripped, self.tex_format, self.mip_count = (
            struct.unpack_from(endian + "6I", raw, p + 4)
        )
        self.is_readable = raw[p + 0x1C]
        self.is_preprocessed = raw[p + 0x1D]
        q = p + 0x20
        mlen = struct.unpack_from(endian + "I", raw, q)[0]
        q = align(q + 4 + mlen, 4)
        q += 48
        self.platform_blob_off = q
        blen = struct.unpack_from(endian + "I", raw, q)[0]
        self.platform_blob = raw[q + 4 : q + 4 + blen]
        q = align(q + 4 + blen, 4)
        self.image_data_off = q
        ilen = struct.unpack_from(endian + "I", raw, q)[0]
        self.image_data = raw[q + 4 : q + 4 + ilen]
        q = align(q + 4 + ilen, 4)
        self.stream_data_off = q
        if q + 16 <= len(raw):
            self.stream_offset, self.stream_size, sp_len = struct.unpack_from(endian + "QII", raw, q)
            self.stream_path = raw[q + 16 : q + 16 + sp_len].decode("utf-8", "replace")
            self.tail = raw[align(q + 16 + sp_len, 4) :]
        else:
            self.stream_offset, self.stream_size, self.stream_path, self.tail = 0, 0, "", b""

    @property
    def gobs_per_block(self) -> int:
        if len(self.platform_blob) >= 12:
            log2_g = struct.unpack_from("<I", self.platform_blob, 8)[0]
            if 0 <= log2_g <= 5:
                return 1 << log2_g
        return 0


def _ampere_maps(np: Any) -> tuple[Any, Any]:
    gx = np.array([((v >> 3) & 2) | ((v >> 2) & 1) for v in range(32)], dtype=np.intp)
    gy = np.array([((v >> 1) & 4) | (v & 3) for v in range(32)], dtype=np.intp)
    return gx, gy


def choose_gobs_per_block(height: int) -> int:
    for g in (1, 2, 4, 8, 16):
        if height <= 8 * g:
            return g
    return 16


def swizzle_ampere_2d(linear_2d: Any, gobs_per_block: int) -> bytes:
    np, _ = need_imaging()
    gx, gy = _ampere_maps(np)
    h, wb = linear_2d.shape
    block_rows = h // (8 * gobs_per_block)
    gob_cols = wb // 64
    tiled = linear_2d.reshape(block_rows, gobs_per_block, 8, gob_cols, 4, 16).transpose(0, 3, 1, 2, 4, 5)
    return bytes(np.ascontiguousarray(tiled[:, :, :, gy, gx, :]).tobytes())


def deswizzle_ampere_2d(data: bytes, h: int, wb: int, gobs_per_block: int) -> Any:
    np, _ = need_imaging()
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


def _decode_dxt_color_blocks(np: Any, blocks: Any, has_punchthrough: bool) -> Any:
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


def _decode_dxt5_alpha_blocks(np: Any, blocks: Any) -> Any:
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


def _deswizzle_or_linear(np: Any, raw_pixels: bytes, rows: int, row_bytes: int, gobs_per_block: int) -> Any:
    if gobs_per_block > 0:
        h_pad = align(rows, 8 * gobs_per_block)
        wb_pad = align(row_bytes, 64)
        return deswizzle_ampere_2d(raw_pixels, h_pad, wb_pad, gobs_per_block)[:rows, :row_bytes]
    return np.frombuffer(raw_pixels[: rows * row_bytes], dtype=np.uint8).reshape(rows, row_bytes)


def decode_texture2d_to_image(info: Texture2DInfo, raw_pixels: bytes) -> Any:
    np, Image = need_imaging()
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


def _pad_to_blocks(np: Any, arr: Any, bx: int, by: int) -> tuple[Any, int, int]:
    h, w = arr.shape[:2]
    bw = max(1, (w + bx - 1) // bx)
    bh = max(1, (h + by - 1) // by)
    pad_h = bh * by - h
    pad_w = bw * bx - w
    if pad_h or pad_w:
        pad_spec = ((0, pad_h), (0, pad_w)) + ((0, 0),) * (arr.ndim - 2)
        arr = np.pad(arr, pad_spec, mode="edge")
    return arr, bw, bh


def _encode_bc4_blocks(np: Any, vals: Any) -> Any:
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


def _encode_bc1_blocks(np: Any, rgba_blocks: Any, allow_punchthrough: bool) -> Any:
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

    def _to565(c: Any) -> Any:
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

    def _from565(c: Any) -> Any:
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
    np, Image = need_imaging()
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
        h_pad = align(rows, 8 * g)
        wb_pad = align(row_bytes, 64)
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
    tex_cache: TexCache | None = None,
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
    out += struct.pack(e + "I", len(new_blob)) + new_blob + b"\0" * (align(len(new_blob), 4) - len(new_blob))
    if stream_path:
        if ress_alloc is not None:
            stream_offset = ress_alloc(pixel_bytes)
        out += struct.pack(e + "I", 0)
        sp_b = stream_path.encode("utf-8")
        out += struct.pack(e + "QII", stream_offset, len(pixel_bytes), len(sp_b)) + sp_b
        out += b"\0" * (align(len(sp_b), 4) - len(sp_b))
        out += orig_info.tail
        return bytes(out), pixel_bytes
    out += struct.pack(e + "I", len(pixel_bytes)) + pixel_bytes + b"\0" * (align(len(pixel_bytes), 4) - len(pixel_bytes))
    out += struct.pack(e + "QII", 0, 0, 0) + orig_info.tail
    return bytes(out), b""
