//! Dynamic TTF/OTF font replacement via `TMPro.TMP_FontAsset.ReadFontAssetDefinition`.
//!
//! Example `rom:/Plugin/fonts/config.json`:
//! ```json
//! {
//!   "M_Common_SDF": {
//!     "font": "WenYuanRoundedSC-SemiBold.ttf",
//!     "point_size": 58,
//!     "padding": 8,
//!     "atlas_size": 1024,
//!     "use_font_metrics": false,
//!     "y_offset": 0.0
//!   },
//!   "M_Title00_SDF": {
//!     "font": "FZVDLLogoHJW-B.TTF",
//!     "point_size": 85,
//!     "padding": 16,
//!     "atlas_size": 2048,
//!     "use_font_metrics": true,
//!     "y_offset": -2.0
//!   },
//!   "M_Title01_SDF": {
//!     "font": "SarasaUiSC-SemiBold.ttf",
//!     "point_size": 58,
//!     "padding": 8,
//!     "atlas_size": 1024,
//!     "use_font_metrics": false,
//!     "y_offset": 0.0
//!   }
//! }
//! ```

use alloc::collections::{BTreeMap, BTreeSet};
use alloc::format;
use alloc::string::String;
use alloc::vec::Vec;
use core::ffi::c_void;
use core::sync::atomic::{AtomicBool, Ordering};

use crate::fs;
use crate::il2cpp::{self, UnityObject};
use crate::json::JsonCursor;
use crate::mod_index;
use crate::rtld::{SpinLock, debug_log, ensure_orig_targets};

unsafe extern "C" {
    fn orig_tramp_4(this: *mut UnityObject, method: *const c_void);
}

#[derive(Clone)]
pub struct FontConfig {
    pub path: String,
    pub point_size: i32,
    pub padding: i32,
    pub atlas_size: i32,
    pub use_font_metrics: bool,
    pub y_offset: f32,
    pub scale: f32,
}

impl FontConfig {
    pub fn default_for_path(path: String) -> Self {
        Self {
            path,
            point_size: 58,
            padding: 8,
            atlas_size: 1024,
            use_font_metrics: false,
            y_offset: 0.0,
            scale: 1.0,
        }
    }
}

struct FontRuntime {
    patched_fonts: BTreeSet<usize>,
    unity_fonts: BTreeMap<String, usize>,
}

impl FontRuntime {
    const fn new() -> Self {
        Self {
            patched_fonts: BTreeSet::new(),
            unity_fonts: BTreeMap::new(),
        }
    }
}

static IN_FONT_HOOK: AtomicBool = AtomicBool::new(false);
static FONT_LOCK: SpinLock = SpinLock::new();
static mut FONT_RUNTIME: FontRuntime = FontRuntime::new();

#[inline]
fn with_font_runtime<R>(f: impl FnOnce(&mut FontRuntime) -> R) -> R {
    FONT_LOCK.with(|| unsafe { f(&mut *core::ptr::addr_of_mut!(FONT_RUNTIME)) })
}

pub fn scan_dir(dir: &str, out: &mut BTreeMap<String, FontConfig>) {
    let mut entries = fs::list_dir(dir);
    entries.sort_by(|a, b| a.0.cmp(&b.0));
    let mut json_files = Vec::new();
    for (name, is_dir) in entries {
        let full = format!("{dir}/{name}");
        if is_dir {
            scan_dir(&full, out);
            continue;
        }
        if name.ends_with(".json") || name.ends_with(".JSON") {
            json_files.push(full);
            continue;
        }
        let lower_ok = name.ends_with(".ttf")
            || name.ends_with(".TTF")
            || name.ends_with(".otf")
            || name.ends_with(".OTF");
        if lower_ok && name.len() > 4 {
            let stem = &name[..name.len() - 4];
            out.entry(String::from(stem))
                .and_modify(|existing| existing.path = full.clone())
                .or_insert_with(|| FontConfig::default_for_path(full));
        }
    }
    for jpath in json_files {
        if let Some(bytes) = fs::read_file(&jpath) {
            parse_config_json(&bytes, dir, out);
        }
    }
}

/// Parse `fonts/config.json` with partial-field merge: higher-priority mods may override
/// only a subset of fields (e.g. `y_offset` or `font`) while inheriting the rest.
fn parse_config_json(bytes: &[u8], dir: &str, out: &mut BTreeMap<String, FontConfig>) {
    let Some(mut p) = JsonCursor::from_bytes(bytes) else {
        return;
    };
    if !p.consume_char('{') {
        return;
    }
    loop {
        p.skip_ws();
        if p.consume_char('}') || p.is_eof() {
            break;
        }
        let Some(target_name) = p.parse_string() else {
            break;
        };
        if !p.consume_char(':') || !p.consume_char('{') {
            break;
        }
        let mut cfg = out
            .get(&target_name)
            .cloned()
            .unwrap_or_else(|| FontConfig::default_for_path(String::new()));
        loop {
            p.skip_ws();
            if p.consume_char('}') || p.is_eof() {
                break;
            }
            let Some(key) = p.parse_string() else {
                break;
            };
            if !p.consume_char(':') {
                break;
            }
            match key.as_str() {
                "font" => {
                    if let Some(f) = p.parse_string() {
                        cfg.path = if f.contains(':') { f } else { format!("{dir}/{f}") };
                    }
                }
                "point_size" => {
                    if let Some(v) = p.parse_f64() {
                        cfg.point_size = (v as i32).clamp(12, 256);
                    }
                }
                "padding" => {
                    if let Some(v) = p.parse_f64() {
                        cfg.padding = (v as i32).clamp(1, 64);
                    }
                }
                "atlas_size" => {
                    if let Some(v) = p.parse_f64() {
                        cfg.atlas_size = (v as i32).clamp(256, 4096);
                    }
                }
                "use_font_metrics" => {
                    if let Some(b) = p.parse_bool() {
                        cfg.use_font_metrics = b;
                    }
                }
                "y_offset" => {
                    if let Some(v) = p.parse_f64() {
                        cfg.y_offset = v as f32;
                    }
                }
                "scale" => {
                    if let Some(v) = p.parse_f64() {
                        if v > 0.1 && v < 10.0 {
                            cfg.scale = v as f32;
                        }
                    }
                }
                _ => p.skip_value(),
            }
            p.consume_char(',');
        }
        if !cfg.path.is_empty() {
            out.insert(target_name, cfg);
        }
        p.consume_char(',');
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn hook_tmp_read_font_def(this: *mut UnityObject, method: *const c_void) {
    ensure_orig_targets();
    unsafe { orig_tramp_4(this, method) };

    if this.is_null() || !mod_index::has_fonts() {
        return;
    }
    if IN_FONT_HOOK
        .compare_exchange(false, true, Ordering::Acquire, Ordering::Relaxed)
        .is_err()
    {
        return;
    }

    let native_ptr = unsafe { (*this).cached_ptr };
    if native_ptr != 0 {
        let already = with_font_runtime(|rt| !rt.patched_fonts.insert(native_ptr));
        if !already {
            if let Some(font_name) = unsafe { il2cpp::unity_object_name(this) } {
                let data = mod_index::get();
                let font_cfg = data
                    .fonts
                    .get(&font_name)
                    .or_else(|| data.fonts.get("default"));
                if let Some(cfg) = font_cfg {
                    let cached_font =
                        with_font_runtime(|rt| rt.unity_fonts.get(&cfg.path).copied());
                    let unity_font = if let Some(ptr) = cached_font {
                        Some(ptr as *mut UnityObject)
                    } else if let Some(ttf_bytes) = fs::read_file(&cfg.path) {
                        let created = unsafe { il2cpp::create_unity_font_from_bytes(ttf_bytes) };
                        if let Some(ptr) = created {
                            with_font_runtime(|rt| {
                                rt.unity_fonts.insert(cfg.path.clone(), ptr as usize);
                            });
                        }
                        created
                    } else {
                        None
                    };

                    if let Some(ufont) = unity_font {
                        let dyn_font = unsafe {
                            il2cpp::tmp_create_font_asset_from_font(
                                ufont,
                                cfg.point_size,
                                cfg.padding,
                                cfg.atlas_size,
                            )
                        };
                        if !dyn_font.is_null() {
                            let fam = unsafe { il2cpp::tmp_font_family(dyn_font) };
                            unsafe {
                                il2cpp::tmp_sync_face_and_style(
                                    this,
                                    dyn_font,
                                    cfg.point_size,
                                    cfg.use_font_metrics,
                                    cfg.y_offset,
                                    cfg.scale,
                                );
                            }
                            let (has_mat, has_atlas) = unsafe {
                                il2cpp::tmp_sync_material(
                                    this,
                                    dyn_font,
                                    cfg.padding,
                                    cfg.atlas_size,
                                )
                            };
                            let ok = unsafe { il2cpp::tmp_prepend_fallback(this, dyn_font) };
                            if ok && has_mat && has_atlas {
                                unsafe { il2cpp::tmp_clear_char_lookup(this) };
                            }
                            let msg = format!(
                                "[Shine Post Plugin] font {font_name} -> {fam} (pt={}, pad={}, atlas={})\n",
                                cfg.point_size, cfg.padding, cfg.atlas_size
                            );
                            debug_log(&msg);
                        } else {
                            let msg = format!("[Shine Post Plugin] font {font_name}: create failed\n");
                            debug_log(&msg);
                        }
                    }
                }
            }
        }
    }

    IN_FONT_HOOK.store(false, Ordering::Release);
}
