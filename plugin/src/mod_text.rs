use alloc::collections::BTreeMap;
use alloc::format;
use alloc::string::String;
use alloc::vec::Vec;
use core::ffi::c_void;

use crate::fs;
use crate::il2cpp::{self, MsgDisplayClass, SystemByteArray};
use crate::mod_index;
use crate::rtld::{self, SpinLock, ensure_orig_targets};

const MESG_HEADER_LEN: usize = 0x28;

unsafe extern "C" {
    fn orig_tramp_0(this: *mut c_void, method: *const c_void) -> *mut SystemByteArray;
    fn orig_tramp_1(this: *mut MsgDisplayClass, res: *mut c_void, method: *const c_void);
    fn orig_tramp_2(this: *mut MsgDisplayClass, res: *mut c_void, method: *const c_void);
    fn orig_tramp_3(this: *mut c_void, readdata: *mut SystemByteArray, method: *const c_void);
}

static MSG_TID_LOCK: SpinLock = SpinLock::new();
static mut ACTIVE_MESG_BY_TID: BTreeMap<usize, String> = BTreeMap::new();

#[inline]
fn with_active_mesg<R>(f: impl FnOnce(&mut BTreeMap<usize, String>) -> R) -> R {
    MSG_TID_LOCK.with(|| unsafe { f(&mut *core::ptr::addr_of_mut!(ACTIVE_MESG_BY_TID)) })
}

pub struct TextOverrides {
    /// `asset_name -> (entry_id -> translation)`
    pub mesg: BTreeMap<String, BTreeMap<u32, String>>,
    /// `table_name -> ((row, col_off) -> translation)`
    pub qtable: BTreeMap<String, BTreeMap<(u32, u32), String>>,
}

impl TextOverrides {
    pub fn new() -> Self {
        Self {
            mesg: BTreeMap::new(),
            qtable: BTreeMap::new(),
        }
    }

    /// Scan `dir` recursively, filter out CSVs without the required header,
    /// merge matching CSVs in filename order, and return the names of used CSVs.
    pub fn scan_dir(&mut self, dir: &str) -> Vec<String> {
        let mut files: Vec<(String, String, String)> = Vec::new();
        collect_csv_files(dir, &mut files);
        files.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.2.cmp(&b.2)));
        let mut used = Vec::new();
        for (_, name, full) in files {
            if let Some(bytes) = fs::read_file(&full) {
                if self.load_csv(&bytes) {
                    used.push(name);
                }
            }
        }
        used
    }

    /// Zero-copy streaming parser for translation CSVs.
    /// Validates required header columns (`handler`, `asset`, `entry_id`, `translation`)
    /// and maps their indices dynamically. Returns `false` if the header is invalid.
    pub fn load_csv(&mut self, raw: &[u8]) -> bool {
        let mut cursor = CsvScanner::new(raw);

        let Some(cols) = parse_csv_header(&mut cursor) else {
            return false;
        };

        let max_col = cols
            .handler
            .max(cols.asset)
            .max(cols.entry_id)
            .max(cols.translation);

        let mut tr_buf = Vec::with_capacity(256);
        let mut cur_mesg_asset = String::new();
        let mut cur_mesg_map: BTreeMap<u32, String> = BTreeMap::new();

        let flush_mesg = |target: &mut BTreeMap<String, BTreeMap<u32, String>>,
                          asset: &mut String,
                          map: &mut BTreeMap<u32, String>| {
            if map.is_empty() {
                return;
            }
            let drained = core::mem::take(map);
            if let Some(existing) = target.get_mut(asset.as_str()) {
                existing.extend(drained);
            } else {
                target.insert(core::mem::take(asset), drained);
            }
            asset.clear();
        };

        while !cursor.eof() {
            let empty = RawField { slice: &[], quoted: false };
            let mut f_handler = empty;
            let mut f_asset = empty;
            let mut f_entry_id = empty;
            let mut f_tr = empty;

            for col in 0..=max_col {
                let f = cursor.next_field_raw();
                if col == cols.handler {
                    f_handler = f;
                } else if col == cols.asset {
                    f_asset = f;
                } else if col == cols.entry_id {
                    f_entry_id = f;
                } else if col == cols.translation {
                    f_tr = f;
                }
            }
            cursor.skip_rest_of_row();

            if f_tr.is_empty() {
                continue;
            }

            let Ok(handler) = core::str::from_utf8(f_handler.slice) else {
                continue;
            };
            let Ok(asset) = core::str::from_utf8(f_asset.slice) else {
                continue;
            };
            let Ok(entry_id) = core::str::from_utf8(f_entry_id.slice) else {
                continue;
            };

            let Some(translation) = f_tr.decode_into(&mut tr_buf) else {
                continue;
            };
            if translation.trim().is_empty() {
                continue;
            }

            match handler.trim() {
                "mesg" => {
                    if let Ok(eid) = entry_id.trim().parse::<u32>() {
                        let asset = asset.trim();
                        if cur_mesg_asset.as_str() != asset {
                            flush_mesg(&mut self.mesg, &mut cur_mesg_asset, &mut cur_mesg_map);
                            cur_mesg_asset.push_str(asset);
                        }
                        cur_mesg_map.insert(eid, String::from(translation));
                    }
                }
                "qtable" => {
                    if let Some(rc) = parse_row_col(entry_id.trim()) {
                        let asset = asset.trim();
                        if let Some(map) = self.qtable.get_mut(asset) {
                            map.insert(rc, String::from(translation));
                        } else {
                            let mut map = BTreeMap::new();
                            map.insert(rc, String::from(translation));
                            self.qtable.insert(String::from(asset), map);
                        }
                    }
                }
                _ => {}
            }
        }
        flush_mesg(&mut self.mesg, &mut cur_mesg_asset, &mut cur_mesg_map);
        true
    }
}

struct CsvColumns {
    handler: usize,
    asset: usize,
    entry_id: usize,
    translation: usize,
}

pub(crate) fn collect_csv_files(dir: &str, out: &mut Vec<(String, String, String)>) {
    let entries = fs::list_dir(dir);
    for (name, is_dir) in entries {
        let full = format!("{dir}/{name}");
        if is_dir {
            collect_csv_files(&full, out);
        } else if name.ends_with(".csv") || name.ends_with(".CSV") {
            let mut key = name.clone();
            key.make_ascii_lowercase();
            out.push((key, name, full));
        }
    }
}

fn parse_csv_header(cursor: &mut CsvScanner<'_>) -> Option<CsvColumns> {
    if cursor.eof() {
        return None;
    }
    let mut handler = None;
    let mut asset = None;
    let mut entry_id = None;
    let mut translation = None;
    let mut col = 0usize;

    while !cursor.row_ended && !cursor.eof() {
        let f = cursor.next_field_raw();
        if let Ok(name) = core::str::from_utf8(f.slice) {
            match name.trim() {
                "handler" => handler = Some(col),
                "asset" => asset = Some(col),
                "entry_id" => entry_id = Some(col),
                "translation" => translation = Some(col),
                _ => {}
            }
        }
        col += 1;
    }
    cursor.row_ended = false;

    Some(CsvColumns {
        handler: handler?,
        asset: asset?,
        entry_id: entry_id?,
        translation: translation?,
    })
}

fn parse_row_col(s: &str) -> Option<(u32, u32)> {
    let rest = s.strip_prefix('r')?;
    let (r_str, c_str) = rest.split_once("_c")?;
    Some((r_str.parse::<u32>().ok()?, c_str.parse::<u32>().ok()?))
}

#[derive(Copy, Clone)]
pub(crate) struct RawField<'a> {
    pub(crate) slice: &'a [u8],
    pub(crate) quoted: bool,
}

impl<'a> RawField<'a> {
    #[inline]
    pub(crate) fn is_empty(&self) -> bool {
        self.slice.is_empty()
    }

    /// Returns a `&str` without allocating if there are no escaped `""` pairs.
    pub(crate) fn decode_into<'b>(&self, scratch: &'b mut Vec<u8>) -> Option<&'b str>
    where
        'a: 'b,
    {
        if !self.quoted || !self.slice.contains(&b'"') {
            return core::str::from_utf8(self.slice).ok();
        }
        scratch.clear();
        let mut i = 0usize;
        while i < self.slice.len() {
            let b = self.slice[i];
            scratch.push(b);
            if b == b'"' && i + 1 < self.slice.len() && self.slice[i + 1] == b'"' {
                i += 2;
            } else {
                i += 1;
            }
        }
        core::str::from_utf8(scratch).ok()
    }
}

pub(crate) struct CsvScanner<'a> {
    bytes: &'a [u8],
    pos: usize,
    pub(crate) row_ended: bool,
}

impl<'a> CsvScanner<'a> {
    pub(crate) fn new(bytes: &'a [u8]) -> Self {
        Self {
            bytes,
            pos: 0,
            row_ended: false,
        }
    }

    #[inline]
    pub(crate) fn eof(&self) -> bool {
        self.pos >= self.bytes.len()
    }

    pub(crate) fn next_field_raw(&mut self) -> RawField<'a> {
        if self.row_ended || self.pos >= self.bytes.len() {
            return RawField {
                slice: &[],
                quoted: false,
            };
        }

        if self.bytes[self.pos] == b'"' {
            self.pos += 1;
            let start = self.pos;
            while self.pos < self.bytes.len() {
                if self.bytes[self.pos] == b'"' {
                    if self.pos + 1 < self.bytes.len() && self.bytes[self.pos + 1] == b'"' {
                        self.pos += 2;
                        continue;
                    }
                    let end = self.pos;
                    self.pos += 1;
                    self.consume_sep();
                    return RawField {
                        slice: &self.bytes[start..end],
                        quoted: true,
                    };
                }
                self.pos += 1;
            }
            self.row_ended = true;
            RawField {
                slice: &self.bytes[start..],
                quoted: true,
            }
        } else {
            let start = self.pos;
            while self.pos < self.bytes.len() {
                let b = self.bytes[self.pos];
                if b == b',' || b == b'\n' || b == b'\r' {
                    break;
                }
                self.pos += 1;
            }
            let end = self.pos;
            self.consume_sep();
            RawField {
                slice: &self.bytes[start..end],
                quoted: false,
            }
        }
    }

    #[inline]
    fn consume_sep(&mut self) {
        if self.pos >= self.bytes.len() {
            self.row_ended = true;
            return;
        }
        match self.bytes[self.pos] {
            b',' => {
                self.pos += 1;
            }
            b'\r' => {
                self.pos += 1;
                if self.pos < self.bytes.len() && self.bytes[self.pos] == b'\n' {
                    self.pos += 1;
                }
                self.row_ended = true;
            }
            b'\n' => {
                self.pos += 1;
                self.row_ended = true;
            }
            _ => {}
        }
    }

    #[inline]
    fn skip_field(&mut self) {
        let _ = self.next_field_raw();
    }

    pub(crate) fn skip_rest_of_row(&mut self) {
        while !self.row_ended && self.pos < self.bytes.len() {
            self.skip_field();
        }
        self.row_ended = false;
    }
}

#[inline]
fn read_u32(data: &[u8], off: usize) -> u32 {
    u32::from_le_bytes([data[off], data[off + 1], data[off + 2], data[off + 3]])
}

#[inline]
fn align16(n: usize) -> usize {
    (n + 15) & !15
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'A'..=b'F' => Some(b - b'A' + 10),
        b'a'..=b'f' => Some(b - b'a' + 10),
        _ => None,
    }
}

fn decode_hex_pair(hi: u8, lo: u8) -> Option<u8> {
    Some((hex_val(hi)? << 4) | hex_val(lo)?)
}

fn ctrl_payload_len(code: u8) -> Option<usize> {
    match code {
        0x01 => Some(4),
        0x02 | 0x04 | 0x10 => Some(0),
        0x03 | 0x0F | 0x11 => Some(2),
        _ => None,
    }
}

fn encode_mesg_text(text: &str) -> Vec<u8> {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'\r' {
            i += 1;
            if i < bytes.len() && bytes[i] == b'\n' {
                i += 1;
            }
            out.push(b'\n');
            continue;
        }
        if i + 4 < bytes.len() && bytes[i] == b'{' && bytes[i + 1] == b'{' {
            if let Some(rel_end) = bytes[i + 2..].windows(2).position(|w| w == b"}}") {
                let tok = &bytes[i + 2..i + 2 + rel_end];
                if let Some(encoded) = try_encode_token(tok) {
                    out.extend_from_slice(&encoded);
                    i = i + 4 + rel_end;
                    continue;
                }
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    out
}

fn try_encode_token(tok: &[u8]) -> Option<Vec<u8>> {
    if tok.len() == 6 && &tok[0..4] == b"RAW:" {
        return Some(alloc::vec![decode_hex_pair(tok[4], tok[5])?]);
    }
    if tok.len() < 2 {
        return None;
    }
    let code = decode_hex_pair(tok[0], tok[1])?;
    let expected_len = ctrl_payload_len(code)?;
    let payload_hex = if tok.len() == 2 {
        &[][..]
    } else if tok.len() > 3 && tok[2] == b':' {
        &tok[3..]
    } else {
        return None;
    };
    if payload_hex.len() != expected_len * 2 {
        return None;
    }
    let mut res = Vec::with_capacity(2 + expected_len);
    res.push(0xFF);
    res.push(code);
    for pair in payload_hex.chunks_exact(2) {
        res.push(decode_hex_pair(pair[0], pair[1])?);
    }
    Some(res)
}

/// Patch a `MESG` binary blob in memory. Returns `None` if no entries matched.
pub fn patch_mesg(data: &[u8], edits: &BTreeMap<u32, String>) -> Option<Vec<u8>> {
    if data.len() < MESG_HEADER_LEN || &data[0..4] != b"MESG" {
        return None;
    }
    let cnt = read_u32(data, 0x14) as usize;
    let tab_end = MESG_HEADER_LEN + cnt * 8;
    if cnt == 0 || tab_end > data.len() {
        return None;
    }

    let mut applied = 0usize;
    let mut ids = Vec::with_capacity(cnt);
    let mut offs = Vec::with_capacity(cnt + 1);
    for k in 0..cnt {
        let base = MESG_HEADER_LEN + k * 8;
        ids.push(read_u32(data, base));
        offs.push(read_u32(data, base + 4) as usize);
    }
    offs.push(data.len());

    let mut out = Vec::with_capacity(data.len() + 1024);
    out.extend_from_slice(&data[0..MESG_HEADER_LEN]);
    let mut body = Vec::with_capacity(data.len().saturating_sub(tab_end));

    for k in 0..cnt {
        let eid = ids[k];
        let start = offs[k];
        let end = offs[k + 1];
        if start > end || end > data.len() {
            return None;
        }
        let orig = &data[start..end];
        let orig_no_nul = orig.strip_suffix(&[0]).unwrap_or(orig);

        let entry_off = (tab_end + body.len()) as u32;
        out.extend_from_slice(&eid.to_le_bytes());
        out.extend_from_slice(&entry_off.to_le_bytes());

        if let Some(tr) = edits.get(&eid) {
            body.extend_from_slice(&encode_mesg_text(tr));
            applied += 1;
        } else {
            body.extend_from_slice(orig_no_nul);
        }
        body.push(0);
    }

    if applied == 0 {
        return None;
    }
    out.extend_from_slice(&body);
    let total_len = out.len() as u32;
    out[4..8].copy_from_slice(&total_len.to_le_bytes());
    Some(out)
}

/// Extract the embedded QTable name (`tname`) from a QTable binary buffer.
pub fn qtable_name(data: &[u8]) -> Option<&str> {
    if data.len() < 64 {
        return None;
    }
    let recsz = read_u32(data, 4) as usize;
    let ta_st = read_u32(data, 8) as usize;
    let ta_sz = read_u32(data, 12) as usize;
    let td_st = read_u32(data, 16) as usize;
    let td_sz = read_u32(data, 20) as usize;
    let rel_st = read_u32(data, 24) as usize;
    let rel_num = read_u32(data, 28) as usize;
    let tname_off = read_u32(data, 36) as usize;
    if recsz == 0
        || ta_st != 64
        || ta_sz == 0
        || td_st < ta_st.saturating_add(ta_sz)
        || td_st.saturating_add(td_sz) > data.len()
        || rel_st.saturating_add(rel_num.saturating_mul(4)) > data.len()
        || tname_off >= ta_sz
    {
        return None;
    }
    let start = ta_st + tname_off;
    let end = data[start..ta_st + ta_sz].iter().position(|&b| b == 0)?;
    if end == 0 {
        return None;
    }
    core::str::from_utf8(&data[start..start + end]).ok()
}

/// Patch a `QTable` binary blob in memory. Returns `None` if no cells matched.
pub fn patch_qtable(data: &[u8], edits: &BTreeMap<(u32, u32), String>) -> Option<Vec<u8>> {
    if data.len() < 64 {
        return None;
    }
    let mut hdr = [0u32; 16];
    for (i, slot) in hdr.iter_mut().enumerate() {
        *slot = read_u32(data, i * 4);
    }
    let recsz = hdr[1] as usize;
    let ta_st = hdr[2] as usize;
    let td_st = hdr[4] as usize;
    let td_sz = hdr[5] as usize;
    let rel_st = hdr[6] as usize;
    let rel_num = hdr[7] as usize;
    let tname_off = hdr[9] as usize;
    let gname_off = hdr[10] as usize;
    let u38 = hdr[14] as usize;

    if recsz == 0 || rel_num == 0 || td_st + td_sz > data.len() || rel_st + rel_num * 4 > data.len() {
        return None;
    }

    let tname_start = ta_st + tname_off;
    let tname_end = tname_start + data[tname_start..].iter().position(|&b| b == 0)? + 1;
    let tname_bytes = &data[tname_start..tname_end];

    let gname_start = ta_st + gname_off;
    let gname_end = gname_start + data[gname_start..].iter().position(|&b| b == 0)? + 1;
    let gname_bytes = &data[gname_start..gname_end];

    let mut new_ta = Vec::with_capacity(hdr[3] as usize + 512);
    let mut td_buf = data[td_st..td_st + td_sz].to_vec();
    let mut new_rel_ptrs = Vec::with_capacity(rel_num);
    let mut applied = 0usize;

    for i in 0..rel_num {
        let ptr_off = read_u32(data, rel_st + i * 4) as usize;
        if ptr_off < td_st || ptr_off + 4 > td_st + td_sz {
            return None;
        }
        let rel_in_td = ptr_off - td_st;
        new_rel_ptrs.push(rel_in_td);

        let old_str_off = read_u32(data, ptr_off) as usize;
        if old_str_off >= data.len() {
            return None;
        }
        let old_len = data[old_str_off..].iter().position(|&b| b == 0)?;
        let row_idx = (rel_in_td / recsz) as u32;
        let col_off = (rel_in_td % recsz) as u32;

        let new_str_abs = (ta_st + new_ta.len()) as u32;
        if let Some(tr) = edits.get(&(row_idx, col_off)) {
            new_ta.extend_from_slice(tr.as_bytes());
            new_ta.push(0);
            applied += 1;
        } else {
            new_ta.extend_from_slice(&data[old_str_off..old_str_off + old_len + 1]);
        }
        td_buf[rel_in_td..rel_in_td + 4].copy_from_slice(&new_str_abs.to_le_bytes());
    }

    if applied == 0 {
        return None;
    }

    let new_tname_off = new_ta.len() as u32;
    new_ta.extend_from_slice(tname_bytes);
    let new_gname_off = new_ta.len() as u32;
    new_ta.extend_from_slice(gname_bytes);

    let new_ta_sz = new_ta.len();
    let new_td_st = align16(ta_st + new_ta_sz);
    let new_rel_st = align16(new_td_st + td_sz);
    let new_rel_end = align16(new_rel_st + rel_num * 4);
    let old_tail = if u38 != 0 && u38 <= data.len() {
        &data[u38..]
    } else {
        &[]
    };
    let new_u38 = if u38 != 0 { new_rel_end as u32 } else { 0 };

    hdr[3] = new_ta_sz as u32;
    hdr[4] = new_td_st as u32;
    hdr[6] = new_rel_st as u32;
    hdr[9] = new_tname_off;
    hdr[10] = new_gname_off;
    hdr[14] = new_u38;

    let mut out = Vec::with_capacity(new_rel_end + old_tail.len() + 16);
    for w in hdr {
        out.extend_from_slice(&w.to_le_bytes());
    }
    out.extend_from_slice(&new_ta);
    out.resize(new_td_st, 0);
    out.extend_from_slice(&td_buf);
    out.resize(new_rel_st, 0);
    for rel_in_td in new_rel_ptrs {
        out.extend_from_slice(&((new_td_st + rel_in_td) as u32).to_le_bytes());
    }
    if !old_tail.is_empty() {
        out.resize(new_rel_end, 0);
        out.extend_from_slice(old_tail);
    } else {
        out.resize(align16(out.len()), 0);
    }
    Some(out)
}

#[unsafe(no_mangle)]
pub extern "C" fn hook_text_asset_get_bytes(
    this: *mut c_void,
    method: *const c_void,
) -> *mut SystemByteArray {
    ensure_orig_targets();
    let mut data = unsafe { orig_tramp_0(this, method) };
    if !data.is_null() && mod_index::has_qtable() {
        if let Some(raw) = unsafe { il2cpp::byte_array_slice(data) } {
            if let Some(tname) = qtable_name(raw) {
                if let Some(edits) = mod_index::get().text.qtable.get(tname) {
                    if let Some(new_bytes) = patch_qtable(raw, edits) {
                        let klass = unsafe { (*data).obj.klass };
                        let new_arr = unsafe { il2cpp::alloc_byte_array(klass, &new_bytes) };
                        if !new_arr.is_null() {
                            data = new_arr;
                        }
                    }
                }
            }
        }
    }
    data
}

#[inline]
fn run_msg_load_cb(
    this: *mut MsgDisplayClass,
    res: *mut c_void,
    method: *const c_void,
    orig: unsafe extern "C" fn(*mut MsgDisplayClass, *mut c_void, *const c_void),
) {
    ensure_orig_targets();
    let active = mod_index::has_mesg();
    let tid = if active { rtld::current_thread_id() } else { 0 };
    if active && !this.is_null() {
        let _ = mod_index::get();
        if let Some(name) = unsafe { il2cpp::read_il2cpp_string((*this).asset_name) } {
            with_active_mesg(|map| {
                map.insert(tid, name);
            });
        }
    }
    unsafe { orig(this, res, method) };
    if active {
        with_active_mesg(|map| {
            map.remove(&tid);
        });
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn hook_msg_dc55(
    this: *mut MsgDisplayClass,
    res: *mut c_void,
    method: *const c_void,
) {
    run_msg_load_cb(this, res, method, orig_tramp_1);
}

#[unsafe(no_mangle)]
pub extern "C" fn hook_msg_dc56(
    this: *mut MsgDisplayClass,
    res: *mut c_void,
    method: *const c_void,
) {
    run_msg_load_cb(this, res, method, orig_tramp_2);
}

#[unsafe(no_mangle)]
pub extern "C" fn hook_message_group_ctor(
    this: *mut c_void,
    mut readdata: *mut SystemByteArray,
    method: *const c_void,
) {
    ensure_orig_targets();
    if mod_index::has_mesg() {
        if let Some(raw) = unsafe { il2cpp::byte_array_slice(readdata) } {
            let tid = rtld::current_thread_id();
            let asset = with_active_mesg(|map| map.get(&tid).cloned());
            if let Some(asset_name) = asset {
                if let Some(edits) = mod_index::get().text.mesg.get(&asset_name) {
                    if let Some(new_bytes) = patch_mesg(raw, edits) {
                        let klass = unsafe { (*readdata).obj.klass };
                        let new_arr = unsafe { il2cpp::alloc_byte_array(klass, &new_bytes) };
                        if !new_arr.is_null() {
                            readdata = new_arr;
                        }
                    }
                }
            }
        }
    }
    unsafe { orig_tramp_3(this, readdata, method) };
}
