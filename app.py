import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import pathlib
import re
import shutil
import sys
import threading
import time
try:
    import winreg
except ImportError:
    winreg = None

import traceback
from datetime import datetime

_LOG_DIR = pathlib.Path(os.environ.get("AI_QUOTA_WIDGET_HOME") or pathlib.Path.home() / ".ai-quota-widget").expanduser()
_LOG_DIR.mkdir(parents=True, exist_ok=True)
_LOG_PATH = _LOG_DIR / "widget.log"
_MAX_LOG_BYTES = 262_144
_KEEP_LOG_BYTES = 65_536

try:
    if _LOG_PATH.exists() and _LOG_PATH.stat().st_size > _MAX_LOG_BYTES:
        raw = _LOG_PATH.read_bytes()[-_KEEP_LOG_BYTES:]
        nl = raw.find(b"\n")
        _LOG_PATH.write_bytes(raw[nl + 1 :] if nl != -1 else raw)
except Exception:
    pass


def _log(msg: str):
    try:
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().strftime('%H:%M:%S')}] [pid={os.getpid()}] {msg}\n")
    except Exception:
        pass


# Ensure pythonw.exe (no console) never crashes on stdout/stderr writes (e.g. bottle/pywebview)
if sys.stdout is None or sys.stderr is None:
    _log_file = open(_LOG_PATH, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_file
    if sys.stderr is None:
        sys.stderr = _log_file

import pystray
import webview
from PIL import Image

import providers

BASE_DIR = pathlib.Path(__file__).resolve().parent
UI_HTML = BASE_DIR / "ui" / "index.html"
VBS_LAUNCHER = BASE_DIR / "iniciar-widget.vbs"
APP_USER_MODEL_ID = "MaxAlmada.AIQuotasWidget"
SINGLE_INSTANCE_MUTEX = "Local\\AIQuotaWidget_Mutex"
SHOW_EVENT_NAME = "Local\\AIQuotaWidget_ShowEvent"
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "AIQuotasWidget"
STARTUP_LINK = (
    pathlib.Path(os.environ.get("APPDATA", ""))
    / "Microsoft"
    / "Windows"
    / "Start Menu"
    / "Programs"
    / "Startup"
    / "AI-Quota-Widget.vbs"
)

EXPANDED_W = 416
EXPANDED_H = 610
EXPANDED_MIN_H = 340
COMPACT_W = 340
COMPACT_H = 44
MARGIN = 14
POLL_INTERVAL_SEC = 60
WATCH_INTERVAL_SEC = 2
EXPIRED_RESET_RETRY_SEC = 15

# Win32 constants for Windows 11 rounded corners, native shadow/border, and work area
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2
SPI_GETWORKAREA = 0x0030
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SW_SHOW = 5
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
SM_CXICON = 11
SM_CYICON = 12
SM_CXSMICON = 49
SM_CYSMICON = 50


def _ensure_single_instance():
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return mutex


def _signal_existing_instance(title: str = "AI Quotas"):
    try:
        ev = _kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
        if ev:
            _kernel32.SetEvent(ev)
            _kernel32.CloseHandle(ev)
    except Exception:
        pass
    try:
        hwnd = _find_window_hwnd(title)
        if hwnd:
            _user32.ShowWindow(hwnd, SW_SHOW)
            _user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _get_dpi_scale() -> float:
    try:
        fn = getattr(_user32, "GetDpiForSystem", None)
        if fn is not None:
            dpi = int(fn())
            if dpi > 0:
                return dpi / 96.0
    except Exception:
        pass
    return 1.0


def _get_work_area():
    rect = ctypes.wintypes.RECT()
    _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    scale = _get_dpi_scale()
    return (
        int(round(rect.left / scale)),
        int(round(rect.top / scale)),
        int(round(rect.right / scale)),
        int(round(rect.bottom / scale)),
    )


def _corner_coords(corner: str, w: int, h: int) -> tuple[int, int]:
    left, top, right, bottom = _get_work_area()
    if corner == "top-right":
        return right - w - MARGIN, top + MARGIN
    if corner == "top-left":
        return left + MARGIN, top + MARGIN
    if corner == "bottom-left":
        return left + MARGIN, bottom - h - MARGIN
    return right - w - MARGIN, bottom - h - MARGIN


# Private Win32 DLL handles (never mutate global ctypes.windll.user32 used by pywebview!)
_user32 = ctypes.WinDLL("user32")
_user32.FindWindowW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPCWSTR]
_user32.FindWindowW.restype = ctypes.wintypes.HWND
_user32.ShowWindow.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
_user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL
_kernel32 = ctypes.WinDLL("kernel32")
_kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
_kernel32.CreateEventW.restype = ctypes.wintypes.HANDLE
_kernel32.OpenEventW.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
_kernel32.OpenEventW.restype = ctypes.wintypes.HANDLE
_kernel32.SetEvent.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.SetEvent.restype = ctypes.wintypes.BOOL
_kernel32.WaitForSingleObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = ctypes.wintypes.DWORD
_kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
_user32.SetWindowPos.argtypes = [
    ctypes.wintypes.HWND,
    ctypes.wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint,
]
_user32.LoadImageW.argtypes = [
    ctypes.wintypes.HINSTANCE,
    ctypes.wintypes.LPCWSTR,
    ctypes.c_uint,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint,
]
_user32.LoadImageW.restype = ctypes.wintypes.HANDLE
_user32.SendMessageW.argtypes = [
    ctypes.wintypes.HWND,
    ctypes.c_uint,
    ctypes.wintypes.WPARAM,
    ctypes.wintypes.LPARAM,
]
_user32.SendMessageW.restype = ctypes.wintypes.LPARAM
_user32.DestroyIcon.argtypes = [ctypes.wintypes.HICON]
_user32.DestroyIcon.restype = ctypes.wintypes.BOOL
_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int
_user32.SystemParametersInfoW.argtypes = [
    ctypes.c_uint,
    ctypes.c_uint,
    ctypes.c_void_p,
    ctypes.c_uint,
]
_user32.SystemParametersInfoW.restype = ctypes.wintypes.BOOL
if hasattr(_user32, "GetDpiForSystem"):
    _user32.GetDpiForSystem.argtypes = []
    _user32.GetDpiForSystem.restype = ctypes.wintypes.UINT
_shell32 = ctypes.WinDLL("shell32")
_shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.wintypes.LPCWSTR]
_shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
_dwmapi = ctypes.WinDLL("dwmapi")
_dwmapi.DwmSetWindowAttribute.argtypes = [
    ctypes.wintypes.HWND,
    ctypes.wintypes.DWORD,
    ctypes.c_void_p,
    ctypes.wintypes.DWORD,
]


_window_icon_handles: list[int] = []
_window_icon_state: tuple[int | None, str | None] = (None, None)


def _set_app_user_model_id():
    try:
        _shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _icon_path(theme: str) -> pathlib.Path:
    filename = "app-light.ico" if theme == "light" else "app-dark.ico"
    return UI_HTML.with_name(filename)


def _apply_window_icon(hwnd: int, theme: str):
    global _window_icon_handles, _window_icon_state
    if not hwnd or _window_icon_state == (hwnd, theme):
        return
    ico = _icon_path(theme)
    if not ico.exists():
        return
    try:
        big_w = _user32.GetSystemMetrics(SM_CXICON) or 32
        big_h = _user32.GetSystemMetrics(SM_CYICON) or 32
        small_w = _user32.GetSystemMetrics(SM_CXSMICON) or 16
        small_h = _user32.GetSystemMetrics(SM_CYSMICON) or 16
        h_big = _user32.LoadImageW(None, str(ico), IMAGE_ICON, big_w, big_h, LR_LOADFROMFILE)
        h_small = _user32.LoadImageW(None, str(ico), IMAGE_ICON, small_w, small_h, LR_LOADFROMFILE)
        new_handles = []
        if h_big:
            _user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, h_big)
            new_handles.append(h_big)
        if h_small:
            _user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, h_small)
            new_handles.append(h_small)
        if new_handles:
            old_handles = _window_icon_handles
            _window_icon_handles = new_handles
            _window_icon_state = (hwnd, theme)
            for h in old_handles:
                try:
                    _user32.DestroyIcon(h)
                except Exception:
                    pass
    except Exception as exc:
        _log(f"_apply_window_icon({theme}) failed: {exc}")


def _find_window_hwnd(title: str) -> int:
    return int(_user32.FindWindowW(None, title) or 0)


def _apply_win11_polish(title: str, on_top: bool, theme: str = "dark", show: bool = True):
    hwnd = _find_window_hwnd(title)
    if not hwnd:
        return
    _apply_window_icon(hwnd, theme)
    try:
        pref = ctypes.c_int(DWMWCP_ROUND)
        _dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(pref),
            ctypes.sizeof(pref),
        )
        dark_val = ctypes.c_int(1 if theme == "dark" else 0)
        _dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(dark_val),
            ctypes.sizeof(dark_val),
        )
        # Subtle Win11 native frame hairline matching current theme (COLORREF is 0x00BBGGRR)
        border_color = ctypes.c_uint(0x002E2A2A if theme == "dark" else 0x00DFDCD8)
        _dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_BORDER_COLOR,
            ctypes.byref(border_color),
            ctypes.sizeof(border_color),
        )
    except Exception:
        pass
    try:
        flag = ctypes.wintypes.HWND(HWND_TOPMOST if on_top else HWND_NOTOPMOST)
        swp_flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
        if show:
            _user32.ShowWindow(hwnd, SW_SHOW)
            swp_flags |= SWP_SHOWWINDOW
        _user32.SetWindowPos(hwnd, flag, 0, 0, 0, 0, swp_flags)
    except Exception:
        pass


def _create_tray_icon_image(theme: str) -> Image.Image:
    filename = "tray-light.png" if theme == "light" else "tray-dark.png"
    with Image.open(UI_HTML.with_name(filename)) as icon:
        return icon.copy()


def _startup_command() -> str:
    venv_pyw = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
    if venv_pyw.exists():
        pyw_cmd = str(venv_pyw)
    else:
        sibling_pyw = pathlib.Path(sys.executable).with_name("pythonw.exe")
        pyw_cmd = str(sibling_pyw) if sibling_pyw.exists() else (shutil.which("pythonw.exe") or sys.executable)
    return f'"{pyw_cmd}" "{BASE_DIR / "app.py"}"'


def _registry_startup_value() -> str | None:
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, RUN_REG_NAME)
            return value.strip() if isinstance(value, str) and value.strip() else None
    except FileNotFoundError:
        return None
    except Exception:
        return None


def _same_path(a: str, b: pathlib.Path) -> bool:
    try:
        return os.path.normcase(str(pathlib.Path(a).resolve())) == os.path.normcase(str(b.resolve()))
    except Exception:
        return False


def _command_targets_this_app(command: str) -> bool:
    """True when a startup command would launch THIS checkout's app.py with an interpreter that exists.
    A value left by a moved or deleted project folder points elsewhere and silently does nothing at logon."""
    app_py = BASE_DIR / "app.py"
    quoted = [part for part in re.findall(r'"+([^"]+)"+', command) if part.strip()]
    if len(quoted) >= 2:
        exe, script = quoted[0], quoted[1]
        return pathlib.Path(exe).exists() and _same_path(script, app_py)
    return os.path.normcase(command.strip()) == os.path.normcase(_startup_command())


def _startup_status() -> str:
    """'on' (launches this copy), 'stale' (an entry exists but points to another or missing path) or 'off'."""
    found = False
    value = _registry_startup_value()
    if value:
        found = True
        if _command_targets_this_app(value):
            return "on"
    if STARTUP_LINK.exists():
        found = True
        try:
            text = STARTUP_LINK.read_text(encoding="mbcs", errors="ignore")
            run_lines = [ln for ln in text.splitlines() if ".Run " in ln]
            if run_lines and _command_targets_this_app(run_lines[0]):
                return "on"
        except Exception:
            pass
    return "stale" if found else "off"


def _is_startup_enabled() -> bool:
    return _startup_status() == "on"


def _set_startup(enabled: bool) -> dict:
    try:
        if enabled:
            if winreg is not None:
                with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.SetValueEx(key, RUN_REG_NAME, 0, winreg.REG_SZ, _startup_command())
                if STARTUP_LINK.exists():
                    STARTUP_LINK.unlink(missing_ok=True)
            else:
                STARTUP_LINK.parent.mkdir(parents=True, exist_ok=True)
                pyw_cmd = pathlib.Path(sys.executable).with_name("pythonw.exe")
                cmd = str(pyw_cmd) if pyw_cmd.exists() else "pythonw.exe"
                content = (
                    'Set WshShell = CreateObject("WScript.Shell")\n'
                    f'WshShell.CurrentDirectory = "{BASE_DIR}"\n'
                    f'WshShell.Run """{cmd}"" ""{BASE_DIR / "app.py"}""", 1, False\n'
                )
                STARTUP_LINK.write_text(content, encoding="mbcs")
        else:
            if winreg is not None:
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                        winreg.DeleteValue(key, RUN_REG_NAME)
                except FileNotFoundError:
                    pass
            STARTUP_LINK.unlink(missing_ok=True)
        return {"ok": True, "enabled": _is_startup_enabled()}
    except Exception as exc:
        _log(f"_set_startup({enabled}) failed: {exc}")
        return {"ok": False, "enabled": _is_startup_enabled(), "error": str(exc)}


def _toggle_startup() -> dict:
    # A stale entry counts as off: toggling rewrites it to point at this copy.
    return _set_startup(_startup_status() != "on")


class JsApi:
    """Clean bridge exposed to WebView2 JS without exposing internal handles."""

    def __init__(self, ctrl: "WidgetController"):
        self._ctrl = ctrl

    def get_state(self, force: bool = False):
        return self._ctrl.get_state(force)

    def toggle_compact(self):
        return self._ctrl.toggle_compact()

    def toggle_pin(self):
        return self._ctrl.toggle_pin()

    def toggle_theme(self):
        return self._ctrl.toggle_theme()

    def toggle_startup(self):
        return self._ctrl.toggle_startup()

    def toggle_only_free(self):
        return self._ctrl.toggle_only_free()

    def toggle_notify_on_reset(self):
        return self._ctrl.toggle_notify_on_reset()

    def set_alias(self, account_id: str, new_name: str):
        return self._ctrl.set_alias(account_id, new_name)

    def toggle_hide_account(self, account_id: str):
        return self._ctrl.toggle_hide_account(account_id)

    def unhide_all_accounts(self):
        return self._ctrl.unhide_all_accounts()

    def connect_new_codex_account(self):
        return self._ctrl.start_codex_login()

    def start_codex_login(self):
        return self._ctrl.start_codex_login()

    def cancel_codex_login(self):
        return self._ctrl.cancel_codex_login()

    def copy_text(self, text: str):
        return {"ok": providers.copy_to_clipboard(text)}

    def open_login_url(self, url: str):
        return providers.open_external_url(url)

    def activate_codex_account(self, account_id: str):
        return self._ctrl.activate_codex_account(account_id)

    def remove_codex_account(self, account_id: str):
        return self._ctrl.remove_codex_account(account_id)

    def redeem_codex_reset(self, account_id: str):
        return self._ctrl.redeem_codex_reset(account_id)

    def hide_window(self):
        return self._ctrl.hide_window()

    def fit_height(self, height: int):
        return self._ctrl.fit_height(height)


def _account_is_blocked(acct: dict) -> bool:
    if acct.get("monthly_blocked"):
        return True
    for key in ("window_5h", "window_weekly"):
        win = acct.get(key)
        if isinstance(win, dict):
            pct = win.get("used_percent")
            if isinstance(pct, (int, float)) and round(pct) >= 100:
                return True
    return False


def _account_is_ready(acct: dict) -> bool:
    if acct.get("stale") or _account_is_blocked(acct):
        return False
    w5 = acct.get("window_5h")
    ww = acct.get("window_weekly")
    has_5h = isinstance(w5, dict) and isinstance(w5.get("used_percent"), (int, float))
    has_wk = isinstance(ww, dict) and isinstance(ww.get("used_percent"), (int, float))
    if acct.get("provider") == "antigravity":
        return has_5h or has_wk
    if acct.get("provider") in providers.BUILTIN_PROVIDERS:
        return has_5h and has_wk
    return has_5h


def _visible_accounts(accounts: list, cfg: dict | None) -> list:
    hidden = set((cfg or {}).get("hidden_accounts") or [])
    if not hidden:
        return list(accounts)
    return [a for a in accounts if a.get("id") not in hidden]


def _has_expired_blocked_window(state: dict | None) -> bool:
    for acct in _visible_accounts((state or {}).get("accounts") or [], (state or {}).get("config")):
        if acct.get("stale") or not _account_is_blocked(acct):
            continue
        if acct.get("monthly_blocked") and providers._is_window_expired({"reset_at": acct.get("monthly_reset_at")}):
            return True
        for key in ("window_5h", "window_weekly"):
            win = acct.get(key)
            if isinstance(win, dict):
                pct = win.get("used_percent")
                if isinstance(pct, (int, float)) and round(pct) >= 100 and providers._is_window_expired(win):
                    return True
    return False


class WidgetController:
    def __init__(self):
        self.cfg = providers.load_config()
        self.window = None
        self.tray = None
        self.visible = True
        self.stop_event = threading.Event()
        self.latest_state = None
        self.last_account_count = 0
        self._last_expanded_h = 0
        self._fitted_height: int | None = None
        self._self_saved_cfg_stat: tuple[int, int] | None = None
        self._last_external_cfg_stat: tuple[int, int] | None = None
        self._prev_blocked: set[str] | None = None
        self.title = "AI Quotas"

    def _save_cfg(self):
        providers.save_config(self.cfg)
        try:
            st = providers.CONFIG_FILE.stat()
            self._self_saved_cfg_stat = (st.st_mtime_ns, st.st_size)
        except Exception:
            pass

    def _check_reset_notifications(self, state: dict):
        accounts = _visible_accounts((state or {}).get("accounts") or [], self.cfg)
        now_blocked = {a["id"] for a in accounts if a.get("id") and not a.get("stale") and _account_is_blocked(a)}
        if self._prev_blocked is None:
            self._prev_blocked = now_blocked
            return
        recovered = [
            a.get("label") or a.get("id")
            for a in accounts
            if a.get("id") in self._prev_blocked and _account_is_ready(a)
        ]
        # Keep IDs that are currently stale in _prev_blocked so transient offline blips do not drop alerts
        still_stale = {a["id"] for a in accounts if a.get("id") in self._prev_blocked and a.get("stale")}
        self._prev_blocked = now_blocked | still_stale
        if recovered and self.cfg.get("notify_on_reset", True) and self.tray:
            if len(recovered) == 1:
                msg = f"{recovered[0]} voltou a ficar livre."
            else:
                msg = ", ".join(recovered[:-1]) + f" e {recovered[-1]} voltaram a ficar livres."
            try:
                self.tray.notify(msg, "AI Quotas - Cota renovada")
            except Exception as exc:
                _log(f"tray.notify failed: {exc}")

    def _dims(self):
        if self.cfg.get("compact"):
            return COMPACT_W, COMPACT_H
        _, top, _, bottom = _get_work_area()
        max_h = max(EXPANDED_MIN_H, (bottom - top) - (MARGIN * 2))
        accounts = _visible_accounts((self.latest_state or {}).get("accounts") or [], self.cfg)
        if self._fitted_height is not None and len(accounts) == self.last_account_count:
            h = max(EXPANDED_MIN_H, min(self._fitted_height, max_h))
            return EXPANDED_W, h
        count = len(accounts)
        if count == 0:
            h = EXPANDED_H
        else:
            groups = len({a.get("provider") for a in accounts if a.get("provider")})
            notices = sum(1 for a in accounts if a.get("stale") or _account_is_blocked(a)) + min(groups, 2)
            h = 112 + groups * 52 + count * 48 + notices * 18
        return EXPANDED_W, max(EXPANDED_MIN_H, min(h, max_h))

    def _maybe_resize_for_accounts(self, state: dict):
        count = len(_visible_accounts((state or {}).get("accounts") or [], self.cfg))
        if count != self.last_account_count:
            self.last_account_count = count
            self._fitted_height = None
            if not self.cfg.get("compact"):
                self._apply_size_and_corner(reanchor=True)

    def fit_height(self, height: int):
        if not self.window or self.cfg.get("compact"):
            return {"ok": False}
        try:
            desired = int(round(float(height)))
        except Exception:
            return {"ok": False}
        _, top, _, bottom = _get_work_area()
        max_h = max(EXPANDED_MIN_H, (bottom - top) - (MARGIN * 2))
        target_h = max(EXPANDED_MIN_H, min(desired, max_h))
        if abs(target_h - self._last_expanded_h) < 4:
            self._fitted_height = target_h
            return {"ok": True, "height": self._last_expanded_h}
        self._fitted_height = target_h
        self._last_expanded_h = target_h
        try:
            self.window.resize(EXPANDED_W, target_h)
            x, y = _corner_coords(self.cfg.get("corner", "bottom-right"), EXPANDED_W, target_h)
            self.window.move(x, y)
            _apply_win11_polish(
                self.title,
                bool(self.cfg.get("always_on_top", True)),
                self.cfg.get("theme", "dark"),
                show=self.visible,
            )
            return {"ok": True, "height": target_h}
        except Exception as exc:
            _log(f"fit_height({height}) failed: {exc}")
            return {"ok": False}

    def _enrich_state(self, state: dict) -> dict:
        status = _startup_status()
        state["startup_status"] = status
        state["startup_enabled"] = status == "on"
        return state

    def _push_to_ui(self, state: dict):
        state = self._enrich_state(state)
        self.cfg = providers.load_config()
        state["config"] = providers.public_config(self.cfg)
        self.latest_state = state
        self._check_reset_notifications(state)
        self._maybe_resize_for_accounts(state)
        if self.window:
            try:
                payload = json.dumps(state, ensure_ascii=False)
                self.window.evaluate_js(f"window.onQuotaUpdate && window.onQuotaUpdate({payload})")
            except Exception:
                pass

    def _apply_size_and_corner(self, reanchor: bool = True):
        if not self.window:
            return
        w, h = self._dims()
        if not self.cfg.get("compact"):
            self._last_expanded_h = h
        try:
            self.window.resize(w, h)
            if reanchor:
                x, y = _corner_coords(self.cfg.get("corner", "bottom-right"), w, h)
                self.window.move(x, y)
            _apply_win11_polish(
                self.title,
                bool(self.cfg.get("always_on_top", True)),
                self.cfg.get("theme", "dark"),
                show=self.visible,
            )
        except Exception:
            pass

    # --- JS API exposed via pywebview ---
    def get_state(self, force: bool = False):
        state = self._enrich_state(providers.collect_all(force=bool(force)))
        self.cfg = providers.load_config()
        state["config"] = providers.public_config(self.cfg)
        self.latest_state = state
        self._check_reset_notifications(state)
        self._maybe_resize_for_accounts(state)
        return state

    def toggle_compact(self):
        self.cfg = providers.load_config()
        self.cfg["compact"] = not bool(self.cfg.get("compact"))
        self._save_cfg()
        if not self.cfg["compact"]:
            self._fitted_height = None
            self._last_expanded_h = 0
        self._apply_size_and_corner(reanchor=True)
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            return self._enrich_state(self.latest_state)
        return self.get_state(False)

    def toggle_pin(self):
        self.cfg = providers.load_config()
        self.cfg["always_on_top"] = not bool(self.cfg.get("always_on_top", True))
        self._save_cfg()
        if self.window:
            try:
                self.window.on_top = self.cfg["always_on_top"]
            except Exception:
                pass
        _apply_win11_polish(
            self.title,
            self.cfg["always_on_top"],
            self.cfg.get("theme", "dark"),
            show=self.visible,
        )
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            return self._enrich_state(self.latest_state)
        return self.get_state(False)

    def toggle_theme(self):
        self.cfg = providers.load_config()
        self.cfg["theme"] = "light" if self.cfg.get("theme") == "dark" else "dark"
        self._save_cfg()
        if self.tray:
            self.tray.icon = _create_tray_icon_image(self.cfg["theme"])
        _apply_win11_polish(
            self.title,
            bool(self.cfg.get("always_on_top", True)),
            self.cfg["theme"],
            show=self.visible,
        )
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            return self._enrich_state(self.latest_state)
        return self.get_state(False)

    def toggle_startup(self):
        res = _toggle_startup()
        if self.tray:
            try:
                self.tray.update_menu()
            except Exception:
                pass
        state = self._enrich_state(self.latest_state) if self.latest_state else self.get_state(False)
        if not res.get("ok"):
            return {**state, "error": res.get("error") or "Falha ao atualizar inicialização"}
        return state

    def toggle_only_free(self):
        self.cfg = providers.load_config()
        self.cfg["only_free"] = not bool(self.cfg.get("only_free", False))
        self._save_cfg()
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            return self._enrich_state(self.latest_state)
        return self.get_state(False)

    def toggle_notify_on_reset(self):
        self.cfg = providers.load_config()
        self.cfg["notify_on_reset"] = not bool(self.cfg.get("notify_on_reset", True))
        self._save_cfg()
        if self.tray:
            try:
                self.tray.update_menu()
            except Exception:
                pass
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            return self._enrich_state(self.latest_state)
        return self.get_state(False)

    def set_alias(self, account_id: str, new_name: str):
        self.cfg = providers.load_config()
        clean = (new_name or "").strip()
        aliases = self.cfg.setdefault("aliases", {})
        if clean:
            aliases[account_id] = clean
        else:
            aliases.pop(account_id, None)
        self._save_cfg()
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            if clean:
                for acct in self.latest_state.get("accounts") or []:
                    if acct.get("id") == account_id:
                        acct["label"] = clean
                        break
        return {"ok": True}

    def toggle_hide_account(self, account_id: str):
        self.cfg = providers.load_config()
        clean_id = (account_id or "").strip()
        hidden = list(self.cfg.get("hidden_accounts") or [])
        if clean_id:
            if clean_id in hidden:
                hidden = [x for x in hidden if x != clean_id]
            else:
                hidden.append(clean_id)
            self.cfg["hidden_accounts"] = hidden
            self._save_cfg()
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            self._fitted_height = None
            self._maybe_resize_for_accounts(self.latest_state)
            return self._enrich_state(self.latest_state)
        return self.get_state(False)

    def unhide_all_accounts(self):
        self.cfg = providers.load_config()
        self.cfg["hidden_accounts"] = []
        self._save_cfg()
        if self.latest_state:
            self.latest_state["config"] = providers.public_config(self.cfg)
            self._fitted_height = None
            self._maybe_resize_for_accounts(self.latest_state)
            return self._enrich_state(self.latest_state)
        return self.get_state(False)

    def start_codex_login(self):
        if "codex" not in providers.load_config()["enabled_providers"]:
            return {"ok": False, "error": "Ative o Codex no config.json primeiro"}

        def _on_done(res: dict):
            if self.window:
                try:
                    payload = json.dumps(res, ensure_ascii=False)
                    self.window.evaluate_js(f"window.onCodexLoginDone && window.onCodexLoginDone({payload})")
                except Exception:
                    pass
            if res.get("ok"):
                try:
                    state = providers.collect_all(force=False)
                    self._push_to_ui(state)
                except Exception:
                    pass

        return providers.start_codex_login(on_complete=_on_done)

    def cancel_codex_login(self):
        return providers.cancel_codex_login()

    def connect_new_codex_account(self):
        return self.start_codex_login()

    def activate_codex_account(self, account_id: str):
        if "codex" not in providers.load_config()["enabled_providers"]:
            return {"ok": False, "error": "Ative o Codex no config.json primeiro"}
        return providers.activate_codex_account(account_id)

    def remove_codex_account(self, account_id: str):
        if "codex" not in providers.load_config()["enabled_providers"]:
            return {"ok": False, "error": "Ative o Codex no config.json primeiro"}
        return providers.remove_codex_account(account_id)

    def redeem_codex_reset(self, account_id: str):
        if "codex" not in providers.load_config()["enabled_providers"]:
            return {"ok": False, "error": "Ative o Codex no config.json primeiro"}
        res = providers.redeem_codex_reset_credit(account_id)
        if res.get("ok"):
            try:
                state = providers.collect_all(force=False)
                self._push_to_ui(state)
            except Exception:
                pass
        return res

    def hide_window(self):
        if self.window:
            self.visible = False
            self.window.hide()
        return {"ok": True}

    def show_window(self):
        if self.window:
            self.visible = True
            self.window.show()
            _apply_win11_polish(self.title, bool(self.cfg.get("always_on_top", True)), self.cfg.get("theme", "dark"))
            hwnd = _find_window_hwnd(self.title)
            if hwnd:
                try:
                    _user32.SetForegroundWindow(hwnd)
                except Exception:
                    pass

    def _watch_show_event(self):
        ev = _kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
        if not ev:
            return
        try:
            while not self.stop_event.is_set():
                res = _kernel32.WaitForSingleObject(ev, 1000)
                if res == WAIT_OBJECT_0 and not self.stop_event.is_set():
                    try:
                        self.show_window()
                    except Exception as exc:
                        _log(f"_watch_show_event show_window failed: {exc}")
        finally:
            _kernel32.CloseHandle(ev)

    def toggle_visible(self):
        if self.visible:
            self.hide_window()
        else:
            self.show_window()

    def snap_corner(self, corner: str):
        self.cfg = providers.load_config()
        self.cfg["corner"] = corner
        self._save_cfg()
        self._apply_size_and_corner(reanchor=True)
        self.show_window()

    # --- Background polling + fast credential file watcher ---
    def _opencode_key_sig(self):
        """OpenCode keeps chats and credentials in one SQLite file that changes on every message, so its
        mtime alone would refresh the widget nonstop. Re-read the key only when the file changes and
        report a change only when the key itself changes (login, logout, new key)."""
        stamp = []
        for suffix in ("", "-wal"):
            try:
                st = pathlib.Path(str(providers.OPENCODE_DB) + suffix).stat()
                stamp.append((st.st_mtime_ns, st.st_size))
            except Exception:
                stamp.append(None)
        stamp = tuple(stamp)
        if stamp == (None, None):
            self._oc_stamp, self._oc_sig = stamp, None
            return None
        if stamp != getattr(self, "_oc_stamp", None):
            key = providers._read_opencode_go_key()
            self._oc_stamp = stamp
            self._oc_sig = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] if key else "none"
        return getattr(self, "_oc_sig", None)

    def _auth_sig(self):
        enabled = self.cfg.get("enabled_providers") or []
        parts = []
        try:
            st = providers.CONFIG_FILE.stat()
            cfg_stat = (st.st_mtime_ns, st.st_size)
            if cfg_stat != self._self_saved_cfg_stat:
                self._last_external_cfg_stat = cfg_stat
            if self._last_external_cfg_stat is not None:
                parts.append(("config", self._last_external_cfg_stat))
        except Exception:
            pass
        if "codex" in enabled or "antigravity" in enabled:
            try:
                st = providers.T3_SETTINGS.stat()
                parts.append(("t3settings", st.st_mtime_ns, st.st_size))
            except Exception:
                pass
        if "codex" in enabled:
            try:
                st = providers.CODEX_ACTIVE_AUTH.stat()
                parts.append(("codex", st.st_mtime_ns, st.st_size))
            except Exception:
                pass
            for p in providers._codex_shadow_home_auth_files():
                try:
                    st = p.stat()
                    parts.append(("codexshadow:" + p.parent.name, st.st_mtime_ns, st.st_size))
                except Exception:
                    pass
            if providers.T3_CODEX_ROOT.is_dir():
                try:
                    for p in sorted(providers.T3_CODEX_ROOT.glob("*/shadow/auth.json")):
                        try:
                            st = p.stat()
                            parts.append(("t3codex:" + p.parent.parent.name, st.st_mtime_ns, st.st_size))
                        except Exception:
                            pass
                except Exception:
                    pass
        if "opencode" in enabled:
            oc = self._opencode_key_sig()
            if oc is not None:
                parts.append(("opencode", oc))
        if "antigravity" in enabled and providers.T3_ANTIGRAVITY_ROOT.is_dir():
            try:
                for p in sorted(providers.T3_ANTIGRAVITY_ROOT.glob("*/antigravity-acp/antigravity-oauth-token")):
                    try:
                        st = p.stat()
                        parts.append((p.parent.parent.name, st.st_mtime_ns, st.st_size))
                    except Exception:
                        pass
            except Exception:
                pass
        if "claude" in enabled:
            try:
                st = providers.CLAUDE_CREDS.stat()
                parts.append(("claude", st.st_mtime_ns, st.st_size))
            except Exception:
                pass
        return tuple(parts) if parts else None

    def _poll_loop(self):
        time.sleep(3)
        last_poll = time.monotonic()
        last_sig = self._auth_sig()
        while not self.stop_event.wait(WATCH_INTERVAL_SEC):
            now = time.monotonic()
            sig = self._auth_sig()
            auth_changed = sig is not None and sig != last_sig
            if auth_changed:
                last_sig = sig
            expired_retry = (
                (now - last_poll) >= EXPIRED_RESET_RETRY_SEC
                and _has_expired_blocked_window(self.latest_state)
            )
            if auth_changed or expired_retry or (now - last_poll) >= POLL_INTERVAL_SEC:
                last_poll = now
                try:
                    state = providers.collect_all(force=False)
                    self._push_to_ui(state)
                except Exception:
                    pass

    def _start_tray(self):
        def on_toggle(icon, item):
            self.toggle_visible()

        def on_compact(icon, item):
            state = self.toggle_compact()
            self._push_to_ui(state)

        def on_refresh(icon, item):
            threading.Thread(target=lambda: self._push_to_ui(providers.collect_all(force=True)), daemon=True).start()

        def make_corner_cb(c):
            return lambda icon, item: self.snap_corner(c)

        def on_startup(icon, item):
            state = self.toggle_startup()
            self._push_to_ui(state)

        def on_notify(icon, item):
            state = self.toggle_notify_on_reset()
            self._push_to_ui(state)

        def on_quit(icon, item):
            self.stop_event.set()
            providers.cancel_codex_login()
            try:
                icon.stop()
            except Exception:
                pass
            if self.window:
                try:
                    self.window.destroy()
                except Exception:
                    pass
            os._exit(0)

        menu = pystray.Menu(
            pystray.MenuItem("Mostrar / Ocultar", on_toggle, default=True),
            pystray.MenuItem("Alternar Compacto / Expandido", on_compact),
            pystray.MenuItem("Atualizar agora", on_refresh),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Encaixar no canto",
                pystray.Menu(
                    pystray.MenuItem("Inferior direito", make_corner_cb("bottom-right")),
                    pystray.MenuItem("Superior direito", make_corner_cb("top-right")),
                    pystray.MenuItem("Inferior esquerdo", make_corner_cb("bottom-left")),
                    pystray.MenuItem("Superior esquerdo", make_corner_cb("top-left")),
                ),
            ),
            pystray.MenuItem(
                "Avisar ao renovar cota",
                on_notify,
                checked=lambda item: bool(self.cfg.get("notify_on_reset", True)),
            ),
            pystray.MenuItem("Iniciar com o Windows", on_startup, checked=lambda item: _is_startup_enabled()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Sair", on_quit),
        )

        self.tray = pystray.Icon("AIQuotas", _create_tray_icon_image(self.cfg.get("theme", "dark")), "AI Quotas", menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def run(self):
        _set_app_user_model_id()
        w, h = self._dims()
        if not self.cfg.get("compact"):
            self._last_expanded_h = h
        x, y = _corner_coords(self.cfg.get("corner", "bottom-right"), w, h)
        _log(f"run() creating window at ({x},{y}) size=({w},{h}) exe={sys.executable}")
        bg = "#111113" if self.cfg.get("theme", "dark") == "dark" else "#F5F5F7"
        self.window = webview.create_window(
            title=self.title,
            url=UI_HTML.as_uri(),
            js_api=JsApi(self),
            width=w,
            height=h,
            min_size=(280, 40),
            x=x,
            y=y,
            frameless=True,
            easy_drag=False,
            resizable=True,
            on_top=bool(self.cfg.get("always_on_top", True)),
            background_color=bg,
        )
        def on_shown():
            _log(f"event: shown hwnd={_find_window_hwnd(self.title)}")
            _apply_win11_polish(
                self.title,
                bool(self.cfg.get("always_on_top", True)),
                self.cfg.get("theme", "dark"),
                show=self.visible,
            )

        self.window.events.shown += on_shown
        self.window.events.loaded += lambda: _log(f"event: loaded hwnd={_find_window_hwnd(self.title)}")
        self.window.events.closing += lambda: _log("event: closing")
        self.window.events.closed += lambda: _log("event: closed")

        def on_loaded():
            try:
                _log("on_loaded() start")
                time.sleep(0.15)
                _apply_win11_polish(
                    self.title,
                    bool(self.cfg.get("always_on_top", True)),
                    self.cfg.get("theme", "dark"),
                )
                _log(f"on_loaded() after polish hwnd={_find_window_hwnd(self.title)}")
                self._start_tray()
                _log("on_loaded() tray started")
                threading.Thread(target=self._watch_show_event, daemon=True).start()
                threading.Thread(target=self._poll_loop, daemon=True).start()
            except Exception:
                _log("on_loaded() exception:\n" + traceback.format_exc())

        try:
            ico = _icon_path(self.cfg.get("theme", "dark"))
            webview.start(
                on_loaded,
                gui="edgechromium",
                debug=False,
                icon=str(ico) if ico.exists() else None,
            )
            _log("webview.start() returned normally")
        except Exception:
            _log("webview.start() exception:\n" + traceback.format_exc())


if __name__ == "__main__":
    _log(f"__main__ start argv={sys.argv}")
    mutex = _ensure_single_instance()
    if mutex is None:
        _log("single_instance mutex already held, signaling existing window")
        _signal_existing_instance("AI Quotas")
        sys.exit(0)
    ctrl = WidgetController()
    ctrl.run()
