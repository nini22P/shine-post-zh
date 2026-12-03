"""TextAsset (MESG / JSON / Queen.Table), MonoBehaviour schema text handlers, speaker resolution, and CSV utilities."""
from __future__ import annotations

import collections
import csv
import json
from pathlib import Path
import re
import struct
from typing import Any

from .unity import align

MESG_HEADER_LEN = 0x28
MESG_CTRL_LEN = {0x01: 4, 0x02: 0, 0x03: 2, 0x04: 0, 0x0F: 2, 0x10: 0, 0x11: 2}
MESG_TOKEN_RE = re.compile(r"\{\{(?:[0-9A-F]{2}(?::[0-9A-F]+)?|RAW:[0-9A-F]{2})\}\}")
MESG_LOCK_RE = re.compile(r"\{\{[^{}\n]*\}\}|\$\[[^\]\n]*\]|\$\([^)\n]*\)|</?[A-Za-z]+(?:=[^<>\s\n]*)?(?:\s+[A-Za-z0-9_-]+=[^<>\s\n]*)*>")
MESG_SPECIAL_RE = re.compile(rb"[\x00-\x08\x0b-\x1f\xff]")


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
    out: list[str] = []
    p, buf = 0, bytearray()
    def flush() -> None:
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
    rows: list[tuple[str, str, str]] = []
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
    parts: list[str] = []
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
    rows: list[tuple[str, str, str]] = []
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
    new_td_st = align(ta_st + new_ta_sz, 16)
    new_rel_st = align(new_td_st + td_sz, 16)
    new_rel_end = align(new_rel_st + rel_num * 4, 16)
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
        out += b"\0" * (align(len(out), 16) - len(out))
    return bytes(out), applied


# =============================================================================
# MonoBehaviour Schema-Driven Text Handlers
# =============================================================================
_MB_SCHEMA_PATH = Path(__file__).resolve().parent.parent / "mb_schemas.json"


def _load_mb_schemas() -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load declarative MonoBehaviour schemas -> (by_script_pid, by_full_name, by_subtype)."""
    if not _MB_SCHEMA_PATH.is_file():
        return {}, {}, {}
    cfg = json.loads(_MB_SCHEMA_PATH.read_text("utf-8"))
    by_pid: dict[int, dict[str, Any]] = {}
    by_full: dict[str, dict[str, Any]] = {}
    by_sub: dict[str, dict[str, Any]] = {}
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
    return txt, off + 4 + align(slen, 4)


def _pack_u_str(text: str, endian: str = "<") -> bytes:
    """Encode a UTF-8 string with u32 length prefix and 4-byte zero padding."""
    raw = text.encode("utf-8")
    pad = align(len(raw), 4) - len(raw)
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


def parse_monoscript_full_name(raw: bytes, endian: str = "<") -> str:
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
    fields: list[dict[str, Any]],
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


def looks_like_script_monobehaviour(raw: bytes, endian: str = "<") -> tuple[str, str] | None:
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
        pos = align(32 + nlen, 4)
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
    hdr = looks_like_script_monobehaviour(raw, endian)
    if hdr is None:
        return "", {}
    _, msg_file = hdr
    nlen = struct.unpack_from(endian + "I", raw, 28)[0]
    pos = align(32 + nlen, 4)
    slen = struct.unpack_from(endian + "I", raw, pos)[0]
    off = align(pos + 4 + slen, 4)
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
                            off = align(se_off + 4 + se_len, 4)
                            continue
                    except UnicodeDecodeError:
                        pass
        off += 4
    return msg_file, res


# =============================================================================
# Translation Validation (non-blocking warnings during build)
# =============================================================================
def check_csv_rows(rows: list[dict[str, str]], ignore_tokens: tuple[str, ...] = ()) -> None:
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
        # else:
        #     c_src_nl, c_tr_nl = src.count("\n"), tr.count("\n")
        #     if c_tr_nl > c_src_nl:
        #         warns += 1
        #         print(f"  WARN (extra \\n): {asset}#{eid}: text={c_src_nl} < translation={c_tr_nl}")
    if warns:
        print(f"[import] warning: {warns} translation check warning(s) (imported anyway)")


CSV_REQUIRED_COLS = ("handler", "asset", "entry_id", "translation")


def filter_valid_csvs(csv_files: list[Path]) -> list[Path]:
    """Sort CSVs by filename and keep only those containing all required translation header columns."""
    valid: list[Path] = []
    for csv_path in sorted(csv_files, key=lambda p: (p.name.lower(), str(p).lower())):
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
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
