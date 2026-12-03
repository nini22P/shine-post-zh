"""High-level export and import pipelines (text, textures, meshes, materials -> LayeredFS)."""
from __future__ import annotations

import argparse
import collections
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import struct
import sys
import threading
import time
from typing import Literal, TypedDict

from .index import (
    AssetCache,
    decode_texture_for_pptr,
    ensure_index,
    read_asset_raw,
    resolve_external_pptr,
)
from .material import MaterialInfo, parse_material_texenvs
from .mesh import MeshInfo, export_mesh_to_glb, find_mesh_context, patch_mesh_from_glb
from .text import (
    MB_SUBTYPES,
    check_csv_rows,
    extract_script_speakers,
    filter_valid_csvs,
    json_extract,
    json_patch,
    mb_extract,
    mb_patch,
    mesg_extract,
    mesg_patch,
    parse_adv_speaker_define,
    qtable_extract,
    qtable_patch,
)
from .texture import TexCache, Texture2DInfo, decode_texture2d_to_image, encode_png_for_texture2d
from .unity import (
    CLASS_MATERIAL,
    CLASS_MESH,
    CLASS_MONOBEHAVIOUR,
    CLASS_TEXTASSET,
    CLASS_TEXTURE2D,
    Bundle,
    FormatError,
    Serialized,
    align,
    match_crc,
    need_imaging,
    parse_textasset,
    replace_textasset_script,
)

AssetRow = tuple[str, str, int, int, str, str]
TextAssetRow = tuple[str, str, int, int, str, str, str]


class OverridePlan(TypedDict):
    kind: str
    text: dict[int, tuple[str, str, dict[str, str]]]
    mb: dict[int, tuple[str, str, dict[str, str]]]
    tex: dict[int, Path]
    mesh: dict[int, Path]
    mat: dict[int, Path]

def _load_speakers(db: sqlite3.Connection, raw_dir: Path, workers: int = 1) -> dict[tuple[str, str], str]:
    """Build {(msg_stem, uid_str): speaker_name} from AdvSpeakerDefine + *ScriptAsset MonoBehaviours."""
    spk_def_row = db.execute(
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id FROM assets a JOIN bundles b ON a.bundle_id=b.id "
        "WHERE a.class_id=? AND a.name='AdvSpeakerDefine' LIMIT 1",
        (CLASS_TEXTASSET,),
    ).fetchone()
    if spk_def_row is None:
        return {}
    raw_obj, endian = read_asset_raw(raw_dir, *spk_def_row, {})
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
        local_cache: AssetCache = {}
        found: list[tuple[tuple[str, str], str]] = []
        for rel, kind, ni, pid in items:
            try:
                raw_mb, mb_endian = read_asset_raw(raw_dir, rel, kind, ni, pid, local_cache)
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
    grouped: dict[tuple[str, str, str], list[TextAssetRow]] = collections.OrderedDict()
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
        local_cache: AssetCache = {}
        out_map: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
        for key, rel, kind, ni, pid in items:
            sub, name, _ = key
            raw_obj, endian = read_asset_raw(args.raw, rel, kind, ni, pid, local_cache)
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
# Export Texture2D -> PNG (Alpha8, RGB24, RGBA32, DXT1, DXT5)
# =============================================================================
def _safe_filename(s: str) -> str:
    return re.sub(r'[<>:"/\\|?*]+', "_", s).strip(" .") or "_unnamed"




def _do_export_tex(db: sqlite3.Connection, args: argparse.Namespace, out_dir: Path) -> None:
    need_imaging()
    q = (
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.name, a.sha1 "
        "FROM assets a JOIN bundles b ON a.bundle_id=b.id WHERE a.class_id=?"
    )
    params: list[int | str] = [CLASS_TEXTURE2D]
    if args.filter:
        q += " AND (a.name LIKE ? OR a.address LIKE ? OR b.address LIKE ?)"
        pat = f"%{args.filter}%"
        params.extend([pat, pat, pat])
    rows = db.execute(q + " ORDER BY a.name, a.sha1, b.rel_path", params).fetchall()

    # Deduplicate identical copies sharing (safe_name, content_crc)
    unique_rows: list[AssetRow] = []
    seen_nc: set[tuple[str, str]] = set()
    for r in rows:
        key = (_safe_filename(r[4]).lower(), r[5].lower())
        if key not in seen_nc:
            seen_nc.add(key)
            unique_rows.append(r)

    out_dir.mkdir(parents=True, exist_ok=True)
    by_rel: dict[str, list[AssetRow]] = collections.defaultdict(list)
    for row in unique_rows:
        by_rel[row[0]].append(row)

    def _export_tex_rel(items: list[AssetRow]) -> tuple[int, int, list[str]]:
        local_cache: AssetCache = {}
        ok_n = skip_n = 0
        logs: list[str] = []
        for rel, kind, ni, pid, name, crc8 in items:
            raw_obj, endian = read_asset_raw(args.raw, rel, kind, ni, pid, local_cache)
            ti = Texture2DInfo(raw_obj, endian)
            if ti.width == 0 or ti.height == 0:
                skip_n += 1
                continue
            if ti.image_data:
                px = ti.image_data
            elif ti.stream_path:
                if kind == "bundle":
                    cached = local_cache[rel]
                    if cached[0] != "bundle":
                        skip_n += 1; continue
                    b = cached[1]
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
    need_imaging()
    q = (
        "SELECT b.rel_path, b.kind, a.node_idx, a.path_id, a.name, a.sha1 "
        "FROM assets a JOIN bundles b ON a.bundle_id=b.id WHERE a.class_id=?"
    )
    params: list[int | str] = [CLASS_MESH]
    if args.filter:
        q += " AND (a.name LIKE ? OR a.address LIKE ? OR b.address LIKE ?)"
        pat = f"%{args.filter}%"
        params.extend([pat, pat, pat])
    rows = db.execute(q + " ORDER BY a.name, a.sha1, b.rel_path", params).fetchall()

    unique_rows: list[AssetRow] = []
    seen_nc: set[tuple[str, str]] = set()
    for r in rows:
        key = (_safe_filename(r[4]).lower(), r[5].lower())
        if key not in seen_nc:
            seen_nc.add(key)
            unique_rows.append(r)

    # Sort by rel_path so each bundle is read/decompressed once
    unique_rows.sort(key=lambda r: (r[0], r[2], r[3]))
    out_dir.mkdir(parents=True, exist_ok=True)
    cache: AssetCache = {}
    ext_cache: AssetCache = {}
    tex_png_cache: dict[tuple[str, int, int, int], tuple[str, bytes] | None] = {}
    ok = skipped = 0
    for rel, kind, ni, pid, name, crc8 in unique_rows:
        raw_obj, endian = read_asset_raw(args.raw, rel, kind, ni, pid, cache)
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

        bones_tids, mat_pptrs, go_names, transforms = find_mesh_context(cur_sf, pid)

        # Resolve linked Materials -> BaseColor Texture2D PNGs (same-bundle or cross-bundle via cabs)
        mat_textures: list[tuple[str, bytes | None]] = []
        for mfid, mpid in mat_pptrs:
            mres = resolve_external_pptr(db, args.raw, cur_sf, mfid, mpid, ext_cache)
            if mres is None:
                mat_textures.append((f"Mat_{mpid}", None))
                continue
            mraw, mend, mrel, mkind, _ = mres
            mname, texenvs = parse_material_texenvs(mraw, mend)
            if mfid == 0:
                m_sf = cur_sf
                m_b = cur_bundle
            else:
                m_entry = ext_cache[mrel]
                m_sf = m_entry[2][0] if m_entry[0] == "bundle" else m_entry[2]
                m_b = m_entry[1] if m_entry[0] == "bundle" else None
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
                    dec = decode_texture_for_pptr(db, args.raw, m_rel_use, m_kind_use, m_sf, m_b, tfid, tpid, ext_cache)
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
    params: list[int | str] = [CLASS_MATERIAL]
    if args.filter:
        q += " AND (a.name LIKE ? OR a.address LIKE ? OR b.address LIKE ?)"
        pat = f"%{args.filter}%"
        params.extend([pat, pat, pat])
    rows = db.execute(q + " ORDER BY a.name, a.sha1, b.rel_path", params).fetchall()

    unique_rows: list[AssetRow] = []
    seen_nc: set[tuple[str, str]] = set()
    for r in rows:
        key = (_safe_filename(r[4]).lower(), r[5].lower())
        if key not in seen_nc:
            seen_nc.add(key)
            unique_rows.append(r)

    out_dir.mkdir(parents=True, exist_ok=True)
    by_rel: dict[str, list[AssetRow]] = collections.defaultdict(list)
    for row in unique_rows:
        by_rel[row[0]].append(row)

    def _export_mat_rel(items: list[AssetRow]) -> tuple[int, list[str]]:
        local_cache: AssetCache = {}
        tex_names_cache: dict[tuple[str, int], dict[int, str]] = {}
        ok_n = 0
        logs: list[str] = []
        for rel, kind, ni, pid, name, crc8 in items:
            raw_obj, endian = read_asset_raw(args.raw, rel, kind, ni, pid, local_cache)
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


def _collect_overrides(
    db: sqlite3.Connection,
    csv_files: list[Path],
    tex_files: list[Path],
    mesh_files: list[Path],
    mat_files: list[Path],
    ignore_tokens: tuple[str, ...] = (),
) -> dict[str, OverridePlan]:
    plans: dict[str, OverridePlan] = {}
    bundle_kinds: dict[str, str] = {r[0]: r[1] for r in db.execute("SELECT rel_path, kind FROM bundles")}

    def ensure(rel: str) -> OverridePlan:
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
        check_csv_rows(list(merged_rows.values()), ignore_tokens)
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

    kind_specs: tuple[tuple[Literal["tex", "mesh", "mat"], int, list[Path]], ...] = (
        ("tex", CLASS_TEXTURE2D, tex_files),
        ("mesh", CLASS_MESH, mesh_files),
        ("mat", CLASS_MATERIAL, mat_files),
    )
    for kind_key, cid, files in kind_specs:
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


def _plan_fingerprint(plan: OverridePlan) -> str:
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
    plan: OverridePlan,
    modes: tuple[str, ...],
    ignore_tokens: tuple[str, ...],
    tex_cache: TexCache,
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
            pad_len = align(len(ress_buf), 16) - len(ress_buf)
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
                bones_tids, _, go_names, transforms = find_mesh_context(sf, pid)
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
    csv_files = filter_valid_csvs(csv_files)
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
    pending: list[tuple[str, OverridePlan, str]] = []
    for rel, plan in plans.items():
        fp = _plan_fingerprint(plan)
        out_path = args.output / rel
        if args.cache and not args.force and build_cache.get(rel) == fp and out_path.is_file():
            skipped_cached += 1
            continue
        pending.append((rel, plan, fp))

    # Schedule heaviest targets first (LPT) to avoid multi-core tail stragglers
    pending.sort(key=lambda item: (len(item[1]["tex"]) * 4 + len(item[1]["mesh"]) * 2 + len(item[1]["text"]) + len(item[1]["mb"])), reverse=True)
    tex_cache: TexCache = ({}, threading.Lock())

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
