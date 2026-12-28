"""FFI_PYO3_CBINDGEN_GLUE: a C ABI export for the Rust units, its C header and a Python ctypes binding.

PyO3 itself is not used: the binding is plain C ABI so it builds offline with no crates.
"""

from __future__ import annotations

from polyfax_agent.emitters.model import Workspace

HEADER = """/* Generated C ABI. Do not edit. */
#pragma once
char *pfx_call(const char *request_json);
void pfx_free(char *reply);
"""

LIB = r'''//! Generated C ABI surface. Do not edit.
use std::ffi::{CStr, CString};
use std::os::raw::c_char;

/// # Safety
/// `request` must be a valid NUL-terminated string. The reply must be released with `pfx_free`.
#[no_mangle]
pub unsafe extern "C" fn pfx_call(request: *const c_char) -> *mut c_char {
    let text = if request.is_null() { String::new() } else {
        CStr::from_ptr(request).to_string_lossy().into_owned()
    };
    CString::new(serve(&text)).map(CString::into_raw).unwrap_or(std::ptr::null_mut())
}

/// # Safety
/// `reply` must come from `pfx_call` and be freed once.
#[no_mangle]
pub unsafe extern "C" fn pfx_free(reply: *mut c_char) {
    if !reply.is_null() {
        drop(CString::from_raw(reply));
    }
}
'''

BINDING = '''"""Generated ctypes binding for the Rust C ABI. Do not edit."""
import ctypes
import json


class RustLibrary:
    def __init__(self, path):
        self._lib = ctypes.CDLL(path)
        self._lib.pfx_call.argtypes = [ctypes.c_char_p]
        self._lib.pfx_call.restype = ctypes.c_void_p
        self._lib.pfx_free.argtypes = [ctypes.c_void_p]

    def call(self, unit, value):
        line = json.dumps({"id": 0, "unit": unit, "input": value}).encode()
        pointer = self._lib.pfx_call(line)
        try:
            return json.loads(ctypes.string_at(pointer))
        finally:
            self._lib.pfx_free(pointer)
'''


def glue_files(ws: Workspace, main_rs: str) -> dict[str, str]:
    """Derive a cdylib from the generated dispatcher: same modules and `handle`, no stdin loop."""
    head = main_rs[: main_rs.index("fn main()")]
    serve = '''fn serve(line: &str) -> String {
    let reply = match pfjson::parse(line) {
        Ok(Value::Obj(req)) => {
            let unit = match req.get("unit") { Some(Value::Str(s)) => s.clone(), _ => String::new() };
            handle(&unit, &req.get("input").cloned().unwrap_or(Value::Null))
        }
        _ => obj("crash", Value::Str("bad request".into())),
    };
    let mut text = String::new();
    pfjson::dump(&reply, &mut text);
    text
}
'''
    lib = head.replace("use std::io::{BufRead, Write};\n", "") + serve + LIB.replace("//! Generated C ABI surface. Do not edit.\n", "")
    return {"rust/src/ffi_lib.rs": lib, "rust/pfx.h": HEADER, "py/pffi.py": BINDING}


def build_command() -> list[str]:
    return ["rustc", "--edition", "2021", "--crate-type", "cdylib", "-o", "bin/libpfx.so", "rust/src/ffi_lib.rs"]
