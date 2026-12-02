use alloc::string::String;
use alloc::vec::Vec;

#[repr(C)]
#[derive(Copy, Clone, Default)]
struct FileHandle {
    handle: *mut core::ffi::c_void,
}

#[repr(C)]
#[derive(Copy, Clone, Default)]
struct DirectoryHandle {
    handle: *mut core::ffi::c_void,
}

#[repr(C)]
struct DirectoryEntry {
    name: [u8; 769],
    _pad0: [u8; 3],
    entry_type: i8, // 0 = Directory, 1 = File
    _pad1: [u8; 3],
    file_size: i64,
}

const OPEN_MODE_READ: i32 = 1;
const OPEN_DIR_ALL: i32 = 3; // Directory (1) | File (2)

unsafe extern "C" {
    #[link_name = "_ZN2nn2fs8OpenFileEPNS0_10FileHandleEPKci"]
    fn nn_fs_open_file(out: *mut FileHandle, path: *const u8, mode: i32) -> u32;

    #[link_name = "_ZN2nn2fs9CloseFileENS0_10FileHandleE"]
    fn nn_fs_close_file(handle: FileHandle);

    #[link_name = "_ZN2nn2fs11GetFileSizeEPlNS0_10FileHandleE"]
    fn nn_fs_get_file_size(out_size: *mut i64, handle: FileHandle) -> u32;

    #[link_name = "_ZN2nn2fs8ReadFileENS0_10FileHandleElPvm"]
    fn nn_fs_read_file(handle: FileHandle, offset: i64, buf: *mut u8, size: usize) -> u32;

    #[link_name = "_ZN2nn2fs13OpenDirectoryEPNS0_15DirectoryHandleEPKci"]
    fn nn_fs_open_directory(out: *mut DirectoryHandle, path: *const u8, mode: i32) -> u32;

    #[link_name = "_ZN2nn2fs13ReadDirectoryEPlPNS0_14DirectoryEntryENS0_15DirectoryHandleEl"]
    fn nn_fs_read_directory(
        out_count: *mut i64,
        entries: *mut DirectoryEntry,
        handle: DirectoryHandle,
        max_entries: i64,
    ) -> u32;

    #[link_name = "_ZN2nn2fs14CloseDirectoryENS0_15DirectoryHandleE"]
    fn nn_fs_close_directory(handle: DirectoryHandle);
}

fn to_cstr(path: &str) -> Vec<u8> {
    let mut buf = Vec::with_capacity(path.len() + 1);
    buf.extend_from_slice(path.as_bytes());
    buf.push(0);
    buf
}

pub fn read_file(path: &str) -> Option<Vec<u8>> {
    let cpath = to_cstr(path);
    let mut handle = FileHandle::default();
    if unsafe { nn_fs_open_file(&mut handle, cpath.as_ptr(), OPEN_MODE_READ) } != 0 {
        return None;
    }

    let mut size: i64 = 0;
    let rc_size = unsafe { nn_fs_get_file_size(&mut size, handle) };
    if rc_size != 0 || size < 0 {
        unsafe { nn_fs_close_file(handle) };
        return None;
    }

    let len = size as usize;
    let mut data = Vec::with_capacity(len);
    let rc_read = if len > 0 {
        unsafe {
            data.set_len(len);
            nn_fs_read_file(handle, 0, data.as_mut_ptr(), len)
        }
    } else {
        0
    };
    unsafe { nn_fs_close_file(handle) };

    if rc_read == 0 { Some(data) } else { None }
}

/// Returns `(entry_name, is_dir)` pairs inside `dir_path`.
pub fn list_dir(dir_path: &str) -> Vec<(String, bool)> {
    let cpath = to_cstr(dir_path);
    let mut handle = DirectoryHandle::default();
    if unsafe { nn_fs_open_directory(&mut handle, cpath.as_ptr(), OPEN_DIR_ALL) } != 0 {
        return Vec::new();
    }

    let mut result = Vec::new();
    let mut batch: Vec<DirectoryEntry> = Vec::with_capacity(16);
    unsafe {
        batch.set_len(16);
        core::ptr::write_bytes(batch.as_mut_ptr(), 0, 16);
    }

    loop {
        let mut count: i64 = 0;
        let rc = unsafe { nn_fs_read_directory(&mut count, batch.as_mut_ptr(), handle, 16) };
        if rc != 0 || count <= 0 {
            break;
        }
        for entry in &batch[..count as usize] {
            let end = entry.name.iter().position(|&b| b == 0).unwrap_or(entry.name.len());
            if let Ok(name) = core::str::from_utf8(&entry.name[..end]) {
                result.push((String::from(name), entry.entry_type == 0));
            }
        }
    }

    unsafe { nn_fs_close_directory(handle) };
    result
}
