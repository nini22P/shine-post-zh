#!/usr/bin/env python3
"""Patch Switch 2 (Ounce) Unity 6000.0 static TMP_FontAsset bundles with a Chinese SDF font.

Reuses tools/en-toolkit/bundle_tool.py for UnityFS bundle repacking and Addressables CRC-32 matching.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import pathlib
import struct
import sys
import time
import zlib

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy.ndimage import distance_transform_edt
from fontTools.ttLib import TTFont

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "en-toolkit"))
import bundle_tool  # type: ignore


@dataclass(frozen=True)
class FontTarget:
    name: str
    bundle_rel: str
    mb_path_id: int
    tex_path_id: int
    atlas_offset: int
    font: str
    charset: pathlib.Path | None = None
    font_index: int = 0
    orig_atlas_w: int = 8192
    orig_atlas_h: int = 8192
    atlas_w: int = 8192
    atlas_h: int = 8192
    padding: int = 8
    point_size: int = 58
    gobs_per_block: int = 16
    use_font_metrics: bool = False
    y_offset: float = 0.0


TARGETS: dict[str, FontTarget] = {
    "common": FontTarget(
        name="M_Common_SDF",  # RgKSirius-XB (正文/对话/UI)
        bundle_rel="romfs/Data/StreamingAssets/aa/Ounce/f5c93717ff0788c903c90a17fcff5aba.bundle",
        mb_path_id=7923466120423016874,
        tex_path_id=-837455961307739734,
        atlas_offset=8192,
        font="WenYuanRoundedSC-SemiBold.ttf",
        charset=ROOT / "config" / "chars.txt",
        atlas_w=8192,
        atlas_h=8192,
        padding=8,
        point_size=58,
    ),
    "title00": FontTarget(
        name="M_Title00_SDF",  # RgPGSanSrf-Bd (主菜单/指令按钮/结算标题)
        bundle_rel="romfs/Data/StreamingAssets/aa/Ounce/a258c0b6dbdbbe1a624115d20645b121.bundle",
        mb_path_id=-3518818316467279392,
        tex_path_id=-6206333996160423456,
        atlas_offset=0,
        font="FZVDLLogoHJW-B.TTF",
        charset=None,
        atlas_w=16384,
        atlas_h=8192,
        padding=16,
        point_size=85,
        use_font_metrics=True,
        y_offset=-2.0,
    ),
    "title01": FontTarget(
        name="M_Title01_SDF",  # RgKNOW-GE (组合名/演唱会大字)
        bundle_rel="romfs/Data/StreamingAssets/aa/Ounce/038a7c448b483524411c994e87c64219.bundle",
        mb_path_id=-9014831126937830018,
        tex_path_id=-4858908773227332226,
        atlas_offset=0,
        font="SarasaUiSC-SemiBold.ttf",
        charset=ROOT / "config" / "chars.txt",
        atlas_w=8192,
        atlas_h=8192,
        padding=8,
        point_size=58,
    ),
}


@dataclass
class BakedGlyph:
    codepoint: int
    glyph_index: int
    width: float
    height: float
    bearing_x: float
    bearing_y: float
    advance: float
    sdf: np.ndarray | None  # shape (h + 2*pad, w + 2*pad), uint8, top-down
    rect_x: int = 0
    rect_y: int = 0
    rect_w: int = 0
    rect_h: int = 0


# NVIDIA Turing / Ampere (Switch 2 / Ounce / T239) 512-byte GOB sector map (32 x 16B)
_AMPERE_GX = np.array([((v >> 3) & 2) | ((v >> 2) & 1) for v in range(32)], dtype=np.intp)
_AMPERE_GY = np.array([((v >> 1) & 4) | (v & 3) for v in range(32)], dtype=np.intp)


def swizzle_ampere_alpha8(linear: np.ndarray, gobs_per_block: int = 16) -> bytes:
    """Swizzle a bottom-up (H, W) uint8 Alpha8 atlas into Switch 2 Ampere block-linear bytes."""
    h, w = linear.shape
    block_rows = h // (8 * gobs_per_block)
    gob_cols = w // 64
    # (block_rows, gobs_per_block, 8, gob_cols, 4, 16) -> (block_rows, gob_cols, gobs_per_block, 8, 4, 16)
    tiled = linear.reshape(block_rows, gobs_per_block, 8, gob_cols, 4, 16).transpose(0, 3, 1, 2, 4, 5)
    swizzled = tiled[:, :, :, _AMPERE_GY, _AMPERE_GX, :]
    return np.ascontiguousarray(swizzled).tobytes()


def deswizzle_ampere_alpha8(data: bytes, w: int, h: int, gobs_per_block: int = 16) -> np.ndarray:
    """Inverse of swizzle_ampere_alpha8 (used for round-trip self-checks)."""
    block_rows = h // (8 * gobs_per_block)
    gob_cols = w // 64
    src = np.frombuffer(data, dtype=np.uint8).reshape(block_rows, gob_cols, gobs_per_block, 32, 16)
    tiled = np.empty((block_rows, gob_cols, gobs_per_block, 8, 4, 16), dtype=np.uint8)
    tiled[:, :, :, _AMPERE_GY, _AMPERE_GX, :] = src
    return tiled.transpose(0, 2, 3, 1, 4, 5).reshape(h, w)


def load_charset(charset_path: pathlib.Path | None) -> list[int]:
    """Load unique codepoints from a charset file, or fall back to built-in GB2312 + Kana + ASCII."""
    if charset_path is not None and charset_path.is_file():
        text = charset_path.read_text("utf-8-sig")
        return sorted({ord(c) for c in text if ord(c) >= 0x20 and c not in "\r\n"})
    return build_charset()


def build_charset() -> list[int]:
    """ASCII + CJK punctuation + Hiragana/Katakana + all 6,763 GB2312 Simplified Chinese characters."""
    cps: set[int] = set()
    cps.update(range(0x0020, 0x007F))  # ASCII
    cps.update(
        ord(c)
        for c in "©®™°±×÷·—–―…‘’“”•※←↑→↓↔⇒⇔☆★♪♫○●◎◇◆□■△▲▽▼♥♡♠♣♦∞≒≠≦≧"
    )
    cps.update(range(0x3000, 0x3040))  # CJK symbols & punctuation
    cps.update(range(0x3041, 0x3097))  # Hiragana
    cps.update(range(0x3099, 0x30A0))
    cps.update(range(0x30A1, 0x3100))  # Katakana
    cps.update(range(0xFF01, 0xFF5F))  # Fullwidth ASCII/punctuation
    cps.update(range(0xFFE0, 0xFFE6))  # Fullwidth currency/symbols

    # GB2312 Level 1 + Level 2 Simplified Chinese (6,763 chars)
    for lead in range(0xB0, 0xF8):
        for trail in range(0xA1, 0xFF):
            try:
                ch = bytes([lead, trail]).decode("gb2312")
            except UnicodeDecodeError:
                continue
            if len(ch) == 1:
                cps.add(ord(ch))
    return sorted(cps)


def filter_supported_codepoints(
    font_path: pathlib.Path, codepoints: list[int], font_index: int = 0
) -> list[int]:
    with TTFont(font_path, fontNumber=font_index, lazy=True) as tt:
        cmap = tt.getBestCmap() or {}
    supported = [cp for cp in codepoints if cp in cmap]
    skipped = len(codepoints) - len(supported)
    if skipped > 0:
        print(f"[Bake] Skipped {skipped} missing glyphs not in {font_path.name}")
    return supported


def bake_glyphs(
    font_path: pathlib.Path,
    codepoints: list[int],
    point_size: int,
    padding: int,
    supersample: int = 2,
    font_index: int = 0,
) -> tuple[list[BakedGlyph], tuple[float, float]]:
    """Render each codepoint as an Alpha8 SDF tile and compute TMP glyph metrics."""
    ss = supersample
    hi_font = ImageFont.truetype(str(font_path), size=point_size * ss, index=font_index)
    hi_ascent, hi_descent = hi_font.getmetrics()
    ascent = hi_ascent / ss
    descent = hi_descent / ss
    hi_pad = padding * ss

    glyphs: list[BakedGlyph] = []
    for idx, cp in enumerate(codepoints, start=1):
        ch = chr(cp)
        advance = hi_font.getlength(ch) / ss
        bbox = hi_font.getbbox(ch, mode="1")
        if bbox is None or bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
            glyphs.append(
                BakedGlyph(
                    codepoint=cp,
                    glyph_index=idx,
                    width=0.0,
                    height=0.0,
                    bearing_x=0.0,
                    bearing_y=0.0,
                    advance=advance,
                    sdf=None,
                )
            )
            continue

        left, top, right, bottom = bbox
        # Round tight box to multiples of supersample so downsampling aligns cleanly
        x0 = (left // ss) * ss
        y0 = (top // ss) * ss
        x1 = ((right + ss - 1) // ss) * ss
        y1 = ((bottom + ss - 1) // ss) * ss
        gw = (x1 - x0) // ss
        gh = (y1 - y0) // ss

        canvas_w = (x1 - x0) + 2 * hi_pad
        canvas_h = (y1 - y0) + 2 * hi_pad
        img = Image.new("1", (canvas_w, canvas_h), 0)
        draw = ImageDraw.Draw(img)
        draw.text((hi_pad - x0, hi_pad - y0), ch, font=hi_font, fill=1)

        mask = np.asarray(img, dtype=bool)
        if not mask.any():
            glyphs.append(
                BakedGlyph(
                    codepoint=cp,
                    glyph_index=idx,
                    width=0.0,
                    height=0.0,
                    bearing_x=0.0,
                    bearing_y=0.0,
                    advance=advance,
                    sdf=None,
                )
            )
            continue

        dist_in = distance_transform_edt(mask)
        dist_out = distance_transform_edt(~mask)
        # Half-pixel shift centers the 0-crossing right on the pixel boundary
        signed = (dist_in - dist_out)
        if ss > 1:
            out_h = gh + 2 * padding
            out_w = gw + 2 * padding
            signed = signed.reshape(out_h, ss, out_w, ss).mean(axis=(1, 3))
        norm = np.clip(128.0 + 127.5 * (signed / float(padding * ss)), 0.0, 255.0).astype(np.uint8)

        glyphs.append(
            BakedGlyph(
                codepoint=cp,
                glyph_index=idx,
                width=float(gw),
                height=float(gh),
                bearing_x=x0 / ss,
                bearing_y=(hi_ascent - y0) / ss,
                advance=advance,
                sdf=norm,
                rect_w=gw,
                rect_h=gh,
            )
        )
    return glyphs, (ascent, descent)


def pack_atlas(glyphs: list[BakedGlyph], atlas_w: int, atlas_h: int, padding: int) -> np.ndarray:
    """Pack baked glyph SDFs into a bottom-up (atlas_h, atlas_w) Alpha8 array."""
    atlas = np.zeros((atlas_h, atlas_w), dtype=np.uint8)
    renderable = [g for g in glyphs if g.sdf is not None]
    renderable.sort(key=lambda g: (g.rect_h, g.rect_w), reverse=True)

    cursor_x = 0
    cursor_y = 0
    row_h = 0

    for g in renderable:
        assert g.sdf is not None
        tile_h, tile_w = g.sdf.shape
        if cursor_x + tile_w > atlas_w:
            cursor_x = 0
            cursor_y += row_h
            row_h = 0
        if cursor_y + tile_h > atlas_h:
            raise RuntimeError(
                f"Atlas {atlas_w}x{atlas_h} overflowed after packing {len(renderable)} glyphs; reduce --point-size"
            )
        # Unity Texture2D y=0 is bottom, so flip top-down SDF tile vertically
        atlas[cursor_y : cursor_y + tile_h, cursor_x : cursor_x + tile_w] = g.sdf[::-1, :]
        g.rect_x = cursor_x + padding
        g.rect_y = cursor_y + padding
        cursor_x += tile_w
        if tile_h > row_h:
            row_h = tile_h

    return atlas


def _read_str(data: bytes, pos: int) -> tuple[str, int]:
    n = struct.unpack_from("<I", data, pos)[0]
    pos += 4
    s = data[pos : pos + n].decode("utf-8", errors="replace")
    pos = (pos + n + 3) & ~3
    return s, pos


def rebuild_tmp_monobehaviour(
    orig_raw: bytes,
    glyphs: list[BakedGlyph],
    point_size: int,
    ascent: float,
    descent: float,
    atlas_w: int,
    atlas_h: int,
    padding: int,
    use_font_metrics: bool = False,
    y_offset: float = 0.0,
) -> bytes:
    """Rebuild Unity 6000.0 TMP_FontAsset MonoBehaviour binary, preserving header/material/atlas PPtrs & tail."""
    # Parse up to FaceInfo
    p = 28  # m_GameObject(12) + m_Enabled(4) + m_Script(12)
    _, p = _read_str(orig_raw, p)  # m_Name
    _, p = _read_str(orig_raw, p)  # m_Version
    face_index = struct.unpack_from("<i", orig_raw, p)[0]
    p += 4
    _, p = _read_str(orig_raw, p)  # m_FamilyName
    _, p = _read_str(orig_raw, p)  # m_StyleName
    face_metrics_off = p
    orig_pt, orig_scale, orig_upem = struct.unpack_from("<ffi", orig_raw, face_metrics_off)
    orig_floats = list(struct.unpack_from("<15f", orig_raw, face_metrics_off + 12))

    # Scale original FaceInfo vertical metrics proportionally to the new point size so UI layout stays aligned
    ratio = point_size / orig_pt
    new_floats = [v * ratio for v in orig_floats]
    # Keep superscript/subscript scales (indices 7 and 9) unscaled
    new_floats[7] = orig_floats[7]
    new_floats[9] = orig_floats[9]

    # Update ascent/descent to font metrics
    if use_font_metrics:
        new_floats[1] = ascent
        new_floats[5] = -descent

    # Advance past FaceInfo -> material(12) -> src_guid -> CreationSettings -> src_font(12) + pop_mode(4)
    p = face_metrics_off + 12 + 60
    p += 12  # m_material PPtr
    _, p = _read_str(orig_raw, p)  # m_SourceFontFileGUID
    _, p = _read_str(orig_raw, p)  # cs.sourceFontFileName
    _, p = _read_str(orig_raw, p)  # cs.sourceFontFileGUID
    p += 9 * 4  # 9 CreationSettings ints up to charSetMode
    _, p = _read_str(orig_raw, p)  # cs.characterSequence
    _, p = _read_str(orig_raw, p)  # cs.referencedFontAssetGUID
    _, p = _read_str(orig_raw, p)  # cs.referencedTextAssetGUID
    p += 4 * 4  # style, styleMod, renderMode, includeFontFeatures
    p += 12 + 4  # m_SourceFontFile PPtr + m_AtlasPopulationMode
    # Skip any extra 8-byte padding/fields before GlyphTable (locate exact GlyphTable count)
    # In Unity 6000.0 TMP_FontAsset, right after cs.includeFontFeatures is:
    # m_SourceFontFile(12) + m_AtlasPopulationMode(4) + 8 bytes (observed at 0x52e8..0x5300)
    # Verify by checking original glyph count matches UsedGlyphRects count.
    while p + 4 <= len(orig_raw):
        gcnt = struct.unpack_from("<I", orig_raw, p)[0]
        if 10 <= gcnt <= 50000:
            c_off = p + 4 + gcnt * 52
            if c_off + 4 <= len(orig_raw) and struct.unpack_from("<I", orig_raw, c_off)[0] == gcnt:
                break
        p += 4
    else:
        raise ValueError("Could not locate m_GlyphTable in TMP_FontAsset MonoBehaviour")

    glyph_table_off = p
    orig_gcnt = struct.unpack_from("<I", orig_raw, glyph_table_off)[0]
    char_table_off = glyph_table_off + 4 + orig_gcnt * 52
    atlas_meta_off = char_table_off + 4 + orig_gcnt * 16
    used_rects_off = atlas_meta_off + 48  # m_AtlasTextures(16) + flags(16) + w/h/pad/renderMode(16)
    orig_used_cnt = struct.unpack_from("<I", orig_raw, used_rects_off)[0]
    free_rects_off = used_rects_off + 4 + orig_used_cnt * 16
    orig_free_cnt = struct.unpack_from("<I", orig_raw, free_rects_off)[0]
    tail_off = free_rects_off + 4 + orig_free_cnt * 16

    # Patch FaceInfo metrics in prefix
    prefix = bytearray(orig_raw[:glyph_table_off])
    struct.pack_into("<ffi15f", prefix, face_metrics_off, float(point_size), orig_scale, orig_upem, *new_floats)

    # Patch AtlasWidth, AtlasHeight, AtlasPadding in atlas_meta
    atlas_meta = bytearray(orig_raw[atlas_meta_off:used_rects_off])
    struct.pack_into("<iii", atlas_meta, 32, atlas_w, atlas_h, padding)

    # Build new GlyphTable (sorted by glyph_index) and CharacterTable (sorted by codepoint)
    glyph_buf = bytearray(struct.pack("<I", len(glyphs)))
    char_buf = bytearray(struct.pack("<I", len(glyphs)))
    used_buf = bytearray(struct.pack("<I", len(glyphs)))

    for g in glyphs:
        glyph_buf += struct.pack(
            "<I5f4ifii",
            g.glyph_index,
            g.width,
            g.height,
            g.bearing_x,
            g.bearing_y + y_offset,
            g.advance,
            g.rect_x,
            g.rect_y,
            g.rect_w,
            g.rect_h,
            1.0,  # m_Scale
            0,    # m_AtlasIndex
            0,    # m_ClassDefinitionType
        )
        char_buf += struct.pack("<IIIf", 1, g.codepoint, g.glyph_index, 1.0)
        used_buf += struct.pack("<4i", g.rect_x, g.rect_y, g.rect_w, g.rect_h)

    free_buf = struct.pack("<I", 0)
    tail = orig_raw[tail_off:]

    return bytes(prefix) + bytes(glyph_buf) + bytes(char_buf) + bytes(atlas_meta) + bytes(used_buf) + free_buf + tail


def _patch_atlas_texture2d(
    raw: bytes, old_w: int, old_h: int, new_w: int, new_h: int
) -> bytes:
    """Update Texture2D m_Width, m_Height, m_CompleteImageSize, m_PlatformBlob sizes, and m_StreamData.size."""
    buf = bytearray(raw)
    name_len = struct.unpack_from("<I", buf, 0)[0]
    pos = (4 + name_len + 3) & ~3
    # Skip 4 bytes after aligned m_Name (m_ForcedFallbackFormat/flags in Unity 6000.0)
    pos += 4
    cur_w, cur_h, cur_sz = struct.unpack_from("<III", buf, pos)
    old_sz = old_w * old_h
    new_sz = new_w * new_h
    if (cur_w, cur_h, cur_sz) != (old_w, old_h, old_sz):
        raise ValueError(f"Unexpected Texture2D dims/size: {(cur_w, cur_h, cur_sz)} != {(old_w, old_h, old_sz)}")
    struct.pack_into("<III", buf, pos, new_w, new_h, new_sz)

    # Locate m_StreamData via 'archive:/CAB-' path string (layout: u64 offset, u32 size, u32 path_len, path)
    arch_idx = buf.find(b"archive:/CAB-")
    if arch_idx < 16:
        raise ValueError("Could not locate m_StreamData in Texture2D")
    stream_size_off = arch_idx - 8
    if struct.unpack_from("<I", buf, stream_size_off)[0] != old_sz:
        raise ValueError("Unexpected m_StreamData.size in Texture2D")
    struct.pack_into("<I", buf, stream_size_off, new_sz)

    # Update Switch 2 m_PlatformBlob trailing two u32 size fields (right before m_StreamData.offset)
    old_pair = struct.pack("<II", old_sz, old_sz)
    blob_pair_off = buf.find(old_pair, pos + 12, stream_size_off - 8)
    if blob_pair_off == -1:
        raise ValueError("Could not locate m_PlatformBlob size pair in Texture2D")
    struct.pack_into("<II", buf, blob_pair_off, new_sz, new_sz)
    return bytes(buf)


def _shift_texture2d_stream_offset(raw: bytes, min_offset: int, delta: int) -> bytes | None:
    """Shift a Texture2D's m_StreamData.offset by delta if it sits at or after min_offset in .resS."""
    arch_idx = raw.find(b"archive:/CAB-")
    if arch_idx < 16:
        return None
    offset_pos = arch_idx - 16
    cur_off = struct.unpack_from("<Q", raw, offset_pos)[0]
    if cur_off < min_offset:
        return None
    buf = bytearray(raw)
    struct.pack_into("<Q", buf, offset_pos, cur_off + delta)
    return bytes(buf)


def _patch_material_tex_dims(raw: bytes, old_w: int, old_h: int, new_w: int, new_h: int) -> bytes | None:
    """Update _TextureWidth / _TextureHeight floats in a TMP Material if present."""
    buf = bytearray(raw)
    changed = False
    for prop, ov, nv in (
        (b"\x0d\x00\x00\x00_TextureWidth\x00\x00\x00", float(old_w), float(new_w)),
        (b"\x0e\x00\x00\x00_TextureHeight\x00\x00", float(old_h), float(new_h)),
    ):
        if ov == nv:
            continue
        needle = prop + struct.pack("<f", ov)
        idx = buf.find(needle)
        if idx != -1:
            struct.pack_into("<f", buf, idx + len(prop), nv)
            changed = True
    return bytes(buf) if changed else None


def patch_font_bundles(
    game_dir: pathlib.Path,
    out_dir: pathlib.Path,
    font_dir: pathlib.Path,
    targets: list[FontTarget],
) -> list[pathlib.Path]:
    bake_cache: dict[tuple[str, str, int, int, int, int, int, int], tuple[list[BakedGlyph], float, float, bytes]] = {}
    written: list[pathlib.Path] = []

    for target in targets:
        fp = font_dir / target.font
        if not fp.is_file():
            raise FileNotFoundError(f"Font not found: {fp}")
        fi = target.font_index
        pt, pad = target.point_size, target.padding
        aw, ah = target.atlas_w, target.atlas_h
        cs_key = str(target.charset.resolve()) if (target.charset and target.charset.is_file()) else "default"
        cache_key = (cs_key, str(fp.resolve()), fi, pt, pad, aw, ah, target.gobs_per_block)
        if cache_key not in bake_cache:
            t0 = time.time()
            codepoints = filter_supported_codepoints(fp, load_charset(target.charset), fi)
            src_desc = target.charset.name if (target.charset and target.charset.is_file()) else "built-in GB2312"
            print(
                f"[Bake] Baking {len(codepoints)} glyphs ({src_desc}) from {fp.name} "
                f"(pt={pt}, pad={pad})..."
            )
            glyphs, (ascent, descent) = bake_glyphs(fp, codepoints, pt, pad, 2, fi)
            print(f"[Bake] Packing & swizzling {aw}x{ah} SDF atlas...")
            atlas_linear = pack_atlas(glyphs, aw, ah, pad)
            atlas_swizzled = swizzle_ampere_alpha8(atlas_linear, target.gobs_per_block)
            print(f"[Bake] Done in {time.time() - t0:.1f}s")
            bake_cache[cache_key] = (glyphs, ascent, descent, atlas_swizzled)

        glyphs, ascent, descent, atlas_swizzled = bake_cache[cache_key]
        t1 = time.time()
        src_path = game_dir / target.bundle_rel
        if not src_path.is_file():
            raise FileNotFoundError(f"Bundle not found: {src_path}")

        print(f"[{target.name}] Loading {src_path.name} ({src_path.stat().st_size:,} B)...")
        orig_bytes = src_path.read_bytes()
        container = bundle_tool.Container(orig_bytes)
        assert container.bundle is not None
        b = container.bundle

        sf_ni: int | None = None
        mb_obj_idx: int | None = None
        tex_obj_idx: int | None = None
        for ni, sf in container.sfs.items():
            for idx, obj in enumerate(sf.objects):
                if obj["path_id"] == target.mb_path_id:
                    sf_ni, mb_obj_idx = ni, idx
                elif obj["path_id"] == target.tex_path_id:
                    tex_obj_idx = idx
        if sf_ni is None or mb_obj_idx is None or tex_obj_idx is None:
            raise RuntimeError(f"MonoBehaviour/Texture2D PathID not found in {src_path.name}")

        ress_ni: int | None = None
        for ni, node in enumerate(b.nodes):
            if node[3].endswith(b".resS"):
                ress_ni = ni
                break
        if ress_ni is None:
            raise RuntimeError(f".resS node not found in {src_path.name}")

        orig_atlas_size = target.orig_atlas_w * target.orig_atlas_h
        orig_ress = b.payloads[ress_ni]
        orig_atlas_slice = orig_ress[target.atlas_offset : target.atlas_offset + orig_atlas_size]
        check_linear = deswizzle_ampere_alpha8(
            orig_atlas_slice, target.orig_atlas_w, target.orig_atlas_h, target.gobs_per_block
        )
        if swizzle_ampere_alpha8(check_linear, target.gobs_per_block) != orig_atlas_slice:
            raise RuntimeError(f"[{target.name}] Ampere swizzle round-trip self-check failed")

        sf = container.sfs[sf_ni]
        orig_mb = sf.raw(mb_obj_idx)
        new_mb = rebuild_tmp_monobehaviour(orig_mb, glyphs, pt, ascent, descent, aw, ah, pad, target.use_font_metrics, target.y_offset)
        print(
            f"[{target.name}] MonoBehaviour: {len(orig_mb):,} B -> {len(new_mb):,} B "
            f"({len(glyphs)} glyphs, {aw}x{ah}, pt={pt}, pad={pad})"
        )

        obj_edits: dict[int, bytes] = {mb_obj_idx: new_mb}
        new_atlas_size = aw * ah
        assert len(atlas_swizzled) == new_atlas_size

        if (aw, ah) != (target.orig_atlas_w, target.orig_atlas_h):
            delta = new_atlas_size - orig_atlas_size
            obj_edits[tex_obj_idx] = _patch_atlas_texture2d(
                sf.raw(tex_obj_idx), target.orig_atlas_w, target.orig_atlas_h, aw, ah
            )
            shifted_tex = 0
            patched_mats = 0
            for idx, obj in enumerate(sf.objects):
                if idx in obj_edits:
                    continue
                if obj["class_id"] == 28:  # Texture2D
                    upd = _shift_texture2d_stream_offset(sf.raw(idx), target.atlas_offset + orig_atlas_size, delta)
                    if upd is not None:
                        obj_edits[idx] = upd
                        shifted_tex += 1
                elif obj["class_id"] == 21:  # Material
                    upd = _patch_material_tex_dims(
                        sf.raw(idx), target.orig_atlas_w, target.orig_atlas_h, aw, ah
                    )
                    if upd is not None:
                        obj_edits[idx] = upd
                        patched_mats += 1
            print(
                f"[{target.name}] Resized atlas {target.orig_atlas_w}x{target.orig_atlas_h} -> {aw}x{ah}: "
                f"shifted {shifted_tex} .resS textures, updated {patched_mats} materials"
            )

        payloads = list(b.payloads)
        payloads[sf_ni] = sf.with_objects(obj_edits)
        payloads[ress_ni] = (
            orig_ress[: target.atlas_offset]
            + atlas_swizzled
            + orig_ress[target.atlas_offset + orig_atlas_size :]
        )

        print(f"[{target.name}] Matching Addressables CRC-32 (data + file)...")
        forge, extra = bundle_tool.match_crc(
            b,
            payloads,
            {"data": zlib.crc32(b.stream), "file": zlib.crc32(orig_bytes)},
            ("data", "file"),
        )

        new_bundle, new_stream = b.assemble(payloads, forge, extra or b"")
        assert zlib.crc32(new_stream) == zlib.crc32(b.stream), "data CRC-32 mismatch"
        assert zlib.crc32(new_bundle) == zlib.crc32(orig_bytes), "file CRC-32 mismatch"

        out_path = out_dir / target.bundle_rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(new_bundle)
        print(f"[{target.name}] Wrote {out_path} ({len(new_bundle):,} B, CRC-32 matched) in {time.time() - t1:.1f}s")
        written.append(out_path)
    return written


def main() -> None:
    ap = argparse.ArgumentParser(description="Bake Chinese TMP SDF font into Shine Post Switch 2 bundles")
    ap.add_argument("--game-dir", type=pathlib.Path, default=ROOT / "raw")
    ap.add_argument("--out-dir", type=pathlib.Path, default=ROOT / "build")
    ap.add_argument("--font-dir", type=pathlib.Path, default=ROOT / "fonts")
    ap.add_argument("--target", default="all", help="Comma-separated targets: common,title00,title01 or 'all'")
    args = ap.parse_args()

    keys = list(TARGETS.keys()) if args.target == "all" else [k.strip() for k in args.target.split(",") if k.strip()]
    patch_font_bundles(
        game_dir=args.game_dir,
        out_dir=args.out_dir,
        font_dir=args.font_dir,
        targets=[TARGETS[k] for k in keys],
    )


if __name__ == "__main__":
    main()
