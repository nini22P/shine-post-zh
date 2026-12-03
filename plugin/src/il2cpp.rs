use alloc::string::String;

use crate::rtld::main_base;

/// Verified helper RVAs for Shine Post: Be Your IDOL! (Ounce, Build ID 9a5144c4...)
/// Hook target RVAs live in `plugin/hooks_table.rs`.
pub mod rva {
    pub const IL2CPP_ARRAY_NEW_SPECIFIC: usize = 0x0081_22D0;
    pub const IL2CPP_OBJECT_NEW: usize = 0x0081_2550;
    pub const IL2CPP_INIT_RUNTIME_METADATA: usize = 0x0081_21C0;
    pub const GOT_FONT_TYPEINFO: usize = 0x08BD_7278;
    pub const GLOBAL_METADATA_PTR: usize = 0x095B_7870;

    pub const OBJECT_GET_NAME: usize = 0x0545_1620;
    pub const STRING_FAST_ALLOCATE: usize = 0x042D_6860;
    pub const FONT_CTOR: usize = 0x055A_2A20;
    pub const TMP_FONT_ASSET_CREATE_FROM_FONT: usize = 0x0529_DF60;
    pub const TMP_FONT_ASSET_GET_ATLAS_TEXTURE: usize = 0x0529_D250;
    pub const TMP_SETTINGS_GET_FALLBACK_FONTS: usize = 0x052E_61B0;
    pub const MATERIAL_GET_SHADER: usize = 0x053D_E330;
    pub const MATERIAL_SET_SHADER: usize = 0x053D_E490;
    pub const MATERIAL_SET_MAIN_TEXTURE: usize = 0x053D_ECE0;
    pub const MATERIAL_COPY_PROPS: usize = 0x053E_45A0;
    pub const MATERIAL_SET_FLOAT: usize = 0x053E_9BE0;
}

#[repr(C)]
pub struct Il2CppClass1 {
    pub image: *const core::ffi::c_void,
    pub gc_desc: *const core::ffi::c_void,
    pub name: *const u8,
    pub namespaze: *const u8,
}

#[repr(C)]
pub struct Il2CppClass {
    pub _1: Il2CppClass1,
}

#[repr(C)]
pub struct Il2CppObject {
    pub klass: *mut Il2CppClass,
    pub monitor: *mut core::ffi::c_void,
}

#[repr(C)]
pub struct SystemByteArray {
    pub obj: Il2CppObject,
    pub bounds: *const core::ffi::c_void,
    pub max_length: usize,
    pub items: [u8; 0],
}

#[repr(C)]
pub struct SystemObjectArray {
    pub obj: Il2CppObject,
    pub bounds: *const core::ffi::c_void,
    pub max_length: usize,
    pub items: [*mut UnityObject; 0],
}

#[repr(C)]
pub struct SystemString {
    pub obj: Il2CppObject,
    pub length: i32,
    pub first_char: u16,
}

#[repr(C)]
pub struct UnityObject {
    pub obj: Il2CppObject,
    pub cached_ptr: usize,
}

/// `MessageManager.<>c__DisplayClass55_0` and `56_0` both store `string assetName` at offset 0x20.
#[repr(C)]
pub struct MsgDisplayClass {
    pub obj: Il2CppObject,
    pub _pad: [u8; 0x10],
    pub asset_name: *const SystemString,
}

pub unsafe fn byte_array_slice<'a>(arr: *const SystemByteArray) -> Option<&'a [u8]> {
    if arr.is_null() {
        return None;
    }
    let len = unsafe { (*arr).max_length };
    let ptr = unsafe { (*arr).items.as_ptr() };
    Some(unsafe { core::slice::from_raw_parts(ptr, len) })
}

pub unsafe fn alloc_byte_array(
    template_klass: *mut Il2CppClass,
    data: &[u8],
) -> *mut SystemByteArray {
    let f: extern "C" fn(*mut Il2CppClass, u32) -> *mut SystemByteArray =
        unsafe { core::mem::transmute(main_base() + rva::IL2CPP_ARRAY_NEW_SPECIFIC) };
    let arr = f(template_klass, data.len() as u32);
    if !arr.is_null() && !data.is_empty() {
        unsafe {
            core::ptr::copy_nonoverlapping(data.as_ptr(), (*arr).items.as_mut_ptr(), data.len());
        }
    }
    arr
}

pub unsafe fn read_il2cpp_string(s: *const SystemString) -> Option<String> {
    if s.is_null() {
        return None;
    }
    let len = unsafe { (*s).length };
    if len <= 0 || len > 4096 {
        return None;
    }
    let utf16 = unsafe { core::slice::from_raw_parts(&(*s).first_char, len as usize) };
    Some(String::from_utf16_lossy(utf16))
}

pub unsafe fn unity_object_name(obj: *mut UnityObject) -> Option<String> {
    if obj.is_null() {
        return None;
    }
    let f: extern "C" fn(*mut UnityObject, *const core::ffi::c_void) -> *const SystemString =
        unsafe { core::mem::transmute(main_base() + rva::OBJECT_GET_NAME) };
    let s = f(obj, core::ptr::null());
    unsafe { read_il2cpp_string(s) }
}

#[repr(C)]
struct ManagedList {
    obj: Il2CppObject,
    items: *mut SystemObjectArray,
    size: i32,
    version: i32,
}

pub unsafe fn alloc_il2cpp_string(s: &str) -> *mut SystemString {
    let utf16_len = s.encode_utf16().count();
    let f: extern "C" fn(i32, *const core::ffi::c_void) -> *mut SystemString =
        unsafe { core::mem::transmute(main_base() + rva::STRING_FAST_ALLOCATE) };
    let dst = f(utf16_len as i32, core::ptr::null());
    if !dst.is_null() {
        let mut ptr = unsafe { core::ptr::addr_of_mut!((*dst).first_char) };
        for unit in s.encode_utf16() {
            unsafe {
                ptr.write(unit);
                ptr = ptr.add(1);
            }
        }
        unsafe { ptr.write(0) };
    }
    dst
}

/// Instantiate a `UnityEngine.Font` and point its native `m_Impl->m_FontData`
/// (`*(native_font + 0x38) + 0xE0`) at a leaked static TTF/OTF byte slice.
pub unsafe fn create_unity_font_from_bytes(ttf_bytes: alloc::vec::Vec<u8>) -> Option<*mut UnityObject> {
    if ttf_bytes.is_empty() {
        return None;
    }

    let base = main_base();
    let typeinfo_slot = unsafe { *((base + rva::GOT_FONT_TYPEINFO) as *const *mut *mut Il2CppClass) };
    if typeinfo_slot.is_null() {
        return None;
    }
    let init_meta: extern "C" fn(*mut *mut Il2CppClass) =
        unsafe { core::mem::transmute(base + rva::IL2CPP_INIT_RUNTIME_METADATA) };
    init_meta(typeinfo_slot);

    let font_klass = unsafe { *typeinfo_slot };
    if font_klass.is_null() {
        return None;
    }

    let obj_new: extern "C" fn(*mut Il2CppClass) -> *mut UnityObject =
        unsafe { core::mem::transmute(base + rva::IL2CPP_OBJECT_NEW) };
    let font_obj = obj_new(font_klass);
    if font_obj.is_null() {
        return None;
    }

    let font_ctor: extern "C" fn(*mut UnityObject, *const core::ffi::c_void) =
        unsafe { core::mem::transmute(base + rva::FONT_CTOR) };
    font_ctor(font_obj, core::ptr::null());

    let native_font = unsafe { (*font_obj).cached_ptr };
    if native_font == 0 {
        return None;
    }

    // Unity::Font::GetFontData() (0x12c5888): ldr x8, [x0, #0x38]; add x0, x8, #0xe0; ret
    // m_FontData is a dynamic_array<UInt8>: +0x00 data, +0x08 label, +0x10 size, +0x18 cap<<1
    const FONT_IMPL_OFF: usize = 0x38;
    const FONT_DATA_OFF: usize = 0xE0;
    let font_impl = unsafe { *((native_font + FONT_IMPL_OFF) as *const usize) };
    if font_impl == 0 {
        return None;
    }
    let leaked: &'static mut [u8] = alloc::boxed::Box::leak(ttf_bytes.into_boxed_slice());
    let arr_base = (font_impl + FONT_DATA_OFF) as *mut usize;
    unsafe {
        arr_base.add(0).write(leaked.as_ptr() as usize);
        arr_base.add(2).write(leaked.len());
        arr_base.add(3).write(leaked.len() << 1);
    }
    Some(font_obj)
}

/// Create a dynamic SDF `TMP_FontAsset` from an existing `UnityEngine.Font`.
pub unsafe fn tmp_create_font_asset_from_font(
    font_obj: *mut UnityObject,
    point_size: i32,
    padding: i32,
    atlas_size: i32,
) -> *mut UnityObject {
    if font_obj.is_null() {
        return core::ptr::null_mut();
    }
    // GlyphRenderMode.SDFAA = 4165, AtlasPopulationMode.Dynamic = 1
    type CreateFromFontFn = extern "C" fn(
        *mut UnityObject,
        i32,
        i32,
        i32,
        i32,
        i32,
        i32,
        bool,
        *const core::ffi::c_void,
    ) -> *mut UnityObject;
    let create: CreateFromFontFn =
        unsafe { core::mem::transmute(main_base() + rva::TMP_FONT_ASSET_CREATE_FROM_FONT) };
    create(
        font_obj,
        point_size,
        padding,
        4165,
        atlas_size,
        atlas_size,
        1,
        true,
        core::ptr::null(),
    )
}

#[repr(C)]
struct ManagedIntArray {
    obj: Il2CppObject,
    bounds: *const core::ffi::c_void,
    max_length: usize,
    items: [i32; 0],
}

#[repr(C)]
struct ManagedDictionary {
    obj: Il2CppObject,
    buckets: *mut ManagedIntArray,
    entries: *mut core::ffi::c_void,
    count: i32,
    free_list: i32,
    free_count: i32,
    version: i32,
}

/// Sync the original font's valid TMP shader and material properties onto the
/// dynamic font's material, then rebind the dynamic atlas texture.
pub unsafe fn tmp_sync_material(
    host_font: *mut UnityObject,
    dyn_font: *mut UnityObject,
    padding: i32,
    atlas_size: i32,
) -> (bool, bool) {
    const MATERIAL_OFF: usize = 0x88;

    let get_atlas: extern "C" fn(*mut UnityObject, *const core::ffi::c_void) -> *mut UnityObject =
        unsafe { core::mem::transmute(main_base() + rva::TMP_FONT_ASSET_GET_ATLAS_TEXTURE) };

    let host_mat = unsafe { *(host_font as *const u8).add(MATERIAL_OFF).cast::<*mut UnityObject>() };
    let dyn_mat = unsafe { *(dyn_font as *const u8).add(MATERIAL_OFF).cast::<*mut UnityObject>() };
    let dyn_atlas = get_atlas(dyn_font, core::ptr::null());

    if host_mat.is_null() || dyn_mat.is_null() || dyn_atlas.is_null() {
        return (!dyn_mat.is_null(), !dyn_atlas.is_null());
    }

    let get_shader: extern "C" fn(*mut UnityObject, *const core::ffi::c_void) -> *mut UnityObject =
        unsafe { core::mem::transmute(main_base() + rva::MATERIAL_GET_SHADER) };
    let set_shader: extern "C" fn(*mut UnityObject, *mut UnityObject, *const core::ffi::c_void) =
        unsafe { core::mem::transmute(main_base() + rva::MATERIAL_SET_SHADER) };
    let copy_props: extern "C" fn(*mut UnityObject, *mut UnityObject, *const core::ffi::c_void) =
        unsafe { core::mem::transmute(main_base() + rva::MATERIAL_COPY_PROPS) };
    let set_main_tex: extern "C" fn(*mut UnityObject, *mut UnityObject, *const core::ffi::c_void) =
        unsafe { core::mem::transmute(main_base() + rva::MATERIAL_SET_MAIN_TEXTURE) };
    let set_float: extern "C" fn(*mut UnityObject, *mut SystemString, f32, *const core::ffi::c_void) =
        unsafe { core::mem::transmute(main_base() + rva::MATERIAL_SET_FLOAT) };

    let host_shader = get_shader(host_mat, core::ptr::null());
    if !host_shader.is_null() {
        set_shader(dyn_mat, host_shader, core::ptr::null());
    }
    copy_props(dyn_mat, host_mat, core::ptr::null());
    set_main_tex(dyn_mat, dyn_atlas, core::ptr::null());

    for (prop, val) in [
        ("_TextureWidth", atlas_size as f32),
        ("_TextureHeight", atlas_size as f32),
        ("_GradientScale", (padding + 1) as f32),
    ] {
        let s = unsafe { alloc_il2cpp_string(prop) };
        if !s.is_null() {
            set_float(dyn_mat, s, val, core::ptr::null());
        }
    }
    (true, true)
}

/// Sync `FaceInfo` vertical metrics and weight/spacing style fields from `host_font`
/// onto `dyn_font`, matching `tools/build_font.py` (`use_font_metrics`, `y_offset`, `scale`).
pub unsafe fn tmp_sync_face_and_style(
    host_font: *mut UnityObject,
    dyn_font: *mut UnityObject,
    point_size: i32,
    use_font_metrics: bool,
    y_offset: f32,
    scale_mul: f32,
) {
    const FACE_PT_OFF: usize = 0x28 + 0x18; // m_FaceInfo.m_PointSize
    const FACE_SCALE_OFF: usize = 0x28 + 0x1C; // m_FaceInfo.m_Scale
    const FACE_FLOATS_OFF: usize = 0x28 + 0x24; // 15 floats: lineHeight..tabWidth
    const STYLE_OFF: usize = 0x1A0; // normalStyle..tabSize (18 bytes)

    let host_base = host_font as *const u8;
    let dyn_base = dyn_font as *mut u8;

    let orig_pt = unsafe { *host_base.add(FACE_PT_OFF).cast::<f32>() };
    let orig_scale = unsafe { *host_base.add(FACE_SCALE_OFF).cast::<f32>() };
    if orig_pt > 0.0 {
        let ratio = (point_size as f32) / orig_pt;
        let host_floats = unsafe { core::slice::from_raw_parts(host_base.add(FACE_FLOATS_OFF).cast::<f32>(), 15) };
        let dyn_floats = unsafe { core::slice::from_raw_parts_mut(dyn_base.add(FACE_FLOATS_OFF).cast::<f32>(), 15) };
        let dyn_ascent = dyn_floats[1];
        let dyn_descent = dyn_floats[5];

        for i in 0..15 {
            dyn_floats[i] = if i == 7 || i == 9 {
                host_floats[i]
            } else {
                host_floats[i] * ratio
            };
        }
        if use_font_metrics {
            dyn_floats[1] = dyn_ascent;
            dyn_floats[5] = dyn_descent;
        }
        if y_offset != 0.0 {
            dyn_floats[4] += y_offset;
        }
        unsafe {
            *dyn_base.add(FACE_PT_OFF).cast::<f32>() = point_size as f32;
            *dyn_base.add(FACE_SCALE_OFF).cast::<f32>() = orig_scale * scale_mul;
        }
    }

    unsafe {
        core::ptr::copy_nonoverlapping(host_base.add(STYLE_OFF), dyn_base.add(STYLE_OFF), 18);
    }
}

/// Read `m_FaceInfo.m_FamilyName` from a `TMP_FontAsset`.
pub unsafe fn tmp_font_family(font: *mut UnityObject) -> String {
    const FAMILY_NAME_OFF: usize = 0x30; // m_FaceInfo (0x28) + m_FamilyName (0x08)
    let fam_ptr = unsafe { *(font as *const u8).add(FAMILY_NAME_OFF).cast::<*const SystemString>() };
    unsafe { read_il2cpp_string(fam_ptr) }.unwrap_or_else(|| String::from("?"))
}

/// Clear `TMP_FontAsset.m_CharacterLookupDictionary` (offset 0x138) in-place without
/// touching the non-readable static 8192x8192 atlas texture.
pub unsafe fn tmp_clear_char_lookup(font: *mut UnityObject) {
    const CHAR_DICT_OFF: usize = 0x138;
    let dict_ptr = unsafe { *(font as *const u8).add(CHAR_DICT_OFF).cast::<*mut ManagedDictionary>() };
    if dict_ptr.is_null() {
        return;
    }
    let dict = unsafe { &mut *dict_ptr };
    if !dict.buckets.is_null() {
        let len = unsafe { (*dict.buckets).max_length };
        let ptr = unsafe { (*dict.buckets).items.as_mut_ptr() };
        for i in 0..len {
            unsafe { *ptr.add(i) = -1 };
        }
    }
    dict.count = 0;
    dict.free_list = -1;
    dict.free_count = 0;
    dict.version = dict.version.wrapping_add(1);
}

unsafe fn prepend_managed_list(list_ptr: *mut ManagedList, item: *mut UnityObject) -> bool {
    if list_ptr.is_null() {
        return false;
    }

    let list = unsafe { &mut *list_ptr };
    if list.items.is_null() {
        return false;
    }
    let old_arr = list.items;
    let old_size = list.size.max(0) as usize;
    let old_cap = unsafe { (*old_arr).max_length };

    if old_size < old_cap {
        let items = unsafe { (*old_arr).items.as_mut_ptr() };
        for i in (0..old_size).rev() {
            unsafe {
                *items.add(i + 1) = *items.add(i);
            }
        }
        unsafe { *items = item };
        list.size = (old_size + 1) as i32;
        list.version = list.version.wrapping_add(1);
        return true;
    }

    let new_cap = (old_size + 4).max(4);
    let arr_new: extern "C" fn(*mut Il2CppClass, u32) -> *mut SystemObjectArray =
        unsafe { core::mem::transmute(main_base() + rva::IL2CPP_ARRAY_NEW_SPECIFIC) };
    let new_arr = arr_new(unsafe { (*old_arr).obj.klass }, new_cap as u32);
    if new_arr.is_null() {
        return false;
    }

    let dst = unsafe { (*new_arr).items.as_mut_ptr() };
    let src = unsafe { (*old_arr).items.as_ptr() };
    unsafe {
        *dst = item;
        for i in 0..old_size {
            *dst.add(i + 1) = *src.add(i);
        }
    }
    list.items = new_arr;
    list.size = (old_size + 1) as i32;
    list.version = list.version.wrapping_add(1);
    true
}

/// Prepend `fallback_font` into `host_font.m_FallbackFontAssetTable` (offset 0x188),
/// falling back to global `TMP_Settings.fallbackFontAssets` if the per-font list is null.
pub unsafe fn tmp_prepend_fallback(
    host_font: *mut UnityObject,
    fallback_font: *mut UnityObject,
) -> bool {
    const FALLBACK_LIST_OFF: usize = 0x188;
    let list_ptr =
        unsafe { *(host_font as *const u8).add(FALLBACK_LIST_OFF).cast::<*mut ManagedList>() };
    if unsafe { prepend_managed_list(list_ptr, fallback_font) } {
        return true;
    }
    let get_global: extern "C" fn(*const core::ffi::c_void) -> *mut ManagedList =
        unsafe { core::mem::transmute(main_base() + rva::TMP_SETTINGS_GET_FALLBACK_FONTS) };
    let global_list = get_global(core::ptr::null());
    unsafe { prepend_managed_list(global_list, fallback_font) }
}
