"""WSGI entrypoint for Vercel's Python runtime.

Vercel detects ``api/app.py`` and routes every request to this single app:

  GET  /            -> index.html (the chat UI)
  GET  /agent.html   -> agent.html (the advanced agent UI)
  POST /api/chat    -> {"answer": "...", "chatSessionId": "..."}
  GET  /api/chat    -> usage text

The actual DeepSeek HTTP logic lives in ``api/chat.py``.
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from chat import DeepSeekError, ask  # noqa: E402

INDEX_PATH = os.path.join(ROOT, "index.html")
AGENT_PATH = os.path.join(ROOT, "agent.html")


def _send(start_response, status: int, body: bytes, content_type: str):
    start_response(
        "%d %s" % (status, "OK" if status == 200 else "Error"),
        [
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
            ("Access-Control-Allow-Origin", "*"),
            ("Access-Control-Allow-Headers", "Content-Type"),
            ("Access-Control-Allow-Methods", "POST, GET, OPTIONS"),
        ],
    )
    return [body]


def _json(start_response, status: int, payload: dict):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _send(start_response, status, body, "application/json; charset=utf-8")


def app(environ, start_response):
    method = (environ.get("REQUEST_METHOD") or "GET").upper()
    path = environ.get("PATH_INFO") or "/"

    if method == "OPTIONS":
        return _send(start_response, 200, b"", "text/plain; charset=utf-8")

    if method == "GET" and path in ("/", "/index.html"):
        try:
            with open(INDEX_PATH, "rb") as fh:
                body = fh.read()
        except OSError:
            return _json(start_response, 500, {"error": "index.html غير موجود"})
        return _send(start_response, 200, body, "text/html; charset=utf-8")

    if method == "GET" and path == "/agent.html":
        try:
            with open(AGENT_PATH, "rb") as fh:
                body = fh.read()
        except OSError:
            return _json(start_response, 500, {"error": "agent.html غير موجود"})
        return _send(start_response, 200, body, "text/html; charset=utf-8")

    if path.rstrip("/") == "/api/chat":
        if method == "GET":
            return _json(start_response, 200, {
                "usage": "POST /api/chat with JSON {'message': '...', 'chatSessionId': 'optional'}"
            })
        if method != "POST":
            return _json(start_response, 405, {"error": "استخدم POST فقط"})
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
            raw = environ["wsgi.input"].read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                return _json(start_response, 400, {"error": "JSON غير صالح في الطلب"})
            result = ask(
                str(body.get("message") or ""),
                body.get("chatSessionId") or "",
            )
            return _json(start_response, 200, result)
        except DeepSeekError as exc:
            return _json(start_response, 400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            message = str(exc) or exc.__class__.__name__
            return _json(start_response, 500, {"error": "خطأ غير متوقع: " + message[:180]})

    return _json(start_response, 404, {"error": "المسار غير موجود"})
