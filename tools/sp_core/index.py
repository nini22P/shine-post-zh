"""Parallel Unity asset scanner, SQLite index manager, and cross-bundle PPtr/asset loader."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, as_completed
import hashlib
import os
from pathlib import Path
import sqlite3
import struct
import sys
import time
from typing import Any, Literal
import zlib

from .texture import Texture2DInfo, decode_texture2d_to_image
from .text import (
    classify_monobehaviour,
    is_json_captions,
    is_mesg,
    is_qtable,
    looks_like_script_monobehaviour,
    parse_monoscript_full_name,
)
from .unity import (
    CLASS_ASSETBUNDLE,
    CLASS_MATERIAL,
    CLASS_MESH,
    CLASS_MONOBEHAVIOUR,
    CLASS_MONOSCRIPT,
    CLASS_TEXTASSET,
    CLASS_TEXTURE2D,
    SIG,
    Bundle,
    FormatError,
    Serialized,
    align,
    load_all_catalogs,
    lz4_decompress,
    parse_assetbundle_container,
    parse_textasset,
)

AssetCacheEntry = (
    tuple[Literal["bundle"], Bundle, dict[int, Serialized]]
    | tuple[Literal["serialized"], Path, Serialized]
)
AssetCache = dict[str, AssetCacheEntry]
ScannedAsset = tuple[int, int, int, str, str, str, int, str]
ScannedCab = tuple[int, str, int, int]

def resolve_external_pptr(
    db: sqlite3.Connection, raw_dir: Path, sf: Serialized, file_id: int, path_id: int, cache: AssetCache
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
        raw_obj, endian = read_asset_raw(raw_dir, rel, kind, ni, path_id, cache, max_entries=16)
        return raw_obj, endian, rel, kind, cab
    except Exception:
        return None


def decode_texture_for_pptr(
    db: sqlite3.Connection, raw_dir: Path, cur_rel: str, cur_kind: str, cur_sf: Serialized,
    cur_bundle: Bundle | None, fid: int, pid: int, cache: AssetCache,
) -> tuple[Any, str, str, int] | None:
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
            res = resolve_external_pptr(db, raw_dir, cur_sf, fid, pid, cache)
            if res is None:
                return None
            raw_obj, endian, rel, kind, _ = res
            ti = Texture2DInfo(raw_obj, endian)
            cached = cache.get(rel)
            b_obj = cached[1] if (cached is not None and cached[0] == "bundle") else None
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
                o = align(o, 16)
            if (flags & 0x80) or csize > (4 << 20):
                return True, cabs
            if o + csize > len(head):
                fh.seek(0); head = fh.read(o + csize)
            info = head[o : o + csize]
            c = flags & 0x3F
            if c in (2, 3):
                info = lz4_decompress(info, usize)
            elif c != 0:
                return True, cabs
            nb = struct.unpack_from(">I", info, 16)[0]
            p = 20
            blocks: list[tuple[int, int, int]] = []
            for _ in range(nb):
                u_sz, c_sz, b_fl = struct.unpack_from(">IIH", info, p)
                blocks.append((int(u_sz), int(c_sz), int(b_fl)))
                p += 10
            nn = struct.unpack_from(">I", info, p)[0]; p += 4
            nodes: list[tuple[int, int, int]] = []
            for ni in range(nn):
                off, sz, fl = struct.unpack_from(">qqI", info, p); p += 20
                end = info.index(b"\0", p)
                npath = info[p:end].decode("utf-8", "replace")
                p = end + 1
                nodes.append((int(off), int(sz), int(fl)))
                cabs.append((ni, npath, int(sz), int(fl)))
            ser = [nd for nd in nodes if nd[2] & 4]
            if len(ser) != 1:
                return bool(ser), cabs
            data_start = align(o + csize, 16) if (flags & 0x200) else o + csize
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
                        out += lz4_decompress(fh.read(cs), u)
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


def _scan_one_file(
    args: tuple[str, str, int, float, str],
) -> tuple[str, str, int, float, list[ScannedAsset], list[ScannedCab]]:
    abs_path, rel, size, mtime, kind = args
    p = Path(abs_path)
    assets: list[ScannedAsset] = []
    cabs: list[ScannedCab] = []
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
                        fn = parse_monoscript_full_name(s_sf.raw(s_i), s_sf.endian)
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
                        mp = align(4 + mnlen, 4)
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
                        scr_fid_raw, scr_pid_raw = struct.unpack_from(sf.endian + "iq", mraw, 16)
                        scr_fid, scr_pid = int(scr_fid_raw), int(scr_pid_raw)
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
                            scr = looks_like_script_monobehaviour(mraw, sf.endian)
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
        b_updates: list[tuple[str, int]] = []
        for bid, rel in db.execute("SELECT id, rel_path FROM bundles WHERE kind='bundle'"):
            addr = bmap.get(rel.rsplit("/", 1)[-1], "")
            if addr:
                b_updates.append((addr, int(bid)))
        if b_updates:
            db.executemany("UPDATE bundles SET address=? WHERE id=?", b_updates)
        a_updates: list[tuple[str, int]] = []
        for rowid, cont in db.execute("SELECT rowid, container FROM assets WHERE container != ''"):
            addr = cmap.get(cont, "")
            if addr:
                a_updates.append((addr, int(rowid)))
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
def read_asset_raw(
    raw_dir: Path,
    rel_path: str,
    kind: str,
    node_idx: int,
    path_id: int,
    cache: AssetCache,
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
