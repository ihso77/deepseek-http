"""سكربت محلي للتجربة بدون متصفح: python ask.py "مرحبا"""
from __future__ import annotations

import importlib.util
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "api"))
SPEC = importlib.util.spec_from_file_location("deepseek_chat", os.path.join(HERE, "api", "chat.py"))
module = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(module)


def main() -> int:
    if len(sys.argv) > 1:
        message = " ".join(sys.argv[1:])
    else:
        message = sys.stdin.read().strip()
    if not message:
        print("اكتب الرسالة: python ask.py \"مرحبا\"")
        return 1
    session_id = os.environ.get("DEEPSEEK_CHAT_SESSION", "") or None
    try:
        result = module.ask(message, session_id)
    except module.DeepSeekError as exc:
        print("خطأ:", exc)
        return 2
    print(result["answer"])
    print("\n[chatSessionId]", result["chatSessionId"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
