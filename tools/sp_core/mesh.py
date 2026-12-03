"""Unity 6000.0 Mesh (43) <-> glTF 2.0 (.glb) export and import."""
from __future__ import annotations

import collections
import json
from pathlib import Path
import struct
from typing import Any, Callable
import zlib

from .unity import (
    CLASS_GAMEOBJECT,
    CLASS_MESHFILTER,
    CLASS_MESHRENDERER,
    CLASS_SKINNEDMESHRENDERER,
    CLASS_TRANSFORM,
    FormatError,
    Serialized,
    align,
    need_imaging,
)

TransformTuple = tuple[
    int,
    tuple[float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float],
    list[tuple[int, int]],
    tuple[int, int],
]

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
            o = align(o + n, 4)
            return s

        self.name = rstr()
        self.submeshes_off = o
        n_sub = u32()
        self.submeshes: list[dict[str, Any]] = []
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
        o = align(o + idx_len, 4)

        self.vertex_count = u32()
        n_chan = u32()
        self.channels: list[tuple[int, int, int, int]] = []
        for _ in range(n_chan):
            self.channels.append((raw[o], raw[o + 1], raw[o + 2], raw[o + 3]))
            o += 4
        vdata_len = u32()
        self.vertex_data = raw[o : o + vdata_len]
        o = align(o + vdata_len, 4)

        # CompressedMesh (preserve verbatim)
        comp_start = o
        for pi in range(10):
            _ = u32()
            if pi in (0, 1, 2, 3, 7):
                o += 8
            dlen = u32(); o = align(o + dlen, 4)
            o += 4
        o += 4  # m_UVInfo
        self.compressed_mesh_raw = raw[comp_start:o]

        self.local_aabb = struct.unpack_from(e + "6f", raw, o); o += 24
        self.post_aabb_start = o
        o += 8  # m_MeshUsageFlags + m_CookingOptions
        c1 = u32(); o = align(o + c1, 4)
        c2 = u32(); o = align(o + c2, 4)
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
        np, _ = need_imaging()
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
            cur = align(cur + stream_strides[st] * self.vertex_count, 16)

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

    def decode_indices(self) -> Any:
        np, _ = need_imaging()
        dt = np.dtype(self.endian + ("u4" if self.index_format == 1 else "u2"))
        return np.frombuffer(self.index_buffer, dtype=dt)

    def decode_blendshapes(self) -> list[tuple[str, Any, Any | None, Any | None]]:
        """Return list of (name, dpos(V,3), dnorm(V,3)|None, dtan(V,3)|None) in Unity coords."""
        np, _ = need_imaging()
        if not self.shape_channels or not self.shape_verts_raw:
            return []
        sv_dt = np.dtype([
            ("pos", "<f4", (3,)), ("norm", "<f4", (3,)), ("tan", "<f4", (3,)), ("idx", "<u4"),
        ])
        sv = np.frombuffer(self.shape_verts_raw, dtype=sv_dt)
        out: list[tuple[str, Any, Any, Any]] = []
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


def _parse_transform(raw: bytes, e: str = "<") -> TransformTuple:
    go_fid, go_pid = struct.unpack_from(e + "iq", raw, 0)
    rot_raw = struct.unpack_from(e + "4f", raw, 12)
    pos_raw = struct.unpack_from(e + "3f", raw, 28)
    scl_raw = struct.unpack_from(e + "3f", raw, 40)
    rot = (float(rot_raw[0]), float(rot_raw[1]), float(rot_raw[2]), float(rot_raw[3]))
    pos = (float(pos_raw[0]), float(pos_raw[1]), float(pos_raw[2]))
    scl = (float(scl_raw[0]), float(scl_raw[1]), float(scl_raw[2]))
    nc = struct.unpack_from(e + "i", raw, 52)[0]
    o = 56
    children: list[tuple[int, int]] = []
    for _ in range(nc):
        cf, cp = struct.unpack_from(e + "iq", raw, o); o += 12
        children.append((cf, cp))
    pf, pp = struct.unpack_from(e + "iq", raw, o)
    return go_pid, pos, rot, scl, children, (pf, pp)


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
            mats: list[tuple[int, int]] = []
            ok = True
            for k in range(cnt):
                fid, pid = struct.unpack_from(e + "iq", raw, base + 4 + k * 12)
                if not (0 <= fid <= 64):
                    ok = False; break
                mats.append((fid, pid))
            if ok and any(pid != 0 for _, pid in mats):
                return mats
    return []


def find_mesh_context(
    sf: Serialized, mesh_pid: int
) -> tuple[list[int], list[tuple[int, int]], dict[int, str], dict[int, TransformTuple]]:
    """Find (bones_transform_pids, material_pptrs, go_names, transforms) for a Mesh in the same SerializedFile."""
    e = sf.endian
    needle = struct.pack(e + "iq", 0, mesh_pid)
    go_names: dict[int, str] = {}
    transforms: dict[int, TransformTuple] = {}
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


def export_mesh_to_glb(
    mi: MeshInfo,
    ress_bytes: bytes | None,
    out_glb: Path,
    bones_tids: list[int] | None = None,
    go_names: dict[int, str] | None = None,
    transforms: dict[int, TransformTuple] | None = None,
    mat_textures: list[tuple[str, bytes | None]] | None = None,
) -> None:
    """Export Unity MeshInfo (+ optional skeleton, blendshapes, and baseColor PNGs) to binary glTF 2.0 (.glb)."""
    np, _ = need_imaging()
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
    buffer_views: list[dict[str, Any]] = []
    accessors: list[dict[str, Any]] = []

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

    def add_accessor(arr: Any, comp_type: int, acc_type: str, target: int | None = None, calc_minmax: bool = False) -> int:
        arr = np.ascontiguousarray(arr)
        bv = add_view(arr.tobytes(), target)
        acc: dict[str, Any] = {"bufferView": bv, "componentType": comp_type, "count": int(arr.shape[0]), "type": acc_type}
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
    materials: list[dict[str, Any]] = []
    textures: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    if mat_textures:
        for mname, png_bytes in mat_textures:
            mat_def: dict[str, Any] = {"name": mname, "pbrMetallicRoughness": {"metallicFactor": 0.0, "roughnessFactor": 0.9}}
            if png_bytes:
                bv_idx = add_view(png_bytes)
                img_idx = len(images)
                images.append({"bufferView": bv_idx, "mimeType": "image/png"})
                tex_idx = len(textures)
                textures.append({"source": img_idx})
                mat_def["pbrMetallicRoughness"]["baseColorTexture"] = {"index": tex_idx}
            materials.append(mat_def)

    # SubMeshes -> primitives
    primitives: list[dict[str, Any]] = []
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
        prim: dict[str, Any] = {"attributes": dict(base_attrs), "indices": idx_acc, "mode": 4}
        if morph_targets:
            prim["targets"] = morph_targets
        if si < len(materials):
            prim["material"] = si
        primitives.append(prim)

    mesh_obj: dict[str, Any] = {"name": mi.name, "primitives": primitives}
    if target_names:
        mesh_obj["weights"] = [0.0] * len(target_names)
        mesh_obj["extras"] = {"targetNames": target_names}

    nodes: list[dict[str, Any]] = [{"name": mi.name, "mesh": 0}]
    scene_nodes = [0]
    skins: list[dict[str, Any]] = []

    # Optional skeleton export for skinned meshes
    if joints0 is not None and mi.num_bones > 0 and bones_tids and len(bones_tids) == mi.num_bones and transforms and go_names:
        # Collect full ancestor closure of bone transforms so hierarchy is intact
        needed_tids: list[int] = []
        seen_t: set[int] = set()
        for tid in bones_tids:
            cur = tid
            chain: list[int] = []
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

    gltf: dict[str, Any] = {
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


def _read_glb(glb_path: Path) -> tuple[dict[str, Any], bytes]:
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


def _read_gltf_accessor(np: Any, gltf: dict[str, Any], bin_chunk: bytes, acc_idx: int) -> Any:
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
    np, _ = need_imaging()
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

    pos_list: list[Any] = []
    norm_list: list[Any] = []
    tan_list: list[Any] = []
    col_list: list[Any] = []
    uv0_list: list[Any] = []
    uv1_list: list[Any] = []
    w_list: list[Any] = []
    j_list: list[Any] = []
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
            ch_buf += struct.pack(e + "I", len(cb)) + cb + b"\0" * (align(len(cb), 4) - len(cb))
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

    s1_parts: list[Any] = []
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
    out += struct.pack(e + "I", len(name_b)) + name_b + b"\0" * (align(len(name_b), 4) - len(name_b))
    out += new_submeshes_buf
    out += shapes_bytes
    out += orig.mid_section
    out += bytes([0, orig.is_readable, orig.keep_vertices, orig.keep_indices])
    out += struct.pack(e + "iI", idx_fmt, len(idx_buf)) + idx_buf + b"\0" * (align(len(idx_buf), 4) - len(idx_buf))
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
        out += b"\0" * (align(len(sp_b), 4) - len(sp_b))
        out += orig.tail
        return bytes(out), vbuf_bytes

    out += struct.pack(e + "I", len(vbuf_bytes)) + vbuf_bytes + b"\0" * (align(len(vbuf_bytes), 4) - len(vbuf_bytes))
    out += orig.compressed_mesh_raw
    out += struct.pack(e + "6f", *acenter, *aext)
    out += orig.post_aabb_raw
    out += struct.pack(e + "QII", 0, 0, 0) + orig.tail
    return bytes(out), b""
