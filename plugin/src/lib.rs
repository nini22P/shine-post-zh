#![no_std]
#![no_main]

extern crate alloc;

mod fs;
mod il2cpp;
mod json;
mod mod_font;
mod mod_index;
mod mod_metadata;
mod mod_text;
mod rtld;

use core::alloc::{GlobalAlloc, Layout};
use core::arch::asm;
use core::panic::PanicInfo;

unsafe extern "C" {
    fn aligned_alloc(align: usize, size: usize) -> *mut u8;
    fn free(ptr: *mut u8);
}

struct MainAllocator;

unsafe impl GlobalAlloc for MainAllocator {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let align = layout.align().max(16);
        let size = (layout.size().max(1) + align - 1) & !(align - 1);
        unsafe { aligned_alloc(align, size) }
    }

    unsafe fn dealloc(&self, ptr: *mut u8, _layout: Layout) {
        if !ptr.is_null() {
            unsafe { free(ptr) };
        }
    }
}

#[global_allocator]
static ALLOCATOR: MainAllocator = MainAllocator;

#[panic_handler]
fn panic(_info: &PanicInfo) -> ! {
    unsafe {
        asm!("svc #0x26", in("x0") 0u64, in("x1") 0u64, in("x2") 0u64);
    }
    loop {
        core::hint::spin_loop();
    }
}

extern "C" fn plugin_init() {
    rtld::ensure_orig_targets();
}

#[used]
#[unsafe(link_section = ".init_array")]
static INIT_ARRAY: [extern "C" fn(); 1] = [plugin_init];
