"""DeepSeek over plain HTTP — no browser, no Playwright.

Vercel serverless function: POST /api/chat
Body:  {"message": "نص الرسالة", "chatSessionId": "اختياري"}
Reply: {"answer": "الرد الكامل", "chatSessionId": "..."}

Auth:
  DEEPSEEK_USER_TOKEN  — value of localStorage.userToken from session.json
  DEEPSEEK_COOKIE      — optional Cookie header built from session.json cookies
If env vars are absent, session.json next to the project root is used (local dev).
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler

BASE = "https://chat.deepseek.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
SEC_CH_UA = '"Google Chrome";v="140", "Chromium";v="140", "Not_A Brand";v="24"'
ACCEPT_LANGUAGE = os.environ.get("DEEPSEEK_ACCEPT_LANGUAGE", "en-US,en;q=0.9")
CLIENT_LOCALE = os.environ.get("DEEPSEEK_CLIENT_LOCALE", "en_US")
CLIENT_VERSION = os.environ.get("DEEPSEEK_CLIENT_VERSION", "2.10.0")


def _tz_offset_minutes() -> int:
    try:
        offset = datetime.now().astimezone().utcoffset()
        return int(offset.total_seconds() // 60) if offset is not None else 0
    except Exception:  # noqa: BLE001
        return 0


TZ_OFFSET_MINUTES = int(os.environ.get("DEEPSEEK_TZ_OFFSET", _tz_offset_minutes()))
DEFAULT_MODEL = "deepseek_chat"
TIMEOUT = int(os.environ.get("DEEPSEEK_TIMEOUT", "55"))
COMPLETION_PATH = "/api/v0/chat/completion"
HUMAN_DELAY = os.environ.get("DEEPSEEK_HUMAN_DELAY", "1") != "0"
CHALLENGE_RETRIES = max(0, int(os.environ.get("DEEPSEEK_CHALLENGE_RETRIES", "2")))
CHALLENGE_WAIT = max(0.0, float(os.environ.get("DEEPSEEK_CHALLENGE_WAIT", "4")))
MIN_REQUEST_GAP = max(0.0, float(os.environ.get("DEEPSEEK_MIN_GAP", "2.5")))
TOTAL_BUDGET = max(10.0, float(os.environ.get("DEEPSEEK_TOTAL_BUDGET", "52")))

# تأخيرات قصيرة تحاكي زمن تفكير/تنقّل الإنسان بين الخطوات (بالثواني).
_PAUSES = {
    "warmup": (0.35, 1.10),
    "session": (0.20, 0.70),
    "pow": (0.10, 0.45),
}


class DeepSeekError(Exception):
    """User-facing error, never contains the token."""


class _ChallengeRequired(DeepSeekError):
    """Internal: DeepSeek طلب تحققاً بشرياً. يُعاد المحاولة تلقائياً ولا يظهر للمستخدم."""


CHALLENGE_CODES = {40303}
CHALLENGE_MARKERS = ("challenge_required", "hcaptcha", "captcha", "challenge required")


def _has_challenge_marker(*values) -> bool:
    """هل تحتوي أي قيمة على إشارة تحقق بشري؟"""
    for value in values:
        text = str(value or "").lower()
        if text and any(marker in text for marker in CHALLENGE_MARKERS):
            return True
    return False


def _is_challenge_payload(root) -> bool:
    """كشف رد التحقق البشري قبل تحويله لخطأ نهائي."""
    if not isinstance(root, dict):
        return False
    if root.get("code") in CHALLENGE_CODES or root.get("biz_code") in CHALLENGE_CODES:
        return True
    data = root.get("data") if isinstance(root.get("data"), dict) else {}
    return _has_challenge_marker(
        root.get("msg"),
        root.get("biz_msg"),
        data.get("biz_code"),
        data.get("biz_msg"),
        data.get("provider"),
        (data.get("biz_data") or {}).get("biz_msg")
        if isinstance(data.get("biz_data"), dict) else "",
    )


# ————————————————————— إعداد الجلسة —————————————————————
def _unwrap(value):
    if isinstance(value, dict) and isinstance(value.get("data"), dict):
        return value["data"]
    return value if isinstance(value, dict) else {}


def _load_session_file():
    """session.json (محلي) ثم session_default.json (النسخة المدمجة للنشر)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    raw = None
    for name in ("session.json", "session_default.json"):
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            break
        except (OSError, ValueError):
            continue
    if not isinstance(raw, dict):
        return "", ""

    local = _unwrap(raw.get("localStorage"))
    stored = local.get("userToken") or ""
    if isinstance(stored, str):
        try:
            parsed = json.loads(stored)
            if isinstance(parsed, dict):
                stored = parsed.get("value") or ""
        except ValueError:
            pass
    token = str(stored or "")

    cookies = raw.get("cookies") or []
    cookie = "; ".join(
        "%s=%s" % (c.get("name", ""), c.get("value", ""))
        for c in cookies if isinstance(c, dict) and c.get("name")
    )
    return token, cookie


def credentials():
    token = (os.environ.get("DEEPSEEK_USER_TOKEN") or "").strip()
    cookie = (os.environ.get("DEEPSEEK_COOKIE") or "").strip()
    if not token:
        token, file_cookie = _load_session_file()
        if not cookie:
            cookie = file_cookie
    if not token:
        raise DeepSeekError(
            "لم أجد الرمز: اضبط المتغير DEEPSEEK_USER_TOKEN أو ضع session.json في جذر المشروع."
        )
    return token, cookie


# ————————————————————— طلبات HTTP —————————————————————
def _short(exc) -> str:
    text = str(exc) or exc.__class__.__name__
    return text[:180]


def _human_pause(stage: str) -> None:
    """تأخير عشوائي صغير بين الخطوات لمحاكاة سلوك الإنسان."""
    if not HUMAN_DELAY:
        return
    lo, hi = _PAUSES.get(stage, (0.1, 0.3))
    time.sleep(random.uniform(lo, hi))


_session_cookies: dict[str, str] = {}
_warmed = False
_request_lock = threading.Lock()
_last_request_at = [0.0]


def _throttle() -> None:
    """فرض فاصل زمني بين الطلبات حتى لا تبدو كبوت سريع."""
    if MIN_REQUEST_GAP <= 0:
        return
    elapsed = time.monotonic() - _last_request_at[0]
    if elapsed < MIN_REQUEST_GAP:
        time.sleep(MIN_REQUEST_GAP - elapsed)
    _last_request_at[0] = time.monotonic()


def _client_headers() -> dict:
    """الترويسات التي يضيفها تطبيق DeepSeek نفسه لكل طلب (مطلوبة من الخادم)."""
    return {
        "x-client-bundle-id": "com.deepseek.chat",
        "x-client-platform": "web",
        "x-client-version": CLIENT_VERSION,
        "x-client-locale": CLIENT_LOCALE,
        "x-client-timezone-offset": str(TZ_OFFSET_MINUTES),
    }


def _browser_headers(nav=False, is_stream=False) -> dict:
    """ترويسات مطابقة لما يرسله متصفح Chrome عند فتح chat.deepseek.com."""
    if nav:
        return {
            **_client_headers(),
            "sec-ch-ua": SEC_CH_UA,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "Upgrade-Insecure-Requests": "1",
            "User-Agent": USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-User": "?1",
            "Referer": "https://www.google.com/",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": ACCEPT_LANGUAGE,
        }
    return {
        **_client_headers(),
        "sec-ch-ua": SEC_CH_UA,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "User-Agent": USER_AGENT,
        "Accept": "text/event-stream" if is_stream else "application/json, text/plain, */*",
        "Origin": BASE,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Referer": BASE + "/",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": ACCEPT_LANGUAGE,
    }


def _cookie_header(base: str) -> str:
    """دمج كوكيز الجلسة مع أي كوكيز جديدة من زيارة الصفحة."""
    jar = {}
    for chunk in (base or "").split(";"):
        if "=" in chunk:
            name, value = chunk.strip().split("=", 1)
            jar[name.strip()] = value.strip()
    jar.update(_session_cookies)
    return "; ".join("%s=%s" % item for item in jar.items())


def _read_body(resp) -> str:
    raw = resp.read()
    encoding = (resp.headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip":
        raw = gzip.decompress(raw)
    elif encoding == "deflate":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw.decode("utf-8", "replace")


def _request(path, payload=None, extra_headers=None, stream=False, auth=True, nav=False):
    token, cookie = credentials()
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = _browser_headers(nav=nav, is_stream=stream)
    if not nav and data is not None:
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + token
    full_cookie = _cookie_header(cookie)
    if full_cookie:
        headers["Cookie"] = full_cookie
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(
        BASE + path, data=data, headers=headers,
        method="POST" if data is not None else "GET",
    )
    _throttle()
    try:
        return urllib.request.urlopen(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        if exc.code == 429 or _has_challenge_marker(body):
            # حماية مؤقتة من DeepSeek: تُعالج بإعادة محاولة هادئة لا برسالة خطأ.
            raise _ChallengeRequired("http %s" % exc.code) from None
        if exc.code == 403:
            raise DeepSeekError(
                "DeepSeek رفض الطلب (403): غالباً عنوان IP الخاص بالاستضافة محجوب "
                "أو أن الجلسة منتهية — جرّب من جهازك أو استخدم مفتاح API الرسمي."
            ) from None
        if exc.code in (401, 302):
            raise DeepSeekError("الجلسة منتهية أو غير صالحة: حدّث session.json / الرمز.") from None
        raise DeepSeekError("فشل طلب DeepSeek برمز الحالة %s" % exc.code) from None
    except Exception as exc:  # noqa: BLE001
        raise DeepSeekError("تعذر الاتصال بـ DeepSeek: " + _short(exc)) from None


def _warm_up() -> None:
    """زيارة أولى لصفحة المحادثة كما يفعل المتصفح، مع التقاط كوكيز جديدة."""
    global _warmed
    if _warmed:
        return
    _warmed = True
    try:
        resp = _request("/", auth=False, nav=True)
        for line in resp.headers.get_all("Set-Cookie") or []:
            if "=" in line:
                name, value = line.split("=", 1)
                _session_cookies[name.strip()] = value.split(";", 1)[0].strip()
        resp.read()
    except Exception:  # noqa: BLE001 - الزيارة أفضل جهد ولا توقف الطلب
        pass
    _human_pause("warmup")


def _refresh_session_cookies() -> None:
    """زيارة جديدة للصفحة لجلب كوكيز حديثة بعد تحقق مؤقت."""
    global _warmed
    _warmed = False
    _session_cookies.clear()
    _warm_up()


def _json_body(resp) -> dict:
    raw = _read_body(resp)
    stripped = raw.lstrip()[:1]
    if stripped not in ("{", "["):
        hint = "html/waf" if "<" in raw[:200] else "unknown"
        raise DeepSeekError(
            "استجابة غير متوقعة من DeepSeek (%s) — قد تكون الجلسة منتهية أو IP محجوب." % hint
        )
    try:
        obj = json.loads(raw)
    except ValueError:
        raise DeepSeekError("استجابة غير متوقعة من DeepSeek (ليست JSON)") from None
    return obj if isinstance(obj, dict) else {}


def _biz(root: dict, operation: str) -> dict:
    """Unwrap data.biz_data and raise on code/biz_code errors."""
    if _is_challenge_payload(root):
        raise _ChallengeRequired("challenge in " + operation)
    code = root.get("code")
    if code is not None and code != 0:
        msg = str(root.get("msg") or "خطأ غير معروف")
        if _has_challenge_marker(msg):
            raise _ChallengeRequired("challenge in " + operation)
        if "token" in msg.lower() or "auth" in msg.lower() or code in (40002, 40003):
            raise DeepSeekError("الجلسة منتهية أو غير صالحة: حدّث session.json / الرمز.")
        raise DeepSeekError("DeepSeek (%s): %s" % (operation, msg[:160]))
    data = root.get("data") if isinstance(root.get("data"), dict) else root
    biz_code = data.get("biz_code")
    if biz_code is not None and biz_code != 0:
        msg = str(data.get("biz_msg") or "خطأ غير معروف")
        if biz_code in CHALLENGE_CODES or _has_challenge_marker(msg):
            raise _ChallengeRequired("challenge in " + operation)
        raise DeepSeekError("DeepSeek (%s): %s" % (operation, msg[:160]))
    biz = data.get("biz_data")
    return biz if isinstance(biz, dict) else data


def create_session() -> tuple[str, str]:
    obj = _json_body(_request("/api/v0/chat_session/create", {}))
    biz = _biz(obj, "create_session")
    session = biz.get("chat_session")
    if not isinstance(session, dict):
        raise DeepSeekError("لم أستلم معرّف محادثة من DeepSeek")
    session_id = session.get("id")
    if not session_id:
        raise DeepSeekError("لم أستلم معرّف محادثة من DeepSeek")
    model_type = str(session.get("model_type") or DEFAULT_MODEL)
    return str(session_id), model_type


def solve_challenge() -> dict:
    """Fetch and solve the PoW challenge required by /chat/completion."""
    obj = _json_body(_request("/api/v0/chat/create_pow_challenge", {
        "target_path": COMPLETION_PATH,
    }))
    biz = _biz(obj, "create_pow_challenge")
    chal = biz.get("challenge")
    if not isinstance(chal, dict):
        raise DeepSeekError("لم أستلم تحدي PoW من DeepSeek — حدّث الجلسة")
    if "expireAt" not in chal and "expire_at" in chal:
        chal["expireAt"] = chal["expire_at"]
    try:
        from pow_solver import solve
    except ImportError:
        try:
            from api.pow_solver import solve  # type: ignore[no-redef]
        except ImportError:
            raise DeepSeekError("مكتبة wasmtime غير مثبّتة — أضفها إلى requirements.txt") from None
    try:
        answer = solve(chal)
    except Exception as exc:  # noqa: BLE001
        raise DeepSeekError("تعذّر حل تحدي PoW: " + _short(exc)) from None

    header_value = json.dumps({
        "algorithm": chal.get("algorithm") or "DeepSeekHashV1",
        "challenge": chal.get("challenge"),
        "salt": chal.get("salt"),
        "answer": answer,
        "signature": chal.get("signature"),
        "target_path": COMPLETION_PATH,
    }, separators=(",", ":"))
    return {"X-DS-PoW-Response": base64.b64encode(header_value.encode("utf-8")).decode("ascii")}


# ————————————————————— تحليل SSE —————————————————————
def _sse_payload(event, data_lines):
    if not data_lines:
        return None
    payload = "\n".join(data_lines)
    if payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
    except ValueError:
        return None
    return (event, obj) if isinstance(obj, dict) else None


def _sse_events(resp):
    """Yield (event_name, data_dict) from an SSE response."""
    event = ""
    data_lines = []
    for line in _read_body(resp).split("\n"):
        text = line.rstrip("\r")
        if not text:
            item = _sse_payload(event, data_lines)
            if item:
                yield item
            event, data_lines = "", []
        elif text.startswith("event:"):
            event = text[6:].strip()
        elif text.startswith("data:"):
            data_lines.append(text[5:].strip())
    item = _sse_payload(event, data_lines)
    if item:
        yield item


CONTENT_PATH = re.compile(r"^response/fragments/(?:-1|0|[1-9]\d*)/content$")


def _answer_from_stream(resp) -> str:
    parts = []
    base = ""
    seen_error = ""
    for event, obj in _sse_events(resp):
        if _is_challenge_payload(obj):
            raise _ChallengeRequired("challenge in stream")
        if event in ("hint", "toast"):
            seen_error = str(obj.get("content") or "")
            if _has_challenge_marker(seen_error):
                raise _ChallengeRequired("challenge in stream")
        elif event == "close":
            break
        elif event != "delta":
            value = obj.get("v") if "v" in obj else obj.get("value")
            path = obj.get("p") or obj.get("path") or ""

            # أول مقطع يصل أحياناً داخل لقطة كاملة بدل أن يكون delta.
            if not base and isinstance(value, dict) and not path:
                response = value.get("response")
                if isinstance(response, dict):
                    fragments = response.get("fragments") or []
                    texts = [
                        str(f.get("content") or "")
                        for f in fragments
                        if isinstance(f, dict)
                        and f.get("type") in ("RESPONSE", None)
                        and isinstance(f.get("content"), str)
                    ]
                    base = "".join(texts)

            if isinstance(value, str) and (CONTENT_PATH.match(path) or not path):
                parts.append(value)

    tail = "".join(parts)
    if base:
        if not tail.startswith(base) and not base.endswith(tail):
            tail = base + tail
        elif base.endswith(tail) and len(tail) < len(base):
            tail = base
    answer = tail.strip()
    if not answer:
        if seen_error:
            raise DeepSeekError("DeepSeek: " + seen_error[:160])
        raise DeepSeekError("وصلت استجابة فارغة من DeepSeek — تأكد من صلاحية الجلسة")
    return answer


# ————————————————————— الطلب الرئيسي —————————————————————
def _completion(session_id: str, model_type: str, message: str) -> str:
    """إرسال رسالة واحدة بعد حل PoW، وإرجاع نص الإجابة."""
    pow_headers = solve_challenge()
    _human_pause("pow")
    payload = {
        "chat_session_id": session_id,
        "parent_message_id": None,
        "model_type": model_type,
        "prompt": message,
        "ref_file_ids": [],
        "thinking_enabled": False,
        "search_enabled": False,
        "source": None,
        "action": None,
        "preempt": False,
    }
    resp = _request(COMPLETION_PATH, payload, extra_headers=pow_headers, stream=True)
    content_type = resp.headers.get("content-type", "")
    if "json" in content_type and "event-stream" not in content_type:
        obj = _json_body(resp)
        biz = _biz(obj, "completion")
        answer = biz.get("answer") or biz.get("content") or ""
        if not answer:
            raise DeepSeekError("لم يحتوِ الرد على نص الإجابة")
        return str(answer).strip()
    return _answer_from_stream(resp)


def _run_once(message: str, chat_session_id: str) -> dict:
    """محاولة كاملة: زيارة أولى + جلسة + إجابة."""
    _warm_up()
    if chat_session_id:
        session_id = chat_session_id
        model_type = DEFAULT_MODEL
    else:
        _human_pause("session")
        session_id, model_type = create_session()
    answer = _completion(session_id, model_type, message)
    return {"answer": answer, "chatSessionId": session_id}


def ask(message: str, chat_session_id: str | None = None) -> dict:
    """تنفيذ الطلب مع تجنّب صامت للتحقق البشري وإعادة محاولة تلقائية."""
    message = (message or "").strip()
    if not message:
        raise DeepSeekError("الرسالة فارغة")

    session = str(chat_session_id or "")
    started = time.monotonic()
    attempts = CHALLENGE_RETRIES + 1

    with _request_lock:
        for attempt in range(attempts):
            if attempt:
                wait = CHALLENGE_WAIT + random.uniform(0.8, 2.4) * attempt
                left = TOTAL_BUDGET - (time.monotonic() - started)
                # لا ننتظر إن كان الوقت المتبقي لا يكفي لمحاولة جديدة.
                if left <= wait + 8:
                    break
                time.sleep(wait)
                _refresh_session_cookies()
                # المحاولة الأخيرة تبدأ محادثة جديدة تماماً لتفادي جلسة موسومة.
                session = "" if attempt >= 2 else str(chat_session_id or "")
            try:
                return _run_once(message, session)
            except _ChallengeRequired:
                # تحقق مؤقت: نهدأ، نجدّد الكوكيز، ونحاول مرة أخرى دون إظهار شيء.
                continue

    raise DeepSeekError(
        "الخدمة مشغولة لحظياً بسبب حماية مؤقتة من DeepSeek. "
        "أعد إرسال رسالتك بعد ثوانٍ قليلة."
    )


# ————————————————————— Vercel handler —————————————————————
def _send_json(handler_obj, status: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler_obj.send_response(status)
    handler_obj.send_header("Content-Type", "application/json; charset=utf-8")
    handler_obj.send_header("Access-Control-Allow-Origin", "*")
    handler_obj.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler_obj.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
    handler_obj.send_header("Content-Length", str(len(body)))
    handler_obj.end_headers()
    handler_obj.wfile.write(body)


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        _send_json(self, 200, {
            "usage": "POST /api/chat with JSON {'message': '...', 'chatSessionId': 'optional'}",
        })

    def do_POST(self):  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise DeepSeekError("الطلب يجب أن يكون كائناً JSON")
            result = ask(
                body.get("message") or body.get("text") or "",
                body.get("chatSessionId") or "",
            )
            _send_json(self, 200, result)
        except DeepSeekError as exc:
            _send_json(self, 400, {"error": str(exc)})
        except ValueError:
            _send_json(self, 400, {"error": "JSON غير صالح في الطلب"})
        except Exception as exc:  # noqa: BLE001
            _send_json(self, 500, {"error": "خطأ غير متوقع: " + _short(exc)})

    def log_message(self, fmt, *args):  # noqa: A003
        pass
