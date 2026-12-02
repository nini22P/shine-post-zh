use alloc::boxed::Box;
use alloc::collections::BTreeMap;
use alloc::format;
use alloc::string::String;
use core::sync::atomic::{AtomicBool, AtomicPtr, Ordering};

use crate::fs;
use crate::mod_font::{self, FontConfig};
use crate::mod_text::TextOverrides;
use crate::rtld::{self, SpinLock, debug_log};

pub const MODS_ROOT: &str = "rom:/Data/StreamingAssets/Mods";

static MOD_DATA_PTR: AtomicPtr<ModData> = AtomicPtr::new(core::ptr::null_mut());
static INIT_LOCK: SpinLock = SpinLock::new();
static HAS_MESG: AtomicBool = AtomicBool::new(false);
static HAS_QTABLE: AtomicBool = AtomicBool::new(false);
static HAS_FONTS: AtomicBool = AtomicBool::new(false);

/// Immutable mod index loaded once in alphabetical order across `Mods/*`.
/// Higher-sorted folders override lower-sorted folders; accessed lock-free after init.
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

        let mut mod_dirs = fs::list_dir(MODS_ROOT);
        mod_dirs.sort_by(|a, b| a.0.cmp(&b.0));

        for (mod_name, is_dir) in mod_dirs {
            if !is_dir {
                continue;
            }
            let mod_path = format!("{MODS_ROOT}/{mod_name}");
            data.text.scan_dir(&format!("{mod_path}/text"));
            mod_font::scan_dir(&format!("{mod_path}/fonts"), &mut data.fonts);
        }

        HAS_MESG.store(!data.text.mesg.is_empty(), Ordering::Release);
        HAS_QTABLE.store(!data.text.qtable.is_empty(), Ordering::Release);
        HAS_FONTS.store(!data.fonts.is_empty(), Ordering::Release);

        let elapsed_ms = rtld::ticks_to_ms(rtld::now_ticks().wrapping_sub(t0));
        let summary = format!(
            "[Shine Post Plugin] loaded romfs mods in {} ms: mesg={}, qtable={}, fonts={}\n",
            elapsed_ms,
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
