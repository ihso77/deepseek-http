"""Hi Local Agent — ينفّذ أوامر CMD على جهازك عبر 127.0.0.1 فقط.

التشغيل:
    python hi_agent.py --token hi_xxxxxxxx

- لا يستمع إلا على loopback (127.0.0.1) ويرفض أي عنوان آخر.
- الأوامر الآمنة (قراءة فقط) تُنفّذ تلقائياً.
- الأوامر الأخرى تتطلب confirm=true من الواجهة بعد موافقتك.
- كل أمر يُسجَّل في hi_agent_audit.log بدون كلمة المرور.
"""
from __future__ import annotations

import argparse
import ctypes
import hmac
import json
import locale
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):
    pass

VERSION = "1.0.0"
DEFAULT_PORT = 8767
DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 120.0
MAX_COMMAND = 2000
MAX_OUTPUT = 20000
AUDIT_PATH = Path(__file__).resolve().with_name("hi_agent_audit.log")

# النطاقات المسموح لها بالاتصال بالوكيل (CORS).
# أي نطاق *.vercel.app مسموح أيضاً (روابط النشر تتغير مع كل نشر)،
# والحماية الفعلية هي الرمز السري + الاستماع على loopback فقط.
ALLOWED_ORIGINS = {
    "https://deepseek-http-git-main-piohio309j-6255s-projects.vercel.app",
    "http://127.0.0.1:8765",
    "http://localhost:8765",
    "http://127.0.0.1:8766",
    "http://localhost:8766",
}

# أوامر قراءة فقط تُنفَّذ تلقائياً. أي شيء آخر يحتاج تأكيداً.
SAFE_EXACT = {
    "dir", "cls", "whoami", "hostname", "ver", "vol",
    "ipconfig", "ipconfig /all", "ipconfig /displaydns",
    "systeminfo", "tasklist", "driverquery", "arp -a", "route print",
    "netstat", "getmac", "cd",
    "git status", "git log", "git branch", "git branch -a",
    "git remote -v", "git rev-parse",
    "node --version", "node -v", "npm --version", "npm -v", "npm list",
    "python --version", "py --version", "pip --version", "pip list",
}

SAFE_PREFIXES = (
    "dir ", "echo ", "where ", "cd ",
)

DANGER_RE = re.compile(
    r"""(?ix)
    \b(
        format|diskpart|shutdown|restart|bcdedit|vssadmin|cipher|
        reg\s+(?:add|delete|import|load|restore|save|unload)|
        net\s+user|taskkill|sc\s+delete|
        del|erase|rmdir|rd|rm|mv|move|copy|ren|attrib|icacls|takeown|
        runas|schtasks|wmic|powershell|pwsh|bitsadmin|certutil|
        curl|wget|invoke-|start|call|cmd\s+/c|reg\s+add
    )\b
    """
)

_AGENT_CWD = os.getcwd()


def _oem_encoding() -> str:
    """ترميز مخرجات CMD على ويندوز (يدعم العربية cp720)."""
    if os.name == "nt":
        try:
            return "cp%d" % ctypes.windll.kernel32.GetOEMCP()
        except Exception:  # noqa: BLE001
            pass
    return locale.getpreferredencoding(False) or "utf-8"


def _decode(data) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    for encoding in (_oem_encoding(), "utf-8", "cp1256", "cp850", "cp437"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _cap(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_OUTPUT:
        return text, False
    return text[:MAX_OUTPUT] + "\n\n... [تم قص الإخراج عند %d حرف]" % MAX_OUTPUT, True


def is_safe(command: str) -> bool:
    """هل الأمر قراءة فقط؟ نمنع أي رموز تسمح بالتسلسل أو إعادة التوجيه."""
    text = command.strip()
    if not text or len(text) > MAX_COMMAND:
        return False
    if any(ch in text for ch in "&|<>;`$\n\r"):
        return False
    low = " ".join(text.lower().split())
    if low in SAFE_EXACT:
        return True
    return any(low.startswith(prefix) for prefix in SAFE_PREFIXES)


def is_dangerous(command: str) -> bool:
    return bool(DANGER_RE.search(command or ""))


def _audit(entry: dict) -> None:
    try:
        record = {"time": datetime.now().isoformat(timespec="seconds")}
        record.update(entry)
        with AUDIT_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _result(exit_code, stdout, stderr, duration, timed_out, cwd, truncated=False):
    return {
        "exit_code": int(exit_code),
        "stdout": stdout,
        "stderr": stderr,
        "duration": round(duration, 3),
        "timed_out": bool(timed_out),
        "cwd": cwd,
        "truncated": bool(truncated),
    }


def run_command(command: str, timeout: float) -> dict:
    """تنفيذ أمر عبر cmd.exe مع مهلة وحد إخراج."""
    global _AGENT_CWD

    text = command.strip()
    low = " ".join(text.lower().split())

    # cd مبني داخل الوكيل حتى يستمر تغيير المجلد بين الأوامر.
    if low == "cd" or low.startswith("cd "):
        target = text[2:].strip() if len(text) > 2 else ""
        if target.lower().startswith("/d "):
            target = target[3:].strip()
        target = target.strip('"')
        if not target:
            return _result(0, _AGENT_CWD + "\n", "", 0.0, False, _AGENT_CWD)
        new_dir = os.path.abspath(
            target if os.path.isabs(target) else os.path.join(_AGENT_CWD, target)
        )
        if not os.path.isdir(new_dir):
            return _result(1, "", "المجلد غير موجود: " + new_dir + "\n", 0.0, False, _AGENT_CWD)
        _AGENT_CWD = new_dir
        return _result(0, _AGENT_CWD + "\n", "", 0.0, False, _AGENT_CWD)

    env = os.environ.copy()
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["PYTHONIOENCODING"] = "utf-8"

    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    started = time.monotonic()
    try:
        process = subprocess.run(
            text,
            shell=True,
            cwd=_AGENT_CWD,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
            creationflags=flags,
        )
        duration = time.monotonic() - started
        stdout = _decode(process.stdout)
        stderr = _decode(process.stderr)
        exit_code = process.returncode
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        duration = time.monotonic() - started
        stdout = _decode(exc.stdout)
        stderr = _decode(exc.stderr)
        exit_code = -1
        timed_out = True
        note = "انتهت المهلة بعد %.0f ثانية." % timeout
        stderr = (stderr + "\n" if stderr else "") + note

    stdout, cut_out = _cap(stdout)
    stderr, cut_err = _cap(stderr)
    return _result(
        exit_code, stdout, stderr, duration, timed_out, _AGENT_CWD,
        truncated=cut_out or cut_err,
    )


class AgentHandler(BaseHTTPRequestHandler):
    server_version = "HiAgent/" + VERSION
    token = ""
    allowed_origins = set(ALLOWED_ORIGINS)
    timeout_default = DEFAULT_TIMEOUT

    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[agent] " + (fmt % args) + "\n")

    def _origin_ok(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if not origin:
            return True  # curl / أدوات محلية
        if origin in self.allowed_origins:
            return True
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        host = (parts.hostname or "").lower()
        if parts.scheme == "https" and (host == "vercel.app" or host.endswith(".vercel.app")):
            return True
        if parts.scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "::1"):
            return True
        return False

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin and self._origin_ok():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _token_from_request(self) -> str:
        header = self.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return self.headers.get("X-Hi-Agent", "").strip()

    def _authorized(self) -> bool:
        return bool(self.token) and hmac.compare_digest(self._token_from_request(), self.token)

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):  # noqa: N802
        if not self._origin_ok():
            self._send(403, {
                "error": "origin not allowed",
                "origin": self.headers.get("Origin", ""),
            })
            return
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-Hi-Agent, X-Hi-Confirm",
        )
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        if not self._origin_ok():
            self._send(403, {
                "error": "origin not allowed",
                "origin": self.headers.get("Origin", ""),
            })
            return
        if self.path.split("?", 1)[0] != "/status":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        self._send(200, {
            "ok": True,
            "agent": "hi-local",
            "version": VERSION,
            "device": socket.gethostname(),
            "platform": sys.platform,
            "cwd": _AGENT_CWD,
            "pid": os.getpid(),
        })

    def do_POST(self):  # noqa: N802
        if not self._origin_ok():
            self._send(403, {
                "error": "origin not allowed",
                "origin": self.headers.get("Origin", ""),
            })
            return
        if self.path.split("?", 1)[0] != "/exec":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 100000:
                raise ValueError("bad length")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(400, {"error": "JSON غير صالح"})
            return
        if not isinstance(body, dict):
            self._send(400, {"error": "الطلب يجب أن يكون كائناً JSON"})
            return

        command = str(body.get("command") or "").strip()
        if not command:
            self._send(400, {"error": "الأمر فارغ"})
            return
        if len(command) > MAX_COMMAND:
            self._send(400, {"error": "الأمر طويل جداً (الحد %d حرف)" % MAX_COMMAND})
            return

        safe = is_safe(command)
        danger = is_dangerous(command)
        confirm = bool(body.get("confirm"))

        if not safe and not confirm:
            _audit({"command": command, "needs_confirmation": True, "safe": False, "danger": danger})
            self._send(200, {
                "ok": False,
                "needs_confirmation": True,
                "safe": False,
                "danger": danger,
                "command": command,
                "message": "الأمر غير آمن. يحتاج تأكيداً من الواجهة.",
            })
            return

        try:
            timeout = float(body.get("timeout") or self.timeout_default)
        except (TypeError, ValueError):
            timeout = self.timeout_default
        timeout = max(1.0, min(timeout, MAX_TIMEOUT))

        result = run_command(command, timeout)
        result.update({
            "ok": True,
            "command": command,
            "safe": safe,
            "danger": danger,
            "device": socket.gethostname(),
            "timeout": timeout,
        })
        _audit({
            "command": command,
            "exit_code": result["exit_code"],
            "duration": result["duration"],
            "timed_out": result["timed_out"],
            "safe": safe,
            "danger": danger,
            "truncated": result["truncated"],
        })
        self._send(200, result)


def _new_token() -> str:
    return "hi_" + uuid.uuid4().hex + uuid.uuid4().hex[:16]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Hi Local Agent (127.0.0.1 only)")
    parser.add_argument("--token", default="", help="الرمز السري من إعدادات Agent بالموقع")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="المنفذ (افتراضي 8767)")
    parser.add_argument("--host", default="127.0.0.1", help="لا يُسمح إلا بـ loopback")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="مهلة الأمر بالثواني")
    parser.add_argument(
        "--origin", action="append", default=[],
        help="أصل إضافي مسموح (مثل https://your-app.vercel.app)",
    )
    args = parser.parse_args(argv)

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("لأمانك: الوكيل يعمل فقط على 127.0.0.1 ولا يمكن فتحه للإنترنت.")

    token = (args.token or "").strip()
    generated = False
    if not token:
        token = _new_token()
        generated = True
    if len(token) < 16:
        parser.error("الرمز قصير جداً — استخدم 16 حرفاً على الأقل.")

    origins = set(ALLOWED_ORIGINS)
    for origin in args.origin:
        origin = (origin or "").strip().rstrip("/")
        if origin:
            origins.add(origin)

    AgentHandler.token = token
    AgentHandler.allowed_origins = origins
    AgentHandler.timeout_default = max(1.0, min(float(args.timeout), MAX_TIMEOUT))

    try:
        server = ThreadingHTTPServer((args.host, args.port), AgentHandler)
    except OSError as exc:
        print("تعذّر بدء الوكيل على المنفذ %d: %s" % (args.port, exc))
        print("قد يكون المنفذ مستخدماً. جرّب: python hi_agent.py --port 8768 --token ...")
        return 1
    server.daemon_threads = True

    print("Hi Agent v%s" % VERSION)
    print("الجهاز : %s" % socket.gethostname())
    print("العنوان: http://%s:%d" % (args.host, args.port))
    if generated:
        print("الرمز   : %s" % token)
        print("انسخ الرمز أعلاه إلى إعدادات Agent في الموقع، أو أعد تشغيل الوكيل بـ --token.")
    else:
        print("الرمز   : (مضبوط عبر --token)")
    print("المجلد  : %s" % _AGENT_CWD)
    print()
    print("افتح الموقع، اضغط Agent، الصق العنوان والرمز، ثم اتصال.")
    print("Ctrl+C للإيقاف.")
    print()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nتم إيقاف الوكيل.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
