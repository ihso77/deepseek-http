"""عارض DeepSeek — نافذة سطح مكتب تعرض chat.deepseek.com في قسم «العرض».

• جلسة محفوظة تُطبَّق تلقائياً (كوكيز + localStorage) قبل فتح الصفحة.
• متصفح مخفي (headless) لا يظهر للمستخدم، والصفحة تُلتقط كصورة داخل النافذة.
• قسم «الرسالة» يتحكم بالصفحة الحقيقية: ينقر حقل Message DeepSeek، يلصق النص، يضغط Enter.
• ينتظر اكتمال الإجابة ثم يستخرج نصها كاملاً ويعرضه في قسم «الرد» مع زر نسخ.
• ثيم داكن مخصّص بالكامل مع شريط عنوان مرسوم يدوياً.
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, ttk

from PIL import Image, ImageTk

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_OK = True
except Exception:  # noqa: BLE001
    sync_playwright = None  # type: ignore[assignment]
    PLAYWRIGHT_OK = False

# ————————————————————— إعدادات —————————————————————
URL = "https://chat.deepseek.com/"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL = os.environ.get("LOCALAPPDATA") or os.path.join(os.environ.get("TEMP"), "deepseek_viewer")
DATA_DIR = os.path.join(LOCAL, "deepseek-viewer")
PROFILE_DIR = os.path.join(DATA_DIR, "profile-pw")
SHOT_PATH = os.path.join(DATA_DIR, "page.png")
SESSION_PATH = os.path.join(APP_DIR, "session.json")

VIEW_WIDTH = 660
VIEW_HEIGHT = 440
WINDOW_W = 960
WINDOW_H_FULL = 920
WINDOW_H_COMPACT = 470
VIEW_VISIBLE = False
CAPTURE_W = 613
CAPTURE_H = 376

# ————————————————————— الألوان (داكن) —————————————————————
BG = "#0b0e14"
SURFACE = "#141a23"
SURFACE_2 = "#1c2533"
SURFACE_3 = "#232f40"
BORDER = "#243040"
TEXT = "#e8edf7"
MUTED = "#93a0b5"
SUBTLE = "#a5b1c4"
ACCENT = "#4d6bfe"
ACCENT_HOVER = "#6480ff"
OK = "#4ade80"
ERROR = "#f87171"
WARN = "#fbbf24"
CANVAS_BG = "#0d1117"
SCROLL_THUMB = "#2c3646"
SCROLL_THUMB_HOVER = "#3d4b60"
FONT = "Segoe UI"

PLACEHOLDER = "اكتب رسالتك هنا…"
REPLY_PLACEHOLDER = "سيظهر الرد الكامل هنا بعد اكتماله."
LOGIN_RE = re.compile(r"^(log ?in|sign ?in|تسجيل الدخول)$", re.IGNORECASE)
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")

HUMAN_CHECK_JS = r"""
() => {
  const t = (document.body && document.body.innerText || '').slice(-4000);
  return /verify\s+you(?:'re|\s+are)?\s+human|human\s+verification|التحقق\s+من\s+أنك\s+إنسان|يرجى\s+التحقق/i.test(t);
}
"""

ANSWER_TIMEOUT = 300.0
ANSWER_STABLE = 4.0
ANSWER_TICK = 4.0

MAX_KEY_JS = """
() => {
  let max = -1;
  for (const el of document.querySelectorAll('[data-virtual-list-item-key]')) {
    const n = Number(el.dataset.virtualListItemKey);
    if (!Number.isNaN(n) && n > max) max = n;
  }
  return max;
}
"""

LAST_ANSWER_JS = """
() => {
  const all = document.querySelectorAll('.ds-assistant-message-main-content');
  if (!all.length) return '';
  return all[all.length - 1].innerText || '';
}
"""

ANSWER_JS = """
(args) => {
  const base = args && typeof args.base === 'number' ? args.base : -1;
  const prev = (args && args.prev) || '';
  const items = [...document.querySelectorAll('[data-virtual-list-item-key]')];
  let best = null;
  let bestKey = -1;
  for (const el of items) {
    const n = Number(el.dataset.virtualListItemKey);
    if (Number.isNaN(n) || n <= base || n < bestKey) continue;
    const md = el.querySelector('.ds-assistant-message-main-content');
    if (!md) continue;
    best = md;
    bestKey = n;
  }
  if (best) return best.innerText || '';
  const all = [...document.querySelectorAll('.ds-assistant-message-main-content')];
  if (!all.length) return null;
  const text = all[all.length - 1].innerText || '';
  if (!text.trim()) return null;
  if (prev && text.trim() === prev) return null;
  return text;
}
"""

COLOR_MAP = {
    "ok": OK,
    "error": ERROR,
    "warn": WARN,
    "accent": ACCENT,
    "muted": MUTED,
}


def _report_callback(exc_type, value, tb) -> None:
    try:
        with open(os.path.join(DATA_DIR, "app.log"), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] CALLBACK\n"))
            fh.write("".join(traceback.format_exception(exc_type, value, tb)))
    except Exception:  # noqa: BLE001
        pass


def _log_exception(exc: BaseException) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(os.path.join(DATA_DIR, "app.log"), "a", encoding="utf-8") as fh:
            fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + repr(exc) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _short(exc: BaseException) -> str:
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    first = lines[0] if lines else exc.__class__.__name__
    return first[:220]


def _payload(value):
    if isinstance(value, dict) and isinstance(value.get("data"), dict):
        return value["data"]
    return value if isinstance(value, dict) else {}


def load_session() -> dict | None:
    if not os.path.isfile(SESSION_PATH):
        return None
    try:
        with open(SESSION_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    cookies = raw.get("cookies") or []
    local = _payload(raw.get("localStorage"))
    sess = _payload(raw.get("sessionStorage"))
    if not cookies and not local and not sess:
        return None
    return {"cookies": cookies, "localStorage": local, "sessionStorage": sess}


# ————————————————————— عناصر الواجهة —————————————————————
class PillButton(tk.Canvas):
    """زر بشكل حبة دواء مرسوم بالكامل."""

    def __init__(self, master, text, command, primary=False, width=None, height=32,
                 font=None, parent_bg=BG):
        self.text = text
        self.command = command
        self.primary = primary
        self.enabled = True
        self._hover = False
        self._font = font or (FONT, 9, "bold")
        measure = tkfont.Font(font=self._font)
        w = width or max(84, measure.measure(text) + 40)
        super().__init__(master, width=w, height=height, bg=parent_bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._btn_w = w
        self._btn_h = height
        self._parent_bg = parent_bg
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self._draw()

    def _fill(self):
        if not self.enabled:
            return SURFACE_2
        if self.primary:
            return ACCENT_HOVER if self._hover else ACCENT
        return SURFACE_3 if self._hover else SURFACE_2

    def _draw(self):
        self.delete("all")
        w, h = self._btn_w, self._btn_h
        fill = self._fill()
        r = h / 2
        self.create_oval(0, 0, h, h, fill=fill, outline="")
        self.create_oval(w - h, 0, w, h, fill=fill, outline="")
        self.create_rectangle(r, 0, w - r, h, fill=fill, outline="")
        if not self.enabled:
            fg = MUTED
        elif self.primary:
            fg = "#ffffff"
        else:
            fg = TEXT
        self.create_text(w / 2, h / 2, text=self.text, fill=fg, font=self._font)

    def _on_enter(self, _event):
        if self.enabled:
            self._hover = True
            self._draw()

    def _on_leave(self, _event):
        self._hover = False
        self._draw()

    def _on_click(self, _event):
        if self.enabled and self.command:
            self.command()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self._hover = False
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()

    def set_text(self, text: str) -> None:
        self.text = text
        self._draw()


class WinButton(tk.Canvas):
    """زر تصغير/تكبير/إغلاق داخل شريط العنوان المخصّص."""

    def __init__(self, master, kind: str, command):
        super().__init__(master, width=36, height=30, bg=BG,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.kind = kind
        self.command = command
        self._hover = False
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Button-1>", lambda _e: command())
        self._draw()

    def _enter(self, _event):
        self._hover = True
        self._draw()

    def _leave(self, _event):
        self._hover = False
        self._draw()

    def _draw(self):
        self.delete("all")
        if self._hover:
            fill = "#e81123" if self.kind == "close" else SURFACE_2
            self.create_rectangle(0, 0, 36, 30, fill=fill, outline="")
        color = "#ffffff" if (self._hover and self.kind == "close") else TEXT
        if self.kind == "min":
            self.create_line(11, 16, 25, 16, fill=color, width=1.4)
        elif self.kind == "max":
            self.create_rectangle(11, 9, 25, 21, outline=color, width=1.3)
        else:
            self.create_line(12, 10, 24, 22, fill=color, width=1.5)
            self.create_line(12, 22, 24, 10, fill=color, width=1.5)


class Badge(tk.Canvas):
    """شارة حالة صغيرة (حبة) في الشريط العلوي."""

    def __init__(self, master, text: str = "", color: str = MUTED):
        super().__init__(master, width=150, height=28, bg=BG,
                         highlightthickness=0, bd=0)
        self._text = text
        self._color = color
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def set(self, text: str, color: str = MUTED) -> None:
        self._text = text
        self._color = color
        self._draw()

    def _draw(self):
        self.delete("all")
        w = self.winfo_width() or 150
        h = self.winfo_height() or 28
        r = h / 2
        fill = SURFACE_2
        self.create_oval(0, 0, h, h, fill=fill, outline="")
        self.create_oval(w - h, 0, w, h, fill=fill, outline="")
        self.create_rectangle(r, 0, w - r, h, fill=fill, outline="")
        self.create_text(13, h / 2, text=self._text, fill=self._color,
                         anchor="w", font=(FONT, 9, "bold"))


# ————————————————————— محرّك المتصفح —————————————————————
class BrowserAgent(threading.Thread):
    """يملك متصفح Playwright في خيط مستقل ويستقبل الأوامر عبر طابور."""

    def __init__(self, events: queue.Queue, width: int, height: int) -> None:
        super().__init__(daemon=True, name="browser-agent")
        self.events = events
        self.width = max(420, int(width))
        self.height = max(240, int(height))
        self.session = load_session() or {}
        self.cmds: "queue.Queue[tuple]" = queue.Queue()
        self.closed = threading.Event()
        self.stop_event = threading.Event()
        self._pw = None
        self._ctx = None
        self._page = None

    # ————— واجهة الأوامر —————
    def capture(self) -> None:
        self.cmds.put(("capture", None))

    def send(self, text: str) -> None:
        self.cmds.put(("send", text))

    def shutdown(self) -> None:
        self.stop_event.set()
        self.cmds.put(("shutdown", None))

    # ————— أدوات داخلية —————
    def _emit(self, *event) -> None:
        self.events.put(event)

    def _status(self, text: str, color: str = "muted") -> None:
        self._emit("status", text, color)

    def _snap(self) -> str:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = SHOT_PATH + ".tmp.png"
        self._page.screenshot(path=tmp, full_page=False, animations="disabled", timeout=30000)
        if not os.path.exists(tmp) or os.path.getsize(tmp) < 3000:
            raise RuntimeError("الصورة الناتجة فارغة")
        os.replace(tmp, SHOT_PATH)
        return SHOT_PATH

    def _apply_cookies(self) -> None:
        cookies = self.session.get("cookies") or []
        clean = []
        for c in cookies:
            if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
                continue
            item = {
                "name": c["name"],
                "value": c["value"],
                "path": c.get("path") or "/",
                "secure": bool(c.get("secure")),
                "httpOnly": bool(c.get("httpOnly")),
            }
            if c.get("domain"):
                item["domain"] = c["domain"]
            else:
                item["url"] = "https://chat.deepseek.com/"
            exp = c.get("expires") or c.get("expirationDate")
            if exp:
                try:
                    item["expires"] = float(exp)
                except (TypeError, ValueError):
                    pass
            same_site = c.get("sameSite")
            if same_site in ("Strict", "Lax", "None"):
                item["sameSite"] = same_site
            clean.append(item)
        if clean:
            try:
                self._ctx.add_cookies(clean)
            except Exception as exc:  # noqa: BLE001
                _log_exception(exc)

    def _apply_storage(self) -> None:
        local = self.session.get("localStorage") or {}
        sess = self.session.get("sessionStorage") or {}
        if not local and not sess:
            return
        script = """
        (() => {
          try {
            if (!location.hostname.endsWith('deepseek.com')) return;
            const local = %s;
            const sess = %s;
            for (const [k, v] of Object.entries(local)) localStorage.setItem(k, v);
            for (const [k, v] of Object.entries(sess)) sessionStorage.setItem(k, v);
          } catch (e) {}
        })();
        """ % (json.dumps(local, ensure_ascii=False), json.dumps(sess, ensure_ascii=False))
        try:
            self._ctx.add_init_script(script)
        except Exception as exc:  # noqa: BLE001
            _log_exception(exc)

    def _launch(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        if self._pw is None:
            self._pw = sync_playwright().start()
        kwargs = dict(
            headless=True,
            viewport={"width": self.width, "height": self.height},
            device_scale_factor=1,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--hide-scrollbars",
                "--disable-features=Translate,MediaRouter",
            ],
        )
        temp_profile = os.path.join(DATA_DIR, "profile-run-%d" % os.getpid())
        attempts = [
            (PROFILE_DIR, "chrome"),
            (PROFILE_DIR, "msedge"),
            (temp_profile, "chrome"),
            (temp_profile, "msedge"),
        ]
        last = None
        for profile, channel in attempts:
            try:
                return self._pw.chromium.launch_persistent_context(
                    profile, channel=channel, **kwargs
                )
            except Exception as exc:  # noqa: BLE001
                last = exc
                continue
        raise RuntimeError("تعذر تشغيل المتصفح: " + _short(last or RuntimeError("غير معروف")))

    def _load(self, page) -> bool:
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        ok = True
        try:
            page.wait_for_selector("textarea", timeout=45000)
        except Exception:  # noqa: BLE001
            ok = False
        try:
            page.wait_for_timeout(900)
        except Exception:  # noqa: BLE001
            pass
        return ok

    def _human_check(self) -> bool:
        page = self._page
        if page is None or page.is_closed():
            return False
        try:
            return bool(page.evaluate(HUMAN_CHECK_JS))
        except Exception:  # noqa: BLE001
            return False

    def _info(self) -> dict:
        local = self.session.get("localStorage") or {}
        sess = self.session.get("sessionStorage") or {}
        expired = False
        try:
            if self._page is not None and not self._page.is_closed():
                expired = self._page.get_by_role("button", name=LOGIN_RE).count() > 0
        except Exception:  # noqa: BLE001
            expired = False
        return {
            "cookies": len(self.session.get("cookies") or []),
            "keys": len(local) + len(sess),
            "expired": expired,
            "blocked": self._human_check(),
        }

    def _ensure_browser(self) -> None:
        if self._page is not None:
            try:
                if not self._page.is_closed():
                    return
            except Exception:  # noqa: BLE001
                pass
        self._close_browser()
        if not PLAYWRIGHT_OK:
            raise RuntimeError("مكتبة Playwright غير مثبتة — نفّذ: pip install playwright")
        try:
            self._ctx = self._launch()
            self._apply_cookies()
            self._apply_storage()
            page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            self._page = page
            self._load(page)
        except Exception:
            self._close_browser()
            raise

    def _close_browser(self) -> None:
        try:
            if self._ctx is not None:
                self._ctx.close()
        except Exception:  # noqa: BLE001
            pass
        self._ctx = None
        self._page = None

    def _max_key(self) -> int:
        page = self._page
        if page is None or page.is_closed():
            return 10 ** 9
        try:
            value = page.evaluate(MAX_KEY_JS)
        except Exception:  # noqa: BLE001
            return 10 ** 9
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 10 ** 9
        return int(value)

    def _last_answer(self) -> str:
        page = self._page
        if page is None or page.is_closed():
            return ""
        try:
            value = page.evaluate(LAST_ANSWER_JS)
        except Exception:  # noqa: BLE001
            return ""
        return value.strip() if isinstance(value, str) else ""

    def _answer_text(self, base: int, prev: str) -> str | None:
        page = self._page
        if page is None or page.is_closed():
            return None
        try:
            value = page.evaluate(ANSWER_JS, {"base": base, "prev": prev})
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(value, str):
            return None
        value = value.strip()
        return value or None

    def _wait_answer(self, base: int, prev: str) -> tuple[str | None, bool, bool]:
        """ينتظر ظهور الرد ثم ثبات نصه، ويعيد (النص، هل اكتمل، طلب تحقق)."""
        deadline = time.monotonic() + ANSWER_TIMEOUT
        last: str | None = None
        stable_since = 0.0
        last_shot = time.monotonic()
        while time.monotonic() < deadline:
            if self.stop_event.is_set():
                return None, False, False
            page = self._page
            if page is None or page.is_closed():
                return None, False, False
            if self._human_check():
                return None, False, True
            text = self._answer_text(base, prev)
            now = time.monotonic()
            if text:
                if text != last:
                    last = text
                    stable_since = now
                elif stable_since and now - stable_since >= ANSWER_STABLE:
                    return last, True, False
            if now - last_shot >= ANSWER_TICK:
                last_shot = now
                try:
                    self._emit("image", self._snap(), self._info())
                except Exception as exc:  # noqa: BLE001
                    _log_exception(exc)
            time.sleep(0.6)
        return last, False, False

    def _send(self, text: str) -> None:
        self._status("جارٍ النقر على حقل Message DeepSeek ولصق النص…", "accent")
        page = self._page
        if self._human_check():
            self._emit("image", self._snap(), self._info())
            self._emit("reply_failed", "الموقع يطلب تحققاً من أنك إنسان — حاول لاحقاً.")
            return
        base = self._max_key()
        prev = self._last_answer()
        box = page.locator("textarea:visible").first
        box.click(timeout=20000)
        page.wait_for_timeout(250)
        page.keyboard.insert_text(text)
        page.wait_for_timeout(300)
        page.keyboard.press("Enter")
        page.wait_for_timeout(700)
        remaining = ""
        try:
            remaining = box.input_value() or ""
        except Exception:  # noqa: BLE001
            remaining = ""

        if remaining.strip():
            self._status("لم يتم الإرسال — تأكد من إعدادات الإرسال في الموقع", "warn")
            try:
                path = self._snap()
                self._emit("image", path, self._info())
            except Exception:  # noqa: BLE001
                pass
            self._emit("reply_failed", "لم يتم الإرسال — حقل الرسالة ما زال يحتوي النص.")
            return

        self._status("تم الإرسال — بانتظار اكتمال الرد…", "ok")
        page.wait_for_timeout(1200)
        path = self._snap()
        self._emit("sent", path, self._info())

        answer, complete, blocked = self._wait_answer(base, prev)
        if self.stop_event.is_set():
            return

        path = self._snap()
        self._emit("image", path, self._info())
        if blocked:
            self._emit(
                "reply_failed",
                "الموقع يطلب تحققاً من أنك إنسان (Human verification) — حاول لاحقاً.",
            )
            return
        if not answer:
            self._emit("reply_failed", "لم يصل أي رد من الموقع خلال المدة المتوقعة — حاول مرة أخرى.")
            return
        if not complete:
            self._emit(
                "reply",
                answer + "\n\n(ملاحظة: انتهت مدة الانتظار قبل التأكد من اكتمال الرد.)",
                self._info(),
            )
            self._status("انتهت مدة الانتظار — قد يكون الرد غير مكتمل.", "warn")
            return
        self._emit("reply", answer, self._info())
        self._status("اكتمل الرد.", "ok")

    # ————— الحلقة الرئيسية —————
    def run(self) -> None:
        try:
            self._status("جارٍ تجهيز المتصفح وفتح الصفحة…", "muted")
            try:
                self._ensure_browser()
                path = self._snap()
                self._emit("image", path, self._info())
                self._status("جاهز — اكتب رسالتك ثم اضغط «إرسال»", "ok")
            except Exception as exc:  # noqa: BLE001
                _log_exception(exc)
                self._emit("error", "تعذر تجهيز العرض: " + _short(exc))

            while True:
                try:
                    kind, arg = self.cmds.get(timeout=0.25)
                except queue.Empty:
                    continue
                if kind == "shutdown":
                    break
                try:
                    if kind == "capture":
                        self._status("جارٍ تحديث العرض…", "muted")
                        self._ensure_browser()
                        self._status("جارٍ إعادة تحميل الصفحة…", "muted")
                        try:
                            self._page.reload(wait_until="domcontentloaded", timeout=60000)
                        except Exception:  # noqa: BLE001
                            self._load(self._page)
                        try:
                            self._page.wait_for_selector("textarea", timeout=20000)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            self._page.wait_for_timeout(700)
                        except Exception:  # noqa: BLE001
                            pass
                        path = self._snap()
                        self._emit("image", path, self._info())
                        self._status("تم تحديث العرض", "ok")
                    elif kind == "send":
                        if arg:
                            self._ensure_browser()
                            self._send(str(arg))
                except Exception as exc:  # noqa: BLE001
                    _log_exception(exc)
                    self._close_browser()
                    self._emit("error", "تعذر تنفيذ الطلب: " + _short(exc))
        finally:
            self._close_browser()
            try:
                if self._pw is not None:
                    self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None
            self.closed.set()


# ————————————————————— التطبيق —————————————————————
class DeepSeekViewer:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.agent: BrowserAgent | None = None
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.image: Image.Image | None = None
        self.photo: ImageTk.PhotoImage | None = None
        self.image_path: str | None = None
        self.rendered_width = 0
        self.resize_job = None
        self.refreshing = False
        self.send_busy = False
        self.view_visible = VIEW_VISIBLE
        self.view_card: tk.Frame | None = None
        self.view_btn: PillButton | None = None
        self.hwnd: int | None = None
        self._drag_origin = None

        self._setup_style()
        self._build()
        self.root.update_idletasks()
        self._strip_caption()
        self._bind_keys()
        self.root.after_idle(self._resize_for_view)
        self.root.after(250, self._boot)
        self.root.after(120, self._poll)

    # ————— إعداد النمط —————
    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Dark.Vertical.TScrollbar",
            gripcount=0,
            background=SCROLL_THUMB,
            troughcolor=SURFACE,
            bordercolor=SURFACE,
            darkcolor=SCROLL_THUMB,
            lightcolor=SCROLL_THUMB,
            arrowcolor=MUTED,
            width=10,
        )
        style.map(
            "Dark.Vertical.TScrollbar",
            background=[("active", SCROLL_THUMB_HOVER)],
        )

    # ————— بناء الواجهة —————
    def _build(self) -> None:
        self.root.title("عارض DeepSeek")
        self.root.configure(bg=BG)
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        height = WINDOW_H_FULL if self.view_visible else WINDOW_H_COMPACT
        x = max(0, (sw - WINDOW_W) // 2)
        y = max(0, (sh - height) // 2 - 24)
        self.root.geometry("%dx%d+%d+%d" % (WINDOW_W, height, x, y))
        self.root.minsize(900, 900 if self.view_visible else 450)

        self._build_titlebar()

        footer = tk.Frame(self.root, bg=BG)
        footer.pack(side="bottom", fill="x", padx=24, pady=(0, 10))
        self.hint = tk.Label(
            footer, text="F5 تحديث  ·  Enter إرسال  ·  Ctrl+S حفظ الصورة",
            bg=BG, fg=MUTED, font=(FONT, 8),
        )
        self.hint.pack(side="left")
        self.status = tk.Label(
            footer, text="جارٍ بدء التشغيل…", bg=BG, fg=SUBTLE,
            font=(FONT, 9), anchor="e", justify="right",
        )
        self.status.pack(side="right", fill="x", expand=True)

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=22, pady=(8, 0))

        # — شريط الإجراءات —
        header = tk.Frame(body, bg=BG)
        header.pack(fill="x")
        self.badge = Badge(header, "تجهيز…", MUTED)
        self.badge.pack(side="right")
        self.save_btn = PillButton(header, "حفظ الصورة", self.save_image)
        self.save_btn.pack(side="left")
        self.save_btn.set_enabled(False)
        self.reload_btn = PillButton(header, "تحديث", self.load)
        self.reload_btn.pack(side="left", padx=(8, 0))
        self.view_btn = PillButton(
            header,
            "إخفاء العرض" if self.view_visible else "إظهار العرض",
            self.toggle_view, width=112, parent_bg=BG,
        )
        self.view_btn.pack(side="left", padx=(8, 0))
        tk.Label(
            header, text="عرض حيّ لصفحة chat.deepseek.com",
            bg=BG, fg=MUTED, font=(FONT, 8),
        ).pack(side="left", padx=(14, 0), pady=(6, 0))

        # — بطاقة العرض —
        card = tk.Frame(body, bg=SURFACE, width=VIEW_WIDTH, height=VIEW_HEIGHT,
                        highlightbackground=BORDER, highlightthickness=1)
        if self.view_visible:
            card.pack(pady=(12, 0))
        card.pack_propagate(False)
        self.view_card = card

        head = tk.Frame(card, bg=SURFACE)
        head.pack(fill="x", padx=14, pady=(10, 6))
        dot = tk.Canvas(head, width=8, height=8, bg=SURFACE, highlightthickness=0)
        dot.pack(side="right", pady=(5, 0))
        dot.create_oval(0, 0, 8, 8, fill=ACCENT, outline="")
        tk.Label(head, text="العرض", bg=SURFACE, fg=TEXT,
                 font=(FONT, 10, "bold")).pack(side="right", padx=(0, 7))
        self.caption = tk.Label(head, text="—", bg=SURFACE, fg=MUTED, font=(FONT, 8))
        self.caption.pack(side="left")

        tk.Frame(card, bg=BORDER, height=1).pack(fill="x", padx=14)

        holder = tk.Frame(card, bg=CANVAS_BG)
        holder.pack(fill="both", expand=True, padx=12, pady=(10, 12))
        self.canvas = tk.Canvas(holder, bg=CANVAS_BG, highlightthickness=0, bd=0,
                                yscrollincrement=28)
        self.scroll = ttk.Scrollbar(holder, orient="vertical",
                                    command=self.canvas.yview,
                                    style="Dark.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.scroll.pack(side="right", fill="y", padx=(6, 0))
        self.canvas.pack(side="right", fill="both", expand=True)
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-1>", lambda e: self.canvas.scan_mark(e.x, e.y))
        self.canvas.bind("<B1-Motion>", lambda e: self.canvas.scan_dragto(e.x, e.y, gain=1))

        # — قسم الرسالة (خارج العرض) —
        panel = tk.Frame(body, bg=SURFACE, width=VIEW_WIDTH, height=92,
                         highlightbackground=BORDER, highlightthickness=1)
        panel.pack(pady=(14, 0))
        panel.pack_propagate(False)

        inner = tk.Frame(panel, bg=SURFACE)
        inner.pack(fill="both", expand=True, padx=14, pady=(8, 10))

        top = tk.Frame(inner, bg=SURFACE)
        top.pack(fill="x")
        tk.Label(top, text="الرسالة", bg=SURFACE, fg=TEXT,
                 font=(FONT, 10, "bold")).pack(side="right")
        tk.Label(
            top, text="تُرسل عبر حقل Message DeepSeek ثم Enter",
            bg=SURFACE, fg=MUTED, font=(FONT, 8),
        ).pack(side="left")

        row = tk.Frame(inner, bg=SURFACE)
        row.pack(fill="x", pady=(7, 0))

        entry_box = tk.Frame(row, bg=SURFACE_2, highlightbackground=BORDER,
                             highlightthickness=1)
        entry_box.pack(side="right", fill="x", expand=True)
        # النص التوضيحي عنصر منفصل فوق الحقل، وليس نصاً داخله، حتى لا يختلط بالرسالة.
        self.entry_var = tk.StringVar()
        self.entry = tk.Entry(
            entry_box, textvariable=self.entry_var,
            bg=SURFACE_2, fg=TEXT, insertbackground=TEXT,
            disabledbackground=SURFACE_2, disabledforeground=MUTED,
            relief="flat", bd=0, font=(FONT, 11), justify="right",
        )
        self.entry.pack(fill="x", padx=10, pady=6)
        self.placeholder_label = tk.Label(
            entry_box, text=PLACEHOLDER, bg=SURFACE_2, fg=MUTED,
            font=(FONT, 11), cursor="ibeam",
        )
        self.placeholder_label.bind("<Button-1>", lambda _e: self.entry.focus_set())
        self.entry_var.trace_add("write", lambda *_a: self._update_placeholder())
        self.entry.bind("<Return>", lambda _e: self.send())
        self._update_placeholder()

        self.send_btn = PillButton(row, "إرسال", self.send, primary=True,
                                   width=96, height=32, parent_bg=SURFACE)
        self.send_btn.pack(side="left", padx=(10, 0))

        # — قسم الرد (يُملأ بعد اكتمال إجابة DeepSeek) —
        rep = tk.Frame(body, bg=SURFACE, width=VIEW_WIDTH, height=196,
                       highlightbackground=BORDER, highlightthickness=1)
        rep.pack(pady=(14, 0))
        rep.pack_propagate(False)

        rinner = tk.Frame(rep, bg=SURFACE)
        rinner.pack(fill="both", expand=True, padx=14, pady=(8, 10))

        rtop = tk.Frame(rinner, bg=SURFACE)
        rtop.pack(fill="x")
        tk.Label(rtop, text="الرد", bg=SURFACE, fg=TEXT,
                 font=(FONT, 10, "bold")).pack(side="right")
        self.reply_state = tk.Label(rtop, text="فارغ", bg=SURFACE, fg=MUTED,
                                    font=(FONT, 8))
        self.reply_state.pack(side="right", padx=(0, 8), pady=(2, 0))
        self.copy_btn = PillButton(rtop, "نسخ", self.copy_reply, width=70,
                                   height=24, font=(FONT, 8, "bold"),
                                   parent_bg=SURFACE)
        self.copy_btn.pack(side="left")
        self.copy_btn.set_enabled(False)

        rbox = tk.Frame(rinner, bg=CANVAS_BG, highlightbackground=BORDER,
                        highlightthickness=1)
        rbox.pack(fill="both", expand=True, pady=(7, 0))

        self.reply = tk.Text(
            rbox, bg=CANVAS_BG, fg=TEXT, relief="flat", bd=0,
            font=(FONT, 10), wrap="word", padx=10, pady=8,
            insertbackground=TEXT, selectbackground=ACCENT,
            selectforeground="#ffffff", highlightthickness=0,
            spacing1=1, spacing3=3, cursor="arrow", state="disabled",
        )
        self.reply_scroll = ttk.Scrollbar(
            rbox, orient="vertical", command=self.reply.yview,
            style="Dark.Vertical.TScrollbar",
        )
        self.reply.configure(yscrollcommand=self.reply_scroll.set)
        self.reply_scroll.pack(side="left", fill="y", padx=(4, 0), pady=4)
        self.reply.pack(side="right", fill="both", expand=True, padx=(0, 4), pady=4)
        self.reply.tag_configure("rtl", justify="right")
        self.reply.tag_configure("ph", foreground=MUTED, justify="right")
        self.reply.bind("<MouseWheel>", self._on_reply_wheel)
        self._set_reply("")

        self._show_canvas_message("جارٍ تجهيز العرض…")

    def toggle_view(self) -> None:
        self.view_visible = not self.view_visible
        if self.view_visible:
            if self.view_card is not None:
                self.view_card.pack(pady=(12, 0))
        elif self.view_card is not None:
            self.view_card.pack_forget()
        if self.view_btn is not None:
            self.view_btn.set_text("إخفاء العرض" if self.view_visible else "إظهار العرض")
        self._resize_for_view()
        self.root.after_idle(self._render)

    def _resize_for_view(self) -> None:
        try:
            if self.root.state() == "zoomed":
                return
            height = WINDOW_H_FULL if self.view_visible else WINDOW_H_COMPACT
            self.root.minsize(900, 900 if self.view_visible else 450)
            self.root.geometry(
                "%dx%d+%d+%d" % (WINDOW_W, height,
                                 self.root.winfo_x(), self.root.winfo_y())
            )
        except tk.TclError:
            pass

    def _build_titlebar(self) -> None:
        bar = tk.Frame(self.root, bg=BG, height=48)
        bar.pack(fill="x")
        bar.pack_propagate(False)

        for kind, cmd in (("min", self._minimize), ("max", self._toggle_max), ("close", self._close)):
            WinButton(bar, kind, cmd).pack(side="left", padx=(0, 2), pady=9)

        logo = tk.Canvas(bar, width=26, height=26, bg=BG, highlightthickness=0)
        logo.pack(side="right", padx=(0, 10))
        logo.create_oval(1, 1, 25, 25, fill=ACCENT, outline="")
        logo.create_text(13, 13, text="D", fill="#ffffff", font=(FONT, 10, "bold"))

        title = tk.Label(bar, text="عارض DeepSeek", bg=BG, fg=TEXT,
                         font=(FONT, 11, "bold"))
        title.pack(side="right", padx=(0, 8))
        sub = tk.Label(bar, text="chat.deepseek.com", bg=BG, fg=MUTED,
                       font=(FONT, 8))
        sub.pack(side="right", padx=(0, 10))

        for widget in (bar, logo, title, sub):
            widget.bind("<Button-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag_motion)
            widget.bind("<Double-Button-1>", lambda _e: self._toggle_max())

        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x")

    # ————— شريط العنوان —————
    def _strip_caption(self) -> None:
        if os.name != "nt":
            return
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            GWL_STYLE = -16
            WS_CAPTION = 0x00C00000
            style = user32.GetWindowLongW(hwnd, GWL_STYLE)
            if style & WS_CAPTION:
                user32.SetWindowLongW(hwnd, GWL_STYLE, style & ~WS_CAPTION)
                SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_FRAMECHANGED = 0x0001, 0x0002, 0x0004, 0x0020
                user32.SetWindowPos(
                    hwnd, 0, 0, 0, 0, 0,
                    SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_FRAMECHANGED,
                )
            self.hwnd = hwnd
        except Exception as exc:  # noqa: BLE001
            _log_exception(exc)
            self.hwnd = None

    def _start_drag(self, event) -> None:
        if self.hwnd:
            try:
                ctypes.windll.user32.ReleaseCapture()
                ctypes.windll.user32.SendMessageW(self.hwnd, 0x00A1, 2, 0)  # WM_NCLBUTTONDOWN / HTCAPTION
                return
            except Exception:  # noqa: BLE001
                pass
        self._drag_origin = (event.x_root - self.root.winfo_x(),
                             event.y_root - self.root.winfo_y())

    def _drag_motion(self, event) -> None:
        if self._drag_origin is None or self.hwnd:
            return
        x = event.x_root - self._drag_origin[0]
        y = event.y_root - self._drag_origin[1]
        self.root.geometry("+%d+%d" % (x, y))

    def _minimize(self) -> None:
        try:
            self.root.iconify()
        except tk.TclError:
            pass

    def _toggle_max(self) -> None:
        try:
            if self.root.state() == "zoomed":
                self.root.state("normal")
            else:
                self.root.state("zoomed")
        except tk.TclError:
            pass

    def _close(self) -> None:
        try:
            if self.agent is not None:
                self.agent.shutdown()
                self.agent.closed.wait(timeout=1.5)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _bind_keys(self) -> None:
        self.root.bind("<F5>", lambda _e: self.load())
        self.root.bind("<Control-s>", lambda _e: self.save_image())
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    # ————— التشغيل —————
    def _boot(self) -> None:
        if not PLAYWRIGHT_OK:
            self.badge.set("خطأ", ERROR)
            self.set_status("مكتبة Playwright غير مثبتة — نفّذ: pip install playwright", ERROR)
            self._show_canvas_message("مكتبة Playwright غير مثبتة")
            return
        # حجم ثابت للالتقاط حتى لو كانت بطاقة العرض مخفية.
        self.agent = BrowserAgent(self.events, CAPTURE_W, CAPTURE_H)
        self.agent.start()

    # ————— حقل الرسالة —————
    def _update_placeholder(self) -> None:
        try:
            empty = not self.entry_var.get()
            disabled = str(self.entry.cget("state")) == "disabled"
        except tk.TclError:
            return
        if empty and not disabled:
            self.placeholder_label.place(relx=1.0, rely=0.5, x=-10, anchor="e")
        else:
            self.placeholder_label.place_forget()

    def _set_entry_text(self, text: str) -> None:
        self.entry_var.set(text or "")
        self._update_placeholder()

    # ————— قسم الرد —————
    def _set_reply(self, text: str | None) -> None:
        clean = (text or "").strip()
        widget = self.reply
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        if clean:
            widget.insert("1.0", clean)
            if ARABIC_RE.search(clean):
                widget.tag_add("rtl", "1.0", "end")
            self.copy_btn.set_enabled(True)
            self.reply_state.configure(text="مكتمل", fg=OK)
        else:
            widget.insert("1.0", REPLY_PLACEHOLDER, ("ph",))
            self.copy_btn.set_enabled(False)
            self.reply_state.configure(text="فارغ", fg=MUTED)
        widget.configure(state="disabled")
        widget.yview_moveto(0)

    def copy_reply(self) -> None:
        text = self.reply.get("1.0", "end").strip()
        if not text or text == REPLY_PLACEHOLDER:
            self.set_status("لا يوجد رد لنسخه بعد.", WARN)
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.set_status("تم نسخ الرد الكامل إلى الحافظة.", OK)
        except tk.TclError as exc:
            _log_exception(exc)
            self.set_status("تعذر النسخ إلى الحافظة.", ERROR)

    def _on_reply_wheel(self, event) -> str:
        try:
            self.reply.yview_scroll(int(-event.delta / 120) * 3, "units")
        except tk.TclError:
            pass
        return "break"

    # ————— استقبال أحداث المحرّك —————
    def _poll(self) -> None:
        try:
            while True:
                self._handle(self.events.get_nowait())
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.root.after(120, self._poll)
        except tk.TclError:
            pass

    def _handle(self, event: tuple) -> None:
        kind = event[0]
        if kind == "status":
            _, text, color = event
            self.set_status(text, COLOR_MAP.get(color, MUTED))
        elif kind == "image":
            _, path, info, *_ = event
            self.refreshing = False
            self._apply_image(path, info)
            if info and info.get("blocked") and not self.send_busy:
                self.set_status("الموقع يطلب تحققاً من أنك إنسان (Human verification).", WARN)
            if not self.send_busy:
                self.reload_btn.set_enabled(True)
        elif kind == "sent":
            _, path, info = event
            self._apply_image(path, info)
            self.badge.set("بانتظار الرد…", ACCENT)
            self.set_status("تم الإرسال — في انتظار اكتمال رد DeepSeek…", ACCENT)
        elif kind == "reply":
            _, text, info = event
            self.send_busy = False
            self._set_reply(text)
            try:
                self.entry.configure(state="normal")
            except tk.TclError:
                pass
            self._update_placeholder()
            self._set_entry_text("")
            self.send_btn.set_enabled(True)
            self.send_btn.set_text("إرسال")
            self.reload_btn.set_enabled(True)
            self.badge.set("جاهز", OK)
            self.set_status("اكتمل الرد — النص كاملاً في قسم «الرد».", OK)
            self.entry.focus_set()
        elif kind == "reply_failed":
            message = event[1] if len(event) > 1 else "لم يصل رد."
            self.send_busy = False
            try:
                self.entry.configure(state="normal")
            except tk.TclError:
                pass
            self._update_placeholder()
            self.send_btn.set_enabled(True)
            self.send_btn.set_text("إرسال")
            self.reload_btn.set_enabled(True)
            self.badge.set("تنبيه", WARN)
            self.reply_state.configure(text="لم يصل رد", fg=WARN)
            self.set_status(message, WARN)
        elif kind == "error":
            message = event[1] if len(event) > 1 else "حدث خطأ."
            self.refreshing = False
            if self.send_busy:
                try:
                    self.reply_state.configure(text="خطأ", fg=ERROR)
                except tk.TclError:
                    pass
            self.send_busy = False
            try:
                self.entry.configure(state="normal")
            except tk.TclError:
                pass
            self._update_placeholder()
            self.send_btn.set_enabled(True)
            self.send_btn.set_text("إرسال")
            self.badge.set("خطأ", ERROR)
            self.set_status(message, ERROR)
            self._show_canvas_message(message)

    def _apply_image(self, path: str, info: dict | None) -> None:
        try:
            image = Image.open(path)
            image.load()
        except Exception as exc:  # noqa: BLE001
            _log_exception(exc)
            self.set_status("تعذر عرض الصورة.", ERROR)
            return
        self.image = image.convert("RGB")
        self.image_path = path
        self.rendered_width = 0
        self.caption.configure(text="%d × %d px" % (self.image.width, self.image.height))
        self._render()
        self.save_btn.set_enabled(True)
        if info and not self.send_busy:
            if info.get("blocked"):
                self.badge.set("تحقق مطلوب", ERROR)
            elif info.get("expired"):
                self.badge.set("الجلسة منتهية", ERROR)
            else:
                self.badge.set("جاهز", OK)

    # ————— رسم الصورة —————
    def _render(self) -> None:
        if self.image is None:
            return
        width = self.canvas.winfo_width()
        if width < 80:
            return
        height = max(1, int(self.image.height * width / self.image.width))
        try:
            frame = self.image.resize((width, height), Image.LANCZOS)
            self.photo = ImageTk.PhotoImage(frame)
        except Exception as exc:  # noqa: BLE001
            _log_exception(exc)
            return
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.canvas.configure(scrollregion=(0, 0, width, height))
        self.rendered_width = width
        if height > self.canvas.winfo_height():
            self.root.after_idle(lambda: self.canvas.yview_moveto(1.0))

    def _on_resize(self, event) -> None:
        if abs(event.width - self.rendered_width) < 2:
            return
        if self.resize_job:
            try:
                self.root.after_cancel(self.resize_job)
            except tk.TclError:
                pass
        self.resize_job = self.root.after(180, self._render)

    def _on_wheel(self, event) -> None:
        try:
            self.canvas.yview_scroll(int(-event.delta / 120), "units")
        except tk.TclError:
            pass

    def _show_canvas_message(self, text: str) -> None:
        self.canvas.delete("all")
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        if width < 60:
            width = VIEW_WIDTH - 44
        if height < 60:
            height = VIEW_HEIGHT - 80
        self.canvas.create_text(
            width / 2, height / 2, text=text, fill=MUTED,
            font=(FONT, 11), width=max(220, width - 48), justify="center",
        )
        self.canvas.configure(scrollregion=(0, 0, width, height))

    # ————— الإجراءات —————
    def load(self) -> None:
        if self.agent is None:
            self.set_status("المتصفح لم يبدأ بعد…", WARN)
            return
        if self.refreshing or self.send_busy:
            return
        self.refreshing = True
        self.reload_btn.set_enabled(False)
        self.badge.set("تحديث…", ACCENT)
        self.set_status("جارٍ تحديث العرض…", ACCENT)
        self.agent.capture()

    def send(self) -> None:
        if self.agent is None:
            self.set_status("المتصفح لم يبدأ بعد…", WARN)
            return
        if self.send_busy:
            return
        text = self.entry_var.get().strip()
        if not text:
            self.set_status("اكتب رسالة أولاً.", WARN)
            self.entry.focus_set()
            return
        self.send_busy = True
        self.entry.configure(state="disabled")
        self._update_placeholder()
        self.send_btn.set_enabled(False)
        self.send_btn.set_text("…")
        self.reload_btn.set_enabled(False)
        self.badge.set("إرسال…", ACCENT)
        self._set_reply("")
        self.reply_state.configure(text="بانتظار الرد…", fg=ACCENT)
        self.set_status("جارٍ النقر على حقل Message DeepSeek ولصق الرسالة…", ACCENT)
        self.agent.send(text)

    def save_image(self) -> None:
        if not self.image_path or not os.path.exists(self.image_path):
            self.set_status("لا توجد صورة لحفظها بعد.", WARN)
            return
        target = filedialog.asksaveasfilename(
            parent=self.root,
            title="حفظ صورة العرض",
            defaultextension=".png",
            initialfile="deepseek-page.png",
            filetypes=[("صورة PNG", "*.png")],
        )
        if not target:
            return
        try:
            shutil.copy2(self.image_path, target)
            self.set_status("تم حفظ الصورة في: " + target, OK)
        except Exception as exc:  # noqa: BLE001
            _log_exception(exc)
            self.set_status("تعذر حفظ الصورة: " + _short(exc), ERROR)

    def set_status(self, text: str, color: str = SUBTLE) -> None:
        try:
            self.status.configure(text=text, fg=color)
        except tk.TclError:
            pass


# ————————————————————— نقطة الدخول —————————————————————
def main() -> None:
    root = tk.Tk()
    holder: dict = {}

    def _report(_exc_type, value, _tb):
        _report_callback(_exc_type, value, _tb)
        app = holder.get("app")
        if app is not None:
            app.set_status("خطأ: " + _short(value), ERROR)

    sys.excepthook = lambda _t, value, _tb: _log_exception(value)  # type: ignore[assignment]
    root.report_callback_exception = _report  # type: ignore[method-assign]

    app = DeepSeekViewer(root)
    holder["app"] = app
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        _log_exception(exc)
        raise
