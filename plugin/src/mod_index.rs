use alloc::boxed::Box;
use alloc::collections::BTreeMap;
use alloc::format;
use alloc::string::String;
use core::sync::atomic::{AtomicBool, AtomicPtr, Ordering};

use crate::mod_font::{self, FontConfig};
use crate::mod_metadata;
use crate::mod_text::TextOverrides;
use crate::rtld::{self, SpinLock, debug_log};

pub const PLUGIN_ROOT: &str = "rom:/Plugin";

static MOD_DATA_PTR: AtomicPtr<ModData> = AtomicPtr::new(core::ptr::null_mut());
static INIT_LOCK: SpinLock = SpinLock::new();
static HAS_MESG: AtomicBool = AtomicBool::new(false);
static HAS_QTABLE: AtomicBool = AtomicBool::new(false);
static HAS_FONTS: AtomicBool = AtomicBool::new(false);

/// Immutable mod index loaded once from `rom:/Plugin/{text,fonts}`.
/// Accessed lock-free after initialization.
pub struct ModData {
    pub text: TextOverrides,
    pub fonts: BTreeMap<String, FontConfig>,
}

impl ModData {
    fn load_from_romfs() -> Self {
        let t0 = rtld::now_ticks();
        let mut data = Self {
            text: TextOverrides::new(),
            fonts: BTreeMap::new(),
        };

        let text_dir = format!("{PLUGIN_ROOT}/text");
        let used_csvs = data.text.scan_dir(&text_dir);
        let (meta_csvs, meta_applied) = mod_metadata::apply_dir(&text_dir);
        mod_font::scan_dir(&format!("{PLUGIN_ROOT}/fonts"), &mut data.fonts);

        HAS_MESG.store(!data.text.mesg.is_empty(), Ordering::Release);
        HAS_QTABLE.store(!data.text.qtable.is_empty(), Ordering::Release);
        HAS_FONTS.store(!data.fonts.is_empty(), Ordering::Release);

        let elapsed_ms = rtld::ticks_to_ms(rtld::now_ticks().wrapping_sub(t0));
        let csv_list = used_csvs.join(", ");
        let meta_list = meta_csvs.join(", ");
        let summary = format!(
            "[Shine Post Plugin] loaded {PLUGIN_ROOT} in {} ms: csv={} [{}], meta={} [{}] ({}), mesg={}, qtable={}, fonts={}\n",
            elapsed_ms,
            used_csvs.len(),
            csv_list,
            meta_csvs.len(),
            meta_list,
            meta_applied,
            data.text.mesg.len(),
            data.text.qtable.len(),
            data.fonts.len()
        );
        debug_log(&summary);
        data
    }
}

#[inline]
pub fn is_loaded() -> bool {
    !MOD_DATA_PTR.load(Ordering::Acquire).is_null()
}

#[inline]
pub fn has_mesg() -> bool {
    !is_loaded() || HAS_MESG.load(Ordering::Acquire)
}

#[inline]
pub fn has_qtable() -> bool {
    !is_loaded() || HAS_QTABLE.load(Ordering::Acquire)
}

#[inline]
pub fn has_fonts() -> bool {
    !is_loaded() || HAS_FONTS.load(Ordering::Acquire)
}

#[inline]
pub fn get() -> &'static ModData {
    let ptr = MOD_DATA_PTR.load(Ordering::Acquire);
    if !ptr.is_null() {
        return unsafe { &*ptr };
    }
    INIT_LOCK.with(|| {
        let ptr = MOD_DATA_PTR.load(Ordering::Acquire);
        if !ptr.is_null() {
            return unsafe { &*ptr };
        }
        let boxed = Box::into_raw(Box::new(ModData::load_from_romfs()));
        MOD_DATA_PTR.store(boxed, Ordering::Release);
        unsafe { &*boxed }
    })
}
