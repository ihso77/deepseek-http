"""PoW solver for DeepSeek's DeepSeekHashV1 challenge.

Uses the exact WASM module shipped by chat.deepseek.com via wasmtime,
so the answer matches the browser bit-for-bit.
"""
from __future__ import annotations

import ctypes
import os
import struct

WASM_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deepseek_pow.wasm")

_engine = None
_module = None


def _get_module():
    global _engine, _module
    if _module is None:
        from wasmtime import Engine, Module

        _engine = Engine()
        _module = Module.from_file(_engine, WASM_PATH)
    return _engine, _module


def solve(challenge: dict) -> int:
    """Solve a DeepSeek PoW challenge, returning the numeric answer."""
    from wasmtime import Instance, Store

    algorithm = challenge.get("algorithm") or ""
    if algorithm != "DeepSeekHashV1":
        raise ValueError("Unsupported PoW algorithm: " + algorithm)

    challenge_str = str(challenge["challenge"])
    salt = str(challenge.get("salt") or "")
    expire_at = challenge.get("expireAt")
    if expire_at is None:
        expire_at = challenge.get("expire_at")
    difficulty = float(challenge.get("difficulty") or 0)

    engine, module = _get_module()
    store = Store(engine)
    inst = Instance(store, module, [])
    ex = inst.exports(store)
    mem = ex["memory"]
    malloc = ex["__wbindgen_export_0"]
    sp = ex["__wbindgen_add_to_stack_pointer"]
    solver = ex["wasm_solve"]

    def put(text: str) -> int:
        raw = text.encode("utf-8")
        p = malloc(store, len(raw), 1)
        mem.write(store, raw, p)
        return p

    cp = put(challenge_str)
    prefix = f"{salt}_{int(expire_at)}_"
    pp = put(prefix)
    ret = sp(store, -32)
    solver(store, ret, cp, len(challenge_str), pp, len(prefix), difficulty)

    base = ctypes.cast(mem.data_ptr(store), ctypes.c_void_p).value
    status = struct.unpack_from("<i", ctypes.string_at(base + ret, 8))[0]
    answer = struct.unpack_from("<d", ctypes.string_at(base + ret + 8, 8))[0]
    if status != 1:
        raise ValueError("PoW solver failed (status %s)" % status)
    return int(answer)


# Vercel يعامل كل ملف .py داخل api/ كدالة، ويشترط وجود handler.
# هذه الدالة مساعدة فقط وليست نقطة نهاية مقصودة.
from http.server import BaseHTTPRequestHandler  # noqa: E402


class handler(BaseHTTPRequestHandler):  # noqa: N801
    def do_GET(self):  # noqa: N802
        self.send_response(404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":"helper module only"}')

    def log_message(self, fmt, *args):  # noqa: A003
        pass

