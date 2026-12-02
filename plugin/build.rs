use std::env;
use std::fmt::Write as _;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

include!("hooks_table.rs");

fn main() {
    println!("cargo:rerun-if-changed=hooks_table.rs");
    println!("cargo:rerun-if-changed=nso_packer.rs");
    println!("cargo:rerun-if-changed=linker.ld");

    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let out_dir = PathBuf::from(env::var("OUT_DIR").unwrap());
    generate_hooks_asm(&out_dir);

    let target_dir = manifest_dir.join("target");
    fs::create_dir_all(&target_dir).expect("failed to create target dir");

    let exe_name = if cfg!(windows) {
        "nso-linker.exe"
    } else {
        "nso-linker"
    };
    let out_bin = target_dir.join(exe_name);
    let src = manifest_dir.join("nso_packer.rs");

    let rustc = env::var("RUSTC").unwrap_or_else(|_| "rustc".to_string());
    let status = Command::new(rustc)
        .arg("-O")
        .arg(&src)
        .arg("-o")
        .arg(&out_bin)
        .status()
        .expect("failed to invoke rustc for nso_packer.rs");

    if !status.success() {
        panic!("failed to compile nso_packer.rs");
    }
}

fn generate_hooks_asm(out_dir: &PathBuf) {
    let n = HOOKS.len();
    let mut asm = String::new();
    asm.push_str(
        r#"    .section .text.mod0_header, "ax", %progbits
    .global _start_mod0
    _start_mod0:
        nop
        .word __mod0_start - _start_mod0
        nop
        nop

    // Fixed entry table at subsdk1 + 0x10 (4 bytes each):
"#,
    );
    for (i, spec) in HOOKS.iter().enumerate() {
        let _ = writeln!(asm, "    .global hook_entry_{i}");
        let _ = writeln!(asm, "    hook_entry_{i}: b {}", spec.handler);
    }
    asm.push_str(
        r#"
    // Original-function trampolines: replay the replaced `paciasp` instruction
    // without touching x0..x7, sp, or lr (x30), then branch to `main_base + rva + 4`.
    .macro DEFINE_ORIG_TRAMP idx
    .global orig_tramp_\idx
    orig_tramp_\idx:
        .word 0xD503237F
        adrp x16, ORIG_TARGETS
        add  x16, x16, :lo12:ORIG_TARGETS
        ldr  x16, [x16, #(\idx * 8)]
        br   x16
    .endm
"#,
    );
    for i in 0..n {
        let _ = writeln!(asm, "    DEFINE_ORIG_TRAMP {i}");
    }
    asm.push_str(
        r#"
    .section .rodata.mod0, "a", %progbits
    .balign 4
    .global __mod0_start
    __mod0_start:
        .ascii "MOD0"
        .word __dynamic_start - __mod0_start
        .word __bss_start - __mod0_start
        .word __bss_end - __mod0_start
        .word __eh_frame_hdr_start - __mod0_start
        .word __eh_frame_hdr_end - __mod0_start
        .word __rtld_module_object - __mod0_start
"#,
    );

    let mut rs = String::new();
    let _ = writeln!(rs, "#[unsafe(no_mangle)]");
    let _ = writeln!(rs, "pub static mut ORIG_TARGETS: [usize; {n}] = [0; {n}];");
    let _ = writeln!(rs, "core::arch::global_asm!(r#\"\n{asm}\"#);");
    let _ = writeln!(rs, "pub fn init_orig_targets(base: usize) {{");
    let _ = writeln!(rs, "    unsafe {{");
    let _ = writeln!(rs, "        let targets = core::ptr::addr_of_mut!(ORIG_TARGETS);");
    for (i, spec) in HOOKS.iter().enumerate() {
        let _ = writeln!(rs, "        (*targets)[{i}] = base + {:#010X} + 4;", spec.rva);
    }
    let _ = writeln!(rs, "    }}");
    let _ = writeln!(rs, "}}");

    fs::write(out_dir.join("hooks_gen.rs"), rs).expect("failed to write hooks_gen.rs");
}
