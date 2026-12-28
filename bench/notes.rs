// Darwin ARM64 callback for callback.c. Every successful request opens one
// read-only connection and encodes the most recent notes directly into JSON.
use std::{
    ffi::{c_char, c_int, c_void},
    io::Write,
    ptr, slice,
};

type Handle = *mut c_void;
const READ_ONLY: c_int = 1;
const ROW: c_int = 100;
const DONE: c_int = 101;

extern "C" {
    fn sqlite3_open_v2(path: *const u8, db: *mut Handle, flags: c_int, vfs: *const c_char)
        -> c_int;
    fn sqlite3_busy_timeout(db: Handle, ms: c_int) -> c_int;
    fn sqlite3_prepare_v2(
        db: Handle,
        query: *const c_char,
        len: c_int,
        stmt: *mut Handle,
        tail: *mut *const c_char,
    ) -> c_int;
    fn sqlite3_step(stmt: Handle) -> c_int;
    fn sqlite3_column_int64(stmt: Handle, column: c_int) -> i64;
    fn sqlite3_finalize(stmt: Handle) -> c_int;
    fn sqlite3_close(db: Handle) -> c_int;
    fn note_title(stmt: Handle, title: *mut u8) -> c_int;
    fn note_send(bytes: *const u8, size: usize) -> u64;
}

fn append_title(out: &mut Vec<u8>, title: &[u8]) {
    const HEX: &[u8] = b"0123456789abcdef";
    out.push(b'"');
    for &byte in title {
        match byte {
            0..=31 => out.extend_from_slice(&[
                92,
                b'u',
                b'0',
                b'0',
                HEX[(byte >> 4) as usize],
                HEX[(byte & 15) as usize],
            ]),
            b'"' | 92 => out.extend_from_slice(&[92, byte]),
            _ => out.push(byte),
        }
    }
    out.push(b'"');
}

// The active statement remains alive for all sqlite3_step and column calls.
unsafe fn recent(stmt: Handle, out: &mut Vec<u8>) -> bool {
    let mut title = [0; 120];
    let mut status = sqlite3_step(stmt);
    out.push(b'[');
    while status == ROW {
        let id = sqlite3_column_int64(stmt, 0);
        let n = note_title(stmt, title.as_mut_ptr());
        if n < 0 {
            return false;
        }
        if out.len() > 1 {
            out.push(b',');
        }
        write!(out, "{{\"id\":{id},\"title\":").unwrap();
        append_title(out, &title[..n as usize]);
        out.push(b'}');
        status = sqlite3_step(stmt);
    }
    out.push(b']');
    status == DONE
}

/// # Safety
/// Caller holds the three non-null byte arrays live and immutable during the call.
/// The database path includes its terminating NUL. The C reply helper copies
/// the output synchronously before its backing vector goes out of scope.
#[no_mangle]
pub unsafe extern "C" fn notes_get(
    method: *const u8,
    method_len: usize,
    path: *const u8,
    path_len: usize,
    database: *const u8,
    database_len: usize,
) -> u64 {
    if slice::from_raw_parts(path, path_len) != b"/api/notes" {
        return 404;
    }
    if slice::from_raw_parts(method, method_len) != b"GET" {
        return 405;
    }
    if slice::from_raw_parts(database, database_len).last() != Some(&0) {
        return 500;
    }
    let mut db = ptr::null_mut();
    let mut stmt = ptr::null_mut();
    let query = c"SELECT id, title FROM notes ORDER BY id DESC LIMIT 20";
    if sqlite3_open_v2(database, &mut db, READ_ONLY, ptr::null()) != 0
        || sqlite3_busy_timeout(db, 2000) != 0
        || sqlite3_prepare_v2(db, query.as_ptr(), -1, &mut stmt, ptr::null_mut()) != 0
    {
        sqlite3_close(db);
        return 500;
    }
    let mut bytes = Vec::with_capacity(3072);
    let ok = recent(stmt, &mut bytes);
    let finish = sqlite3_finalize(stmt);
    let closed = sqlite3_close(db);
    if !ok || finish != 0 || closed != 0 {
        return 500;
    }
    note_send(bytes.as_ptr(), bytes.len())
}
