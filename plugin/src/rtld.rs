use core::arch::asm;
use core::sync::atomic::{AtomicBool, Ordering};

include!("../hooks_table.rs");
include!(concat!(env!("OUT_DIR"), "/hooks_gen.rs"));

unsafe extern "C" {
    fn nnMain();
}

static ORIG_READY: AtomicBool = AtomicBool::new(false);

#[inline]
pub fn main_base() -> usize {
    (nnMain as *const () as usize) - NN_MAIN_RVA
}

/// Lazily initializes `ORIG_TARGETS` on first hook entry (Switch `rtld` does not run `.init_array`).
#[inline]
pub fn ensure_orig_targets() {
    if ORIG_READY.load(Ordering::Acquire) {
        return;
    }
    init_orig_targets(main_base());
    ORIG_READY.store(true, Ordering::Release);
    debug_log("[Shine Post Plugin] initialized\n");
}

/// Emit a message to the emulator / Horizon debug log (`svcOutputDebugString`, SVC 0x27).
pub fn debug_log(msg: &str) {
    unsafe {
        asm!(
            "svc #0x27",
            in("x0") msg.as_ptr() as u64,
            in("x1") msg.len() as u64,
            lateout("x2") _, lateout("x3") _, lateout("x4") _,
            lateout("x5") _, lateout("x6") _, lateout("x7") _,
        );
    }
}

/// Unique identifier for the current OS thread (TLS pointer).
#[inline]
pub fn current_thread_id() -> usize {
    let tid: usize;
    unsafe {
        asm!("mrs {0}, tpidrro_el0", out(reg) tid, options(nomem, nostack, preserves_flags));
    }
    tid
}

/// Read monotonic hardware counter ticks.
#[inline]
pub fn now_ticks() -> u64 {
    let cnt: u64;
    unsafe {
        asm!("mrs {0}, cntpct_el0", out(reg) cnt, options(nomem, nostack, preserves_flags));
    }
    cnt
}

#[inline]
pub fn ticks_to_ms(delta_ticks: u64) -> u64 {
    let freq: u64;
    unsafe {
        asm!("mrs {0}, cntfrq_el0", out(reg) freq, options(nomem, nostack, preserves_flags));
    }
    if freq == 0 {
        0
    } else {
        delta_ticks.saturating_mul(1000) / freq
    }
}

pub struct SpinLock {
    locked: AtomicBool,
}

impl SpinLock {
    pub const fn new() -> Self {
        Self {
            locked: AtomicBool::new(false),
        }
    }

    pub fn with<R>(&self, f: impl FnOnce() -> R) -> R {
        while self
            .locked
            .compare_exchange_weak(false, true, Ordering::Acquire, Ordering::Relaxed)
            .is_err()
        {
            core::hint::spin_loop();
        }
        let r = f();
        self.locked.store(false, Ordering::Release);
        r
    }
}
