"""FFI_PYO3_CBINDGEN_GLUE: a C ABI export for the Rust units, its C header and a Python ctypes binding.

PyO3 itself is not used: the binding is plain C ABI so it builds offline with no crates. An exported archive
carries no binaries, so the workspace also holds the one command that builds the library the binding loads.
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
    let text = if request.is_null() { Ok("") } else { CStr::from_ptr(request).to_str() };
    // A request that is not UTF-8 is refused, never patched up.
    let reply = match text { Ok(text) => serve(text), Err(_) => r#"{"err":"E_SCHEMA","id":0}"#.to_string() };
    CString::new(reply).map(CString::into_raw).unwrap_or(std::ptr::null_mut())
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
import os


class RustLibrary:
    def __init__(self, path):
        if not os.path.isfile(path):
            raise FileNotFoundError("bin/libpfx.so is not built yet. In the workspace directory, run: __BUILD__")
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


def build_command() -> list[str]:
    return ["rustc", "--edition", "2021", "--crate-type", "cdylib", "-o", "bin/libpfx.so", "rust/src/ffi_lib.rs"]


# The same build as one shell line, relative to the workspace directory.
SHELL_BUILD = "mkdir -p bin && " + " ".join(build_command())

MAKEFILE = f"""# Generated. Do not edit. Builds the C ABI library that py/pffi.py loads.
.PHONY: bin/libpfx.so

bin/libpfx.so:
\tmkdir -p bin
\t{" ".join(build_command())}
"""

BUILD_NOTES = f"""# Build

Generated. Do not edit. The Python binding loads a C ABI library compiled from the Rust units. The library is not
shipped: build it once, from this directory, with `rustc` and nothing else:

```sh
{SHELL_BUILD}
```

`make` runs the same two steps. `python3 py/dispatch.py` then answers one JSON request per input line, such as
`{{"id": 1, "unit": "NAME", "input": {{}}}}`.
"""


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
    return {"rust/src/ffi_lib.rs": lib, "rust/pfx.h": HEADER, "py/pffi.py": BINDING.replace("__BUILD__", SHELL_BUILD),
            "Makefile": MAKEFILE, "BUILD.md": BUILD_NOTES}
