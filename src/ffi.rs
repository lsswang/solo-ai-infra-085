//! C ABI surface consumed by the Python ctypes harness.
//!
//! The run call returns an opaque [`BlobHolder`] owned by Rust; the caller
//! reads length/data pointers and must release it with [`lob_free_holder`].
//! This keeps allocation and deallocation inside the same shared object.

use std::cell::RefCell;
use std::os::raw::c_char;
use std::panic;
use std::ptr;
use std::time::Instant;

use crate::run::run_view;
use crate::serialize::encode_report;
use crate::types::*;

/// Opaque heap holder for the serialized result blob.
pub struct BlobHolder {
    bytes: Vec<u8>,
}

thread_local! {
    static LAST_ERROR: RefCell<Vec<u8>> = RefCell::new(Vec::new());
}

fn set_last_error(msg: &str) {
    LAST_ERROR.with(|e| {
        let mut b = e.borrow_mut();
        b.clear();
        b.extend_from_slice(msg.as_bytes());
        b.push(0);
    });
}

#[no_mangle]
pub extern "C" fn lob_version() -> *const c_char {
    b"lobcore-0.1.0 (rust exact-u128 LOB)\0".as_ptr() as *const c_char
}

#[no_mangle]
pub extern "C" fn lob_last_error() -> *const c_char {
    LAST_ERROR.with(|e| {
        let b = e.borrow();
        if b.is_empty() {
            return b"ok\0".as_ptr() as *const c_char;
        }
        b.as_ptr() as *const c_char
    })
}

/// Run the full pipeline over `[ptr, ptr+len)` encoded `LOB1` bytes.
/// Returns an opaque holder, or null on error (see `lob_last_error`).
///
/// `engine`: 0=Fenwick, 1=Block, 2=Naive.
/// `want_snapshot`: nonzero appends the final 100k-tier book snapshot.
/// `block_size`: 0 uses 64; otherwise the blocked route block width.
#[no_mangle]
pub unsafe extern "C" fn lob_run_view(
    ptr: *const u8,
    len: u64,
    engine: u32,
    want_snapshot: u32,
    block_size: u32,
) -> *mut BlobHolder {
    let captured = panic::catch_unwind(panic::AssertUnwindSafe(|| -> Result<BlobHolder> {
        if ptr.is_null() {
            return Err(CoreError::bad_arg("null input pointer"));
        }
        let data = std::slice::from_raw_parts(ptr, len as usize);
        let opts = RunOptions {
            engine,
            staged_levels: false,
            snapshot: want_snapshot != 0,
            block_size,
        };
        let report = run_view(data, opts)?;
        let t_ser = Instant::now();
        let mut bytes = encode_report(&report, 0, 0);
        let ser_ns = t_ser.elapsed().as_nanos() as u64;
        // Patch the serialize_ns header field (RESULT_HEADER_FMT offset 48).
        bytes[48..56].copy_from_slice(&ser_ns.to_le_bytes());
        Ok(BlobHolder { bytes })
    }));

    match captured {
        Ok(Ok(holder)) => Box::into_raw(Box::new(holder)),
        Ok(Err(e)) => {
            set_last_error(&e.to_string());
            ptr::null_mut()
        }
        Err(_) => {
            set_last_error("lobcore panic caught at FFI boundary");
            ptr::null_mut()
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn lob_holder_len(h: *const BlobHolder) -> u64 {
    if h.is_null() {
        return 0;
    }
    (*h).bytes.len() as u64
}

#[no_mangle]
pub unsafe extern "C" fn lob_holder_data(h: *const BlobHolder) -> *const u8 {
    if h.is_null() {
        return ptr::null();
    }
    (*h).bytes.as_ptr()
}

#[no_mangle]
pub unsafe extern "C" fn lob_free_holder(h: *mut BlobHolder) {
    if !h.is_null() {
        drop(Box::from_raw(h));
    }
}
