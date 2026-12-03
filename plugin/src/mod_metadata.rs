//! Runtime in-memory patching of IL2CPP `global-metadata.dat` string literals
//! using `metadata.csv` files (`offset,len_offset,length,text,translation`).

use alloc::collections::BTreeMap;
use alloc::string::String;
use alloc::vec::Vec;

use crate::fs;
use crate::il2cpp::rva;
use crate::mod_text::{CsvScanner, RawField, collect_csv_files};
use crate::rtld;

const IL2CPP_METADATA_MAGIC: u32 = 0xFAB1_1BAF;

struct MetaPatch {
    offset: usize,
    len_offset: usize,
    max_length: usize,
    original: String,
    translation: String,
}

struct MetaColumns {
    offset: usize,
    len_offset: usize,
    length: usize,
    text: usize,
    translation: usize,
}

/// Scan `dir` for metadata CSVs (header containing `offset,len_offset,length,text,translation`),
/// merge them in filename order, and patch IL2CPP's in-memory `s_GlobalMetadata` buffer.
/// Returns `(used_csv_names, applied_count)`.
pub fn apply_dir(dir: &str) -> (Vec<String>, usize) {
    let mut files: Vec<(String, String, String)> = Vec::new();
    collect_csv_files(dir, &mut files);
    files.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.2.cmp(&b.2)));

    let mut used = Vec::new();
    let mut patches: BTreeMap<usize, MetaPatch> = BTreeMap::new();

    for (_, name, full) in files {
        if let Some(bytes) = fs::read_file(&full) {
            if parse_metadata_csv(&bytes, &mut patches) {
                used.push(name);
            }
        }
    }

    if patches.is_empty() {
        return (used, 0);
    }

    let applied = unsafe { apply_patches_to_global_metadata(&patches) };
    (used, applied)
}

fn parse_metadata_csv(raw: &[u8], out: &mut BTreeMap<usize, MetaPatch>) -> bool {
    let mut cursor = CsvScanner::new(raw);
    let Some(cols) = parse_meta_header(&mut cursor) else {
        return false;
    };

    let max_col = cols
        .offset
        .max(cols.len_offset)
        .max(cols.length)
        .max(cols.text)
        .max(cols.translation);

    let mut text_buf = Vec::with_capacity(128);
    let mut tr_buf = Vec::with_capacity(128);

    while !cursor.eof() {
        let empty = RawField {
            slice: &[],
            quoted: false,
        };
        let mut f_off = empty;
        let mut f_len_off = empty;
        let mut f_len = empty;
        let mut f_text = empty;
        let mut f_tr = empty;

        for col in 0..=max_col {
            let f = cursor.next_field_raw();
            if col == cols.offset {
                f_off = f;
            } else if col == cols.len_offset {
                f_len_off = f;
            } else if col == cols.length {
                f_len = f;
            } else if col == cols.text {
                f_text = f;
            } else if col == cols.translation {
                f_tr = f;
            }
        }
        cursor.skip_rest_of_row();

        if f_off.is_empty() || f_tr.is_empty() {
            continue;
        }
        let Some(offset) = parse_hex_or_dec(f_off.slice) else {
            continue;
        };
        let Some(len_offset) = parse_hex_or_dec(f_len_off.slice) else {
            continue;
        };
        let Some(max_length) = parse_dec(f_len.slice) else {
            continue;
        };
        let Some(orig_s) = f_text.decode_into(&mut text_buf) else {
            continue;
        };
        let Some(tr_s) = f_tr.decode_into(&mut tr_buf) else {
            continue;
        };
        if tr_s.is_empty() {
            continue;
        }

        out.insert(
            offset,
            MetaPatch {
                offset,
                len_offset,
                max_length,
                original: normalize_lf(orig_s),
                translation: normalize_lf(tr_s),
            },
        );
    }

    true
}

fn parse_meta_header(cursor: &mut CsvScanner<'_>) -> Option<MetaColumns> {
    if cursor.eof() {
        return None;
    }
    let mut offset = None;
    let mut len_offset = None;
    let mut length = None;
    let mut text = None;
    let mut translation = None;
    let mut col = 0usize;

    while !cursor.row_ended && !cursor.eof() {
        let f = cursor.next_field_raw();
        if let Ok(name) = core::str::from_utf8(f.slice) {
            match name.trim() {
                "offset" => offset = Some(col),
                "len_offset" => len_offset = Some(col),
                "length" => length = Some(col),
                "text" => text = Some(col),
                "translation" => translation = Some(col),
                _ => {}
            }
        }
        col += 1;
    }
    cursor.row_ended = false;

    Some(MetaColumns {
        offset: offset?,
        len_offset: len_offset?,
        length: length?,
        text: text?,
        translation: translation?,
    })
}

fn parse_hex_or_dec(slice: &[u8]) -> Option<usize> {
    let s = core::str::from_utf8(slice).ok()?.trim();
    if let Some(hex) = s.strip_prefix("0x").or_else(|| s.strip_prefix("0X")) {
        usize::from_str_radix(hex, 16).ok()
    } else {
        usize::from_str_radix(s, 16).ok()
    }
}

fn parse_dec(slice: &[u8]) -> Option<usize> {
    core::str::from_utf8(slice).ok()?.trim().parse::<usize>().ok()
}

fn normalize_lf(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut prev_cr = false;
    for ch in s.chars() {
        if ch == '\r' {
            out.push('\n');
            prev_cr = true;
        } else if ch == '\n' && prev_cr {
            prev_cr = false;
        } else {
            out.push(ch);
            prev_cr = false;
        }
    }
    out
}

unsafe fn apply_patches_to_global_metadata(patches: &BTreeMap<usize, MetaPatch>) -> usize {
    let slot = (rtld::main_base() + rva::GLOBAL_METADATA_PTR) as *const *mut u8;
    let meta_ptr = unsafe { *slot };
    if meta_ptr.is_null() {
        return 0;
    }
    let magic = unsafe { *(meta_ptr as *const u32) };
    if magic != IL2CPP_METADATA_MAGIC {
        return 0;
    }

    let mut applied = 0usize;
    for patch in patches.values() {
        let tr_bytes = patch.translation.as_bytes();
        if tr_bytes.len() > patch.max_length || patch.max_length == 0 {
            continue;
        }
        let dst = unsafe { meta_ptr.add(patch.offset) };
        let orig_slice = unsafe { core::slice::from_raw_parts(dst, patch.max_length) };
        let Ok(orig_str) = core::str::from_utf8(orig_slice) else {
            continue;
        };
        if normalize_lf(orig_str) != patch.original {
            continue;
        }

        unsafe {
            core::ptr::copy_nonoverlapping(tr_bytes.as_ptr(), dst, tr_bytes.len());
            if tr_bytes.len() < patch.max_length {
                core::ptr::write_bytes(dst.add(tr_bytes.len()), 0, patch.max_length - tr_bytes.len());
            }
            let len_dst = meta_ptr.add(patch.len_offset) as *mut u32;
            len_dst.write_unaligned(tr_bytes.len() as u32);
        }
        applied += 1;
    }
    applied
}
