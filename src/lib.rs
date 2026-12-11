//! lobcore: native 100k-tier futures limit-order-book kernel.
//!
//! Exact integer (u128) impact accounting, three interchangeable engines
//! (Fenwick / blocked array / naive), columnar `LOB1` wire input with
//! compact and reverse-strided layouts, and a C ABI for the Python
//! acceptance harness and risk console.

pub mod engine;
pub mod ffi;
pub mod run;
pub mod serialize;
pub mod types;
pub mod wire;

pub use run::run_view;
pub use types::*;
