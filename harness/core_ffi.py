"""ctypes bridge to the compiled Rust `lobcore` cdylib.

The hot acceptance loop uses :func:`call_core_raw` (one cross-boundary call,
result copied back into Python bytes, Rust holder released); parsing is kept
separate so the gate-3 timer can attribute marshalling cost honestly.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
from pathlib import Path

from lobwire import parse_result

ROOT = Path(__file__).resolve().parent.parent
LIB_PATH = ROOT / "target" / "release" / "liblobcore.so"


def build_core() -> Path:
    """Build the release cdylib (pure-std Rust, offline-friendly).

    Always invoke cargo so a stale `.so` after a Rust edit is rebuilt; cargo
    itself is an incremental no-op when nothing changed.  Route TMPDIR onto
    the workspace mount when the ambient temp dir is missing/unusable (some
    sandboxes have a full root filesystem while /workspace has space).
    """
    env = os.environ.copy()
    tmpdir = env.get("TMPDIR")
    if not tmpdir or not Path(tmpdir).is_dir():
        env["TMPDIR"] = str(ROOT / ".tmp")
        (ROOT / ".tmp").mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["cargo", "build", "--lib", "--release"],
        cwd=str(ROOT),
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return LIB_PATH


_LIB: ctypes.CDLL | None = None


def lib() -> ctypes.CDLL:
    global _LIB
    if _LIB is None:
        build_core()
        _LIB = ctypes.CDLL(str(LIB_PATH))
        _LIB.lob_version.restype = ctypes.c_char_p
        _LIB.lob_run_view.restype = ctypes.c_void_p
        _LIB.lob_run_view.argtypes = [
            ctypes.c_void_p, ctypes.c_uint64, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32,
        ]
        _LIB.lob_holder_len.restype = ctypes.c_uint64
        _LIB.lob_holder_len.argtypes = [ctypes.c_void_p]
        _LIB.lob_holder_data.restype = ctypes.c_void_p
        _LIB.lob_holder_data.argtypes = [ctypes.c_void_p]
        _LIB.lob_free_holder.argtypes = [ctypes.c_void_p]
        _LIB.lob_last_error.restype = ctypes.c_char_p
    return _LIB


def version() -> str:
    return lib().lob_version().decode()


def call_core_raw(blob: bytes, engine: int = 1, snapshot: bool = False,
                  block_size: int = 0) -> bytes:
    """Invoke the Rust kernel over a LOB1 blob and return the result blob."""
    l = lib()
    buf = ctypes.create_string_buffer(blob, len(blob))
    ptr = ctypes.cast(buf, ctypes.c_void_p)
    holder = l.lob_run_view(
        ptr, len(blob), int(engine), 1 if snapshot else 0, int(block_size)
    )
    if not holder:
        msg = l.lob_last_error()
        raise RuntimeError(f"lobcore FFI call failed: {msg.decode() if msg else 'unknown'}")
    try:
        n = l.lob_holder_len(holder)
        data_ptr = l.lob_holder_data(holder)
        if not data_ptr or n == 0:
            raise RuntimeError("lobcore returned empty result")
        return ctypes.string_at(data_ptr, n)
    finally:
        l.lob_free_holder(holder)


def run_core(blob: bytes, engine: int = 1, snapshot: bool = False,
             block_size: int = 0) -> dict:
    return parse_result(call_core_raw(blob, engine, snapshot, block_size))
