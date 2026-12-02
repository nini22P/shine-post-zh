//! Pure-Rust linker wrapper for Cargo: invokes `rust-lld`, then packs the
//! resulting aarch64 PIC ELF into `dist/exefs/subsdk1` (NSO0) and `dist/exefs/<build_id>.ips`.

use std::env;
use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, exit};

include!("hooks_table.rs");

const PT_LOAD: u32 = 1;
const PF_X: u32 = 1;
const PF_W: u32 = 2;

fn main() {
    let args: Vec<OsString> = env::args_os().skip(1).collect();
    let lld = find_rust_lld();

    let status = Command::new(&lld)
        .args(&args)
        .status()
        .unwrap_or_else(|e| fail(&format!("failed to run {}: {e}", lld.display())));
    if !status.success() {
        exit(status.code().unwrap_or(1));
    }

    let Some(elf_path) = extract_output_elf(&args) else {
        return;
    };
    if !elf_path.is_file() {
        return;
    }

    let plugin_dir = env::current_exe()
        .ok()
        .and_then(|p| p.parent()?.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| env::current_dir().unwrap());
    let dist_exefs = plugin_dir.join("dist").join("exefs");
    fs::create_dir_all(&dist_exefs).unwrap_or_else(|e| fail(&format!("mkdir dist failed: {e}")));

    let elf_bytes = fs::read(&elf_path).unwrap_or_else(|e| fail(&format!("read ELF failed: {e}")));
    let nso = build_nso0(&elf_bytes);
    fs::write(dist_exefs.join("subsdk1"), &nso)
        .unwrap_or_else(|e| fail(&format!("write subsdk1 failed: {e}")));

    let ips = build_ips32();
    fs::write(dist_exefs.join(format!("{MAIN_BUILD_ID}.ips")), &ips)
        .unwrap_or_else(|e| fail(&format!("write IPS32 failed: {e}")));
}

fn fail(msg: &str) -> ! {
    eprintln!("nso-linker: {msg}");
    exit(1);
}

fn find_rust_lld() -> PathBuf {
    let out = Command::new("rustc")
        .args(["--print", "sysroot"])
        .output()
        .unwrap_or_else(|e| fail(&format!("failed to run rustc --print sysroot: {e}")));
    let sysroot = PathBuf::from(String::from_utf8_lossy(&out.stdout).trim());
    let rustlib = sysroot.join("lib").join("rustlib");
    let exe_name = if cfg!(windows) {
        "rust-lld.exe"
    } else {
        "rust-lld"
    };
    if let Ok(entries) = fs::read_dir(&rustlib) {
        for entry in entries.flatten() {
            let candidate = entry.path().join("bin").join(exe_name);
            if candidate.is_file() {
                return candidate;
            }
        }
    }
    fail("could not locate rust-lld in rustc sysroot")
}

fn extract_output_elf(args: &[OsString]) -> Option<PathBuf> {
    let mut tokens: Vec<String> = Vec::new();
    for arg in args {
        let s = arg.to_string_lossy();
        if let Some(rsp_path) = s.strip_prefix('@') {
            if let Ok(text) = fs::read_to_string(rsp_path) {
                tokens.extend(split_response_tokens(&text));
                continue;
            }
        }
        tokens.push(s.into_owned());
    }
    for i in 0..tokens.len() {
        if tokens[i] == "-o" && i + 1 < tokens.len() {
            return Some(PathBuf::from(&tokens[i + 1]));
        }
        if let Some(rest) = tokens[i].strip_prefix("-o") {
            if !rest.is_empty() {
                return Some(PathBuf::from(rest));
            }
        }
    }
    None
}

fn split_response_tokens(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut in_quote = false;
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if in_quote {
            if c == '"' {
                in_quote = false;
            } else if c == '\\' && chars.peek() == Some(&'"') {
                cur.push(chars.next().unwrap());
            } else {
                cur.push(c);
            }
        } else if c == '"' {
            in_quote = true;
        } else if c.is_whitespace() {
            if !cur.is_empty() {
                out.push(std::mem::take(&mut cur));
            }
        } else {
            cur.push(c);
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

fn read_u16(b: &[u8], o: usize) -> u16 {
    u16::from_le_bytes([b[o], b[o + 1]])
}
fn read_u32(b: &[u8], o: usize) -> u32 {
    u32::from_le_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]])
}
fn read_u64(b: &[u8], o: usize) -> u64 {
    u64::from_le_bytes([
        b[o], b[o + 1], b[o + 2], b[o + 3], b[o + 4], b[o + 5], b[o + 6], b[o + 7],
    ])
}
fn write_u32(dst: &mut [u8], o: usize, v: u32) {
    dst[o..o + 4].copy_from_slice(&v.to_le_bytes());
}

struct Segment<'a> {
    vaddr: u32,
    bytes: &'a [u8],
    memsz: u32,
}

fn build_nso0(elf: &[u8]) -> Vec<u8> {
    if elf.len() < 64 || &elf[0..4] != b"\x7fELF" || elf[4] != 2 {
        fail("input is not ELF64");
    }

    let e_phoff = read_u64(elf, 0x20) as usize;
    let e_shoff = read_u64(elf, 0x28) as usize;
    let e_phentsize = read_u16(elf, 0x36) as usize;
    let e_phnum = read_u16(elf, 0x38) as usize;
    let e_shentsize = read_u16(elf, 0x3A) as usize;
    let e_shnum = read_u16(elf, 0x3C) as usize;
    let e_shstrndx = read_u16(elf, 0x3E) as usize;

    let mut text: Option<Segment> = None;
    let mut ro: Option<Segment> = None;
    let mut data: Option<Segment> = None;

    for i in 0..e_phnum {
        let o = e_phoff + i * e_phentsize;
        let p_type = read_u32(elf, o);
        if p_type != PT_LOAD {
            continue;
        }
        let p_flags = read_u32(elf, o + 4);
        let p_offset = read_u64(elf, o + 8) as usize;
        let p_vaddr = read_u64(elf, o + 16) as u32;
        let p_filesz = read_u64(elf, o + 32) as usize;
        let p_memsz = read_u64(elf, o + 40) as u32;
        let seg = Segment {
            vaddr: p_vaddr,
            bytes: &elf[p_offset..p_offset + p_filesz],
            memsz: p_memsz,
        };
        if (p_flags & PF_X) != 0 {
            text = Some(seg);
        } else if (p_flags & PF_W) != 0 {
            data = Some(seg);
        } else {
            ro = Some(seg);
        }
    }

    let text = text.unwrap_or_else(|| fail("missing .text PT_LOAD"));
    let ro = ro.unwrap_or_else(|| fail("missing .rodata PT_LOAD"));
    let data = data.unwrap_or_else(|| fail("missing .data PT_LOAD"));
    let bss_sz = data.memsz.saturating_sub(data.bytes.len() as u32);

    // Locate .dynstr and .dynsym offsets relative to .rodata
    let shstr_hdr = e_shoff + e_shstrndx * e_shentsize;
    let shstr_off = read_u64(elf, shstr_hdr + 0x18) as usize;
    let shstr_sz = read_u64(elf, shstr_hdr + 0x20) as usize;
    let shstr = &elf[shstr_off..shstr_off + shstr_sz];

    let mut dynstr = (0u32, 0u32);
    let mut dynsym = (0u32, 0u32);
    for i in 0..e_shnum {
        let o = e_shoff + i * e_shentsize;
        let sh_name = read_u32(elf, o) as usize;
        let sh_addr = read_u64(elf, o + 0x10) as u32;
        let sh_size = read_u64(elf, o + 0x20) as u32;
        let end = shstr[sh_name..].iter().position(|&b| b == 0).unwrap_or(0);
        match &shstr[sh_name..sh_name + end] {
            b".dynstr" => dynstr = (sh_addr.saturating_sub(ro.vaddr), sh_size),
            b".dynsym" => dynsym = (sh_addr.saturating_sub(ro.vaddr), sh_size),
            _ => {}
        }
    }

    let text_off = 0x100u32;
    let ro_off = text_off + text.bytes.len() as u32;
    let data_off = ro_off + ro.bytes.len() as u32;

    let mut build_id_src = Vec::with_capacity(text.bytes.len() + ro.bytes.len() + data.bytes.len());
    build_id_src.extend_from_slice(text.bytes);
    build_id_src.extend_from_slice(ro.bytes);
    build_id_src.extend_from_slice(data.bytes);

    let mut hdr = [0u8; 0x100];
    hdr[0..4].copy_from_slice(b"NSO0");
    // flags = 0x38: uncompressed + SHA256 hash check for all 3 segments
    write_u32(&mut hdr, 0x0C, 0x38);
    write_u32(&mut hdr, 0x10, text_off);
    write_u32(&mut hdr, 0x14, text.vaddr);
    write_u32(&mut hdr, 0x18, text.bytes.len() as u32);
    write_u32(&mut hdr, 0x20, ro_off);
    write_u32(&mut hdr, 0x24, ro.vaddr);
    write_u32(&mut hdr, 0x28, ro.bytes.len() as u32);
    write_u32(&mut hdr, 0x30, data_off);
    write_u32(&mut hdr, 0x34, data.vaddr);
    write_u32(&mut hdr, 0x38, data.bytes.len() as u32);
    write_u32(&mut hdr, 0x3C, bss_sz);
    hdr[0x40..0x60].copy_from_slice(&sha256(&build_id_src));
    write_u32(&mut hdr, 0x60, text.bytes.len() as u32);
    write_u32(&mut hdr, 0x64, ro.bytes.len() as u32);
    write_u32(&mut hdr, 0x68, data.bytes.len() as u32);
    write_u32(&mut hdr, 0x90, dynstr.0);
    write_u32(&mut hdr, 0x94, dynstr.1);
    write_u32(&mut hdr, 0x98, dynsym.0);
    write_u32(&mut hdr, 0x9C, dynsym.1);
    hdr[0xA0..0xC0].copy_from_slice(&sha256(text.bytes));
    hdr[0xC0..0xE0].copy_from_slice(&sha256(ro.bytes));
    hdr[0xE0..0x100].copy_from_slice(&sha256(data.bytes));

    let mut out = Vec::with_capacity(0x100 + build_id_src.len());
    out.extend_from_slice(&hdr);
    out.extend_from_slice(text.bytes);
    out.extend_from_slice(ro.bytes);
    out.extend_from_slice(data.bytes);
    out
}

fn build_ips32() -> Vec<u8> {
    let mut buf = Vec::with_capacity(5 + HOOKS.len() * 10 + 4);
    buf.extend_from_slice(b"IPS32");
    for (i, spec) in HOOKS.iter().enumerate() {
        let rva = spec.rva;
        let dst_rel = SUBSDK1_FROM_MAIN + HOOK_ENTRY_BASE + (i as i64) * 4;
        let delta = dst_rel - (rva as i64);
        if !(-0x0800_0000..0x0800_0000).contains(&delta) || (delta & 3) != 0 {
            fail(&format!("branch out of range for RVA 0x{rva:X}"));
        }
        let insn = 0x1400_0000u32 | (((delta >> 2) as u32) & 0x03FF_FFFF);
        buf.extend_from_slice(&(rva + 0x100).to_be_bytes());
        buf.extend_from_slice(&4u16.to_be_bytes());
        buf.extend_from_slice(&insn.to_le_bytes());
    }
    buf.extend_from_slice(b"EEOF");
    buf
}

fn sha256(data: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];

    let bit_len = (data.len() as u64) * 8;
    let mut msg = Vec::with_capacity((data.len() + 9 + 63) & !63);
    msg.extend_from_slice(data);
    msg.push(0x80);
    while (msg.len() % 64) != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);

            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }

    let mut digest = [0u8; 32];
    for (i, word) in h.iter().enumerate() {
        digest[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    digest
}
