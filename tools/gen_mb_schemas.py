#!/usr/bin/env python3

import argparse
import collections
import json
import re
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sp_tool

_NS_RE = re.compile(r"^// Namespace:\s*(.*)$")
_TYPE_RE = re.compile(
    r"^(?:public|internal|private|protected)\s+(?:sealed\s+|abstract\s+|static\s+)*(class|struct|enum)\s+([^\s:<]+)(?:<[^>]+>)?(?:\s*:\s*([^\n/{]+))?"
)
_FIELD_RE = re.compile(
    r"^\t(public|private|protected|internal)\s+(?:(static|const|readonly)\s+)*([^\s]+(?:<[^>]+>)?(?:\[\])?)\s+([^\s;]+)\s*;"
)

# Fixed-size Unity / C# primitives and common structs (byte sizes when aligned)
_FIXED_SIZES: dict[str, int] = {
    "bool": 1,
    "byte": 1,
    "sbyte": 1,
    "short": 2,
    "ushort": 2,
    "char": 2,
    "int": 4,
    "uint": 4,
    "float": 4,
    "long": 8,
    "ulong": 8,
    "double": 8,
    "Color32": 4,
    "LayerMask": 4,
    "Vector2": 8,
    "Vector2Int": 8,
    "Vector3": 12,
    "Vector3Int": 12,
    "Vector4": 16,
    "Color": 16,
    "Quaternion": 16,
    "Rect": 16,
    "RectInt": 16,
    "Bounds": 24,
    "BoundsInt": 24,
    "Matrix4x4": 64,
    "Hash128": 16,
    "PropertyName": 4,
}

_UNITY_OBJ_ROOTS = {
    "UnityEngine.Object",
    "Object",
    "Component",
    "Behaviour",
    "MonoBehaviour",
    "ScriptableObject",
    "PlayableAsset",
    "TrackAsset",
    "Asset",
    "Texture",
    "Texture2D",
    "Material",
    "Mesh",
    "AudioClip",
    "AnimationClip",
    "GameObject",
    "Transform",
    "RectTransform",
    "Shader",
    "Sprite",
    "Font",
    "TMP_FontAsset",
    "TMP_SpriteAsset",
    "TimelineAsset",
    "PlayableDirector",
}

_STOP_BASES = {"MonoBehaviour", "ScriptableObject", "PlayableAsset", "TrackAsset", "Object", "ValueType", "Enum"}


def parse_dump_cs(dump_path: Path) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """Parse all classes, structs, and enums from Il2CppDump/dump.cs."""
    types: dict[str, dict] = {}
    short_to_full: dict[str, list[str]] = collections.defaultdict(list)
    cur_ns = ""
    cur_attrs: list[str] = []
    cur_type: dict | None = None
    in_fields = False
    field_attrs: list[str] = []

    with dump_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\r\n")
            if cur_type is None:
                m_ns = _NS_RE.match(line)
                if m_ns:
                    cur_ns = m_ns.group(1).strip()
                    cur_attrs = []
                    continue
                s = line.strip()
                if s.startswith("[") and s.endswith("]"):
                    cur_attrs.append(s)
                    continue
                m_t = _TYPE_RE.match(s)
                if m_t:
                    kind, name, bases_raw = m_t.groups()
                    bases = [b.strip().split("<")[0] for b in (bases_raw or "").split(",") if b.strip()]
                    full = f"{cur_ns}.{name}" if cur_ns else name
                    cur_type = {
                        "kind": kind,
                        "ns": cur_ns,
                        "name": name,
                        "full": full,
                        "bases": bases,
                        "serializable": any("Serializable" in a for a in cur_attrs),
                        "fields": [],
                    }
                    types[full] = cur_type
                    short_to_full[name].append(full)
                    in_fields = False
                    field_attrs = []
                elif s and not s.startswith("//"):
                    cur_attrs = []
                continue

            if line == "}":
                cur_type = None
                cur_attrs = []
                in_fields = False
                field_attrs = []
                continue

            s = line.strip()
            if s == "// Fields":
                in_fields = True
                field_attrs = []
                continue
            if s in ("// Properties", "// Methods"):
                in_fields = False
                field_attrs = []
                continue
            if not in_fields:
                continue
            if s.startswith("[") and s.endswith("]"):
                field_attrs.append(s)
                continue
            m_f = _FIELD_RE.match(line)
            if m_f:
                vis, mod, ftype, fname = m_f.groups()
                is_static = mod in ("static", "const")
                has_sf = any("SerializeField" in a for a in field_attrs)
                non_ser = any("NonSerialized" in a for a in field_attrs)
                field_attrs = []
                if not is_static and not non_ser and (vis == "public" or has_sf):
                    cur_type["fields"].append((ftype, fname))
            elif s and not s.startswith("//"):
                field_attrs = []

    return types, short_to_full


def _resolve_type(name: str, ns_hint: str, types: dict[str, dict], short_to_full: dict[str, list[str]]) -> str | None:
    if name in types:
        return name
    if ns_hint:
        cand = f"{ns_hint}.{name}"
        if cand in types:
            return cand
    cands = short_to_full.get(name, [])
    return cands[0] if len(cands) == 1 else (cands[0] if cands else None)


def _is_subclass_of(
    full: str,
    targets: set[str],
    types: dict[str, dict],
    short_to_full: dict[str, list[str]],
    seen: set[str] | None = None,
) -> bool:
    if seen is None:
        seen = set()
    if full in seen:
        return False
    seen.add(full)
    t = types.get(full)
    if not t:
        return False
    for b in t["bases"]:
        if b in targets:
            return True
        b_full = _resolve_type(b, t["ns"], types, short_to_full)
        if b_full and _is_subclass_of(b_full, targets, types, short_to_full, seen):
            return True
    return False


def _compile_fields(
    full: str,
    types: dict[str, dict],
    short_to_full: dict[str, list[str]],
    prefix: str = "",
    seen: set[str] | None = None,
) -> list[dict] | None:
    """Compile a Unity-serializable type's fields into schema ops, or None if unsupported."""
    if seen is None:
        seen = set()
    if full in seen:
        return None
    t = types.get(full)
    if not t:
        return None

    ops: list[dict] = []
    # Base class fields first (skip Unity root classes)
    for b in t["bases"]:
        if b in _STOP_BASES or b.startswith("I"):
            continue
        b_full = _resolve_type(b, t["ns"], types, short_to_full)
        if b_full:
            sub = _compile_fields(b_full, types, short_to_full, prefix, seen | {full})
            if sub is None:
                return None
            ops.extend(sub)

    for ftype, fname in t["fields"]:
        fid = f"{prefix}{fname}" if prefix else fname
        is_list = False
        elem_type = ftype
        if elem_type.endswith("[]"):
            is_list = True
            elem_type = elem_type[:-2]
        elif elem_type.startswith("List<") and elem_type.endswith(">"):
            is_list = True
            elem_type = elem_type[5:-1]

        elem_ops: list[dict] | None = None
        if elem_type == "string":
            elem_ops = [{"op": "str", "id": f"{fid}_{{i}}" if is_list else fid}]
        elif elem_type in _FIXED_SIZES:
            sz = _FIXED_SIZES[elem_type]
            # Unity aligns bool/byte/short to 4 bytes at field/struct boundaries in most contexts
            aligned_sz = 4 if sz < 4 and not is_list else sz
            elem_ops = [{"op": "skip", "size": aligned_sz}]
        elif elem_type in _UNITY_OBJ_ROOTS:
            elem_ops = [{"op": "skip", "size": 12}]
        else:
            e_full = _resolve_type(elem_type, t["ns"], types, short_to_full)
            if e_full is None:
                return None
            et = types[e_full]
            if et["kind"] == "enum":
                elem_ops = [{"op": "skip", "size": 4}]
            elif _is_subclass_of(e_full, _UNITY_OBJ_ROOTS, types, short_to_full):
                elem_ops = [{"op": "skip", "size": 12}]
            elif et["serializable"] or et["kind"] == "struct":
                sub_prefix = f"{fid}_{{i}}." if is_list else f"{fid}."
                elem_ops = _compile_fields(e_full, types, short_to_full, sub_prefix, seen | {full})
                if elem_ops is None:
                    return None
            else:
                return None

        if is_list:
            ops.append({"op": "list", "elem": elem_ops})
        else:
            ops.extend(elem_ops)

    return _merge_skips(ops)


def _merge_skips(ops: list[dict]) -> list[dict]:
    out: list[dict] = []
    for op in ops:
        if op["op"] == "skip" and out and out[-1]["op"] == "skip":
            out[-1] = {"op": "skip", "size": out[-1]["size"] + op["size"]}
        elif op["op"] == "list":
            out.append({"op": "list", "elem": _merge_skips(op["elem"])})
        else:
            out.append(op)
    return out


def _has_str_op(ops: list[dict]) -> bool:
    return any(
        op["op"] == "str" or (op["op"] == "list" and _has_str_op(op["elem"]))
        for op in ops
    )


def _collect_monoscript_pids(raw_dir: Path) -> dict[str, set[int]]:
    """Scan globalgamemanagers.assets and sample bundles for MonoScript full_name -> {path_ids}."""
    by_full: dict[str, set[int]] = collections.defaultdict(set)
    ggm = raw_dir / "romfs/Data/globalgamemanagers.assets"
    if ggm.is_file():
        sf = sp_tool.Serialized(ggm.read_bytes())
        for idx, obj in enumerate(sf.objects):
            if obj["class_id"] != 115:
                continue
            r = sf.raw(idx)
            nlen = struct.unpack_from("<I", r, 0)[0]
            pos = 4 + ((nlen + 3) & ~3) + 20
            clen = struct.unpack_from("<I", r, pos)[0]
            cls = r[pos + 4 : pos + 4 + clen].decode("utf-8", "replace")
            pos = pos + 4 + ((clen + 3) & ~3)
            nslen = struct.unpack_from("<I", r, pos)[0]
            ns = r[pos + 4 : pos + 4 + nslen].decode("utf-8", "replace")
            full = f"{ns}.{cls}" if ns else cls
            by_full[full].add(obj["path_id"])
    return by_full


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dump", type=Path, default=Path("Il2CppDump/dump.cs"))
    ap.add_argument("--raw", type=Path, default=Path("raw"))
    ap.add_argument("-o", "--output", type=Path, default=Path(__file__).resolve().parent / "mb_schemas.json")
    args = ap.parse_args()

    types, short_to_full = parse_dump_cs(args.dump)
    ms_pids = _collect_monoscript_pids(args.raw)

    # Known verified/active bundle script overrides (Timeline / TrackAsset have native C++ fields)
    known_active: dict[str, dict] = {
        "MonitorTextClip": {
            "name": "MonitorTextClip",
            "full_name": "MonitorTextClip",
            "subtype": "mb_monitortext",
            "script_path_id": -9140479448668669364,
            "tail": 0,
            "fields": [
                {"op": "str", "id": "text"},
                {"op": "skip", "size": 32},
            ],
        },
        "Queen.Live.LiveLyricsBlockTrack": {
            "name": "LiveLyricsBlockTrack",
            "full_name": "Queen.Live.LiveLyricsBlockTrack",
            "subtype": "mb_lyrictrack",
            "script_path_id": -5555856637385731320,
            "tail": 4,
            "fields": [
                {"op": "skip", "size": 56},
                {
                    "op": "list",
                    "elem": [
                        {"op": "skip", "size": 288},
                        {"op": "str", "id": "clip_{i}"},
                    ],
                },
            ],
        },
    }

    scripts: list[dict] = list(known_active.values())
    unity_roots = {"MonoBehaviour", "ScriptableObject", "PlayableAsset"}
    generated_cnt = 0

    for full in sorted(types):
        if full in known_active:
            continue
        if not _is_subclass_of(full, unity_roots, types, short_to_full):
            continue
        ops = _compile_fields(full, types, short_to_full)
        if not ops or not _has_str_op(ops):
            continue
        # Simplify single-field MonitorTextClip-like name
        t = types[full]
        sub = f"mb_{re.sub(r'[^a-z0-9]+', '_', t['name'].lower()).strip('_')}"
        pids = sorted(ms_pids.get(full, ()))
        entry: dict = {
            "name": t["name"],
            "full_name": full,
            "subtype": sub,
            "tail": 0,
            "fields": ops,
        }
        if pids:
            entry["script_path_id"] = pids[0]
            if len(pids) > 1:
                entry["script_path_ids"] = pids
        scripts.append(entry)
        generated_cnt += 1

    out_obj = {"version": 1, "scripts": scripts}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(out_obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[gen_mb_schemas] wrote {len(scripts)} schemas ({len(known_active)} overrides, {generated_cnt} generated from dump.cs) -> {args.output}")


if __name__ == "__main__":
    main()
