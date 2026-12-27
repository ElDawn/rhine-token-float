# -*- coding: utf-8 -*-
"""
WorkBuddy floating panel (Tkinter, Windows).

Shows:
  - today's consumed credits (summed per request, using the UUIDv7 timestamps
    in credit_json) / credits since this WorkBuddy launch
  - subscription-plan usage (used credits / total credits in plan_quota.json)
  - per-session TPS (tokens per second, from per-session token changes)
  - current-session summary (title, status, model, task progress if any)
  - a compact taskbar strip with credits + TPS

Data sources:
  - ~/.workbuddy-ai/workbuddy.db  (session_usage, sessions)
  - ~/.workbuddy-ai/tasks/<session_id>/*.json  (task progress; optional)
  - ./plan_quota.json  (total_credits / optional used_credits override)

Poll: 250 ms.
"""

import base64
import ctypes
from ctypes import wintypes
import datetime
import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request

DB_PATH = os.path.expanduser(r"~/.workbuddy-ai/workbuddy.db")
TASKS_DIR = os.path.expanduser(r"~/.workbuddy-ai/tasks")
PLAN_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plan_quota.json")

# Official WorkBuddy credits: token lives (encrypted) in the desktop auth file,
# balance comes from the billing API (same pipeline as dsh-connect-workbuddy).
WB_AUTH_PATH = os.path.expanduser(r"~/.workbuddy/auth/workbuddy-desktop.info")
WB_AUTH_OLD_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), r"CodeBuddyExtension\Data\Public\auth\workbuddy-desktop.info"
)
# 5.7.x+ global app writes workbuddy-desktop-ai.info next to the CN file;
# both are live sign-ins (different accounts), so probe both by region.
WB_AUTH_AI_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), r"CodeBuddyExtension\Data\Public\auth\workbuddy-desktop-ai.info"
)
WB_AUTH_ORDER = [WB_AUTH_AI_PATH, WB_AUTH_PATH, WB_AUTH_OLD_PATH]
WB_BILLING_CN = "https://www.codebuddy.cn"
WB_BILLING_GLOBAL = "https://www.workbuddy.ai"
CREDITS_REFRESH_S = 30.0

W, H = 384, 328
RADIUS = 18
POLL_MS = 250

# Transparent-background rendering key for layered windows (magenta-ish,
# far away from any colour used by the panel or the taskbar).
TRANSPARENT_KEY = 0x00FF00FF
TRANSPARENT_KEY_HEX = "#ff00ff"
RATE_WINDOW = 60.0

MINI_W, MINI_H = 276, 34

TRANSPARENT = "#010203"
CARD_BG = "#0f1421"
CARD_BORDER = "#252f44"
SECTION_BG = "#0d131b"
TEXT = "#f2f5fb"
MUTED = "#8b96ad"
DIM = "#5b6579"
ACCENT = "#b9a7ff"
ACCENT_DEEP = "#6f5cf5"
TRACK = "#1e2638"
MINT = "#5eead4"
DIVIDER = "#1c2434"
WARN_FROM = "#ffb05c"
WARN_TO = "#ff6b6b"
SPARK_FILL = "#1a2140"
PILL_BG = "#18223a"
PILL_LIVE_BG = "#10302d"
SPARK_SAMPLES = 40

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class BLENDFUNCTION(ctypes.Structure):
    """4-byte BLENDFUNCTION for UpdateLayeredWindow (ULW_ALPHA).

    Must be the full struct: passing a single byte made ULW read 3 bytes of
    garbage for BlendFlags/SourceConstantAlpha/AlphaFormat, return success and
    still never compose the surface (invisible strip).
    """

    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


def setup_win32_prototypes():
    u = ctypes.windll.user32
    g = ctypes.windll.gdi32
    k = ctypes.windll.kernel32

    u.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    u.CreateWindowExW.restype = wintypes.HWND
    k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    k.GetModuleHandleW.restype = wintypes.HMODULE
    u.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    u.SetWindowLongPtrW.restype = ctypes.c_void_p
    u.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.CallWindowProcW.restype = ctypes.c_ssize_t
    u.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_byte, wintypes.DWORD]
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u.SetWindowPos.restype = wintypes.BOOL
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.DestroyWindow.argtypes = [wintypes.HWND]
    u.IsWindow.argtypes = [wintypes.HWND]
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    u.FindWindowW.restype = wintypes.HWND
    u.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    u.FindWindowExW.restype = wintypes.HWND
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    u.GetParent.argtypes = [wintypes.HWND]
    u.GetParent.restype = wintypes.HWND
    u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    u.SetForegroundWindow.argtypes = [wintypes.HWND]
    u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.PeekMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    u.InvalidateRect.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.BOOL]
    u.BeginPaint.argtypes = [wintypes.HWND, ctypes.c_void_p]
    u.BeginPaint.restype = wintypes.HDC
    u.EndPaint.argtypes = [wintypes.HWND, ctypes.c_void_p]
    u.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
    u.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u.GetSysColor.argtypes = [ctypes.c_int]
    u.GetSysColor.restype = wintypes.DWORD

    g.CreateSolidBrush.argtypes = [wintypes.DWORD]
    g.CreateSolidBrush.restype = wintypes.HBRUSH
    g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    g.SelectObject.restype = wintypes.HGDIOBJ
    g.CreateFontW.argtypes = [ctypes.c_int] * 13 + [wintypes.LPCWSTR]
    g.CreateFontW.restype = wintypes.HFONT
    g.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    g.SetTextColor.argtypes = [wintypes.HDC, wintypes.DWORD]
    g.CreateCompatibleDC.argtypes = [wintypes.HDC]
    g.CreateCompatibleDC.restype = wintypes.HDC
    g.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    g.CreateDIBSection.restype = wintypes.HBITMAP
    g.DeleteDC.argtypes = [wintypes.HDC]
    g.GdiFlush.argtypes = []
    g.GdiFlush.restype = wintypes.BOOL

    u.GetDC.argtypes = [wintypes.HWND]
    u.GetDC.restype = wintypes.HDC
    u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    u.UpdateLayeredWindow.argtypes = [
        wintypes.HWND, wintypes.HDC, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.HDC, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    u.UpdateLayeredWindow.restype = wintypes.BOOL


def rounded_coords(x1, y1, x2, y2, r):
    w = x2 - x1
    h = y2 - y1
    rr = min(r, w / 2, h / 2)
    return [
        x1 + rr, y1,
        x1 + rr, y1,
        x2 - rr, y1,
        x2 - rr, y1,
        x2, y1,
        x2, y1 + rr,
        x2, y1 + rr,
        x2, y2 - rr,
        x2, y2 - rr,
        x2, y2,
        x2 - rr, y2,
        x2 - rr, y2,
        x1 + rr, y2,
        x1 + rr, y2,
        x1, y2,
        x1, y2 - rr,
        x1, y2 - rr,
        x1, y1 + rr,
        x1, y1 + rr,
        x1, y1,
        x1 + rr, y1,
    ]


def round_rect(canvas, x1, y1, x2, y2, r, **kwargs):
    return canvas.create_polygon(rounded_coords(x1, y1, x2, y2, r), smooth=True, **kwargs)


def _hex_to_rgb(color):
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def mix(c1, c2, t):
    """Blend two #rrggbb colours (t=0 -> c1, t=1 -> c2)."""
    t = min(1.0, max(0.0, t))
    a, b = _hex_to_rgb(c1), _hex_to_rgb(c2)
    return "#%02x%02x%02x" % tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def truncate(text, limit):
    text = (text or "未命名会话").strip()
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def get_app_start_ms():
    ps = (
        "$p = Get-Process WorkBuddyAI-app -ErrorAction SilentlyContinue "
        "| Sort-Object StartTime | Select-Object -First 1; "
        "if ($p) { (New-Object System.DateTimeOffset $p.StartTime).ToUnixTimeMilliseconds() }"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps],
            stderr=subprocess.DEVNULL,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int(out.decode("utf-8", "ignore").strip())
    except Exception:
        return None


def sum_credits(credit_json):
    try:
        d = json.loads(credit_json or "{}")
    except Exception:
        return 0.0
    if not isinstance(d, dict):
        return 0.0
    total = 0.0
    for v in d.values():
        try:
            total += float(v)
        except Exception:
            pass
    return total


def credit_entry_ts(key):
    """Timestamp (unix ms) of one credit_json entry, or None.

    The keys are UUIDv7 request ids: the first 48 bits (12 hex chars) are the
    request's unix-ms timestamp. That lets us attribute credits to a calendar
    day exactly, instead of guessing from the session's last update time.
    """
    try:
        ts = int(str(key).replace("-", "")[:12], 16)
    except Exception:
        return None
    # Guard against ids that merely look hex: 2020-01-01 .. now + 1 day.
    if not 1577836800000 <= ts <= time.time() * 1000 + 86400000:
        return None
    return ts


def _wb_running_exe():
    """Path of a running WorkBuddy desktop exe (for the at-rest key)."""
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        ]
        k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.Process32FirstW.restype = wintypes.BOOL
        k.Process32NextW.restype = wintypes.BOOL

        snap = k.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return None
        try:
            found = []
            e = PROCESSENTRY32W()
            e.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                name = (e.szExeFile or "").lower()
                if name.endswith(".exe") and "workbuddy" in name:
                    h = k.OpenProcess(0x1000, False, e.th32ProcessID)
                    if h:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            n = wintypes.DWORD(1024)
                            if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) and os.path.exists(buf.value):
                                found.append(buf.value)
                        finally:
                            k.CloseHandle(h)
                ok = k.Process32NextW(snap, ctypes.byref(e))
            return found[0] if found else None
        finally:
            k.CloseHandle(snap)
    except Exception:
        return None


def _wb_lp(text):
    b = text.encode("utf-8")
    return struct.pack(">I", len(b)) + b


def _wb_key(exe):
    src = (
        "try{process.stdout.write(process._linkedBinding('electron_browser_workbuddy_storage').loggerGet())}"
        "catch(e){process.exitCode=3;process.stderr.write(String(e&&e.message||e))}"
    )
    env = dict(os.environ, ELECTRON_RUN_AS_NODE="1")
    out = subprocess.run(
        [exe, "-e", src], env=env, capture_output=True, timeout=20, creationflags=0x08000000,
    )
    if out.returncode != 0:
        return None
    payload = json.loads(out.stdout.decode("utf-8", "ignore"))
    secret = payload.get("atRestSecretKey")
    if not isinstance(secret, str) or not secret:
        return None
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _wb_open_field(field, key):
    """Open a `{$wbEncrypted:1, envelope}` field (AES-256-GCM)."""
    if isinstance(field, str):
        return field
    if not isinstance(field, dict) or not isinstance(field.get("envelope"), str):
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        env = json.loads(base64.b64decode(field["envelope"]))
        key_id = hashlib.sha256(key).hexdigest()[:16]
        if env.get("keyId") != key_id:
            return None
        aad = (
            b"WB-AAD\0" + bytes([1]) + _wb_lp("WBEV1") + _wb_lp("sym-v1")
            + struct.pack(">I", env["suite"]) + _wb_lp(env["keyId"]) + bytes([2, 0, 0])
        )
        pt = AESGCM(key).decrypt(
            base64.b64decode(env["nonce"]),
            base64.b64decode(env["ciphertext"]) + base64.b64decode(env["authTag"]),
            aad,
        )
        return pt.decode("utf-8")
    except Exception:
        return None


def _wb_header_value(value):
    # urllib headers are latin-1/ASCII; request headers here only carry ASCII.
    try:
        return value.encode("ascii").decode("ascii")
    except Exception:
        return value.encode("utf-8").decode("latin-1")


def _wb_post(base, path, body, token, account):
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy/5.13.4",
        "X-Requested-With": "XMLHttpRequest",
        "X-CodeBuddy-Request": "1",
        "Accept-Language": "zh-CN",
        "Origin": base,
        "Referer": base + "/",
        "X-Agent-Purpose": "conversation",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Version": "5.13.4",
        "X-Product": "WorkBuddy",
    }
    if account.get("uid"):
        headers["X-User-Id"] = account["uid"]
    if account.get("enterpriseId"):
        headers["X-Enterprise-Id"] = headers["X-Tenant-Id"] = account["enterpriseId"]
    if account.get("domain"):
        headers["X-Domain"] = account["domain"]
    headers = {k: _wb_header_value(v) for k, v in headers.items() if isinstance(v, str) and v}
    req = urllib.request.Request(base + path, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _wb_parse_date(raw):
    if isinstance(raw, (int, float)) and raw > 1000000000000:
        return float(raw)
    if isinstance(raw, str) and raw:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return time.mktime(time.strptime(raw, fmt))
            except Exception:
                pass
    return None


def _wb_parse_credits(env, enterprise=False):
    """Parse the billing envelope into {total, packages, monthly, expiringSoon}."""
    if not isinstance(env, dict) or env.get("code") != 0:
        return None
    data = env.get("data")
    if not isinstance(data, dict):
        return None
    now = time.time()
    if enterprise:
        inner = data.get("Data") if isinstance(data.get("Data"), dict) else data
        limit = inner.get("limitNum") if isinstance(inner.get("limitNum"), (int, float)) else None
        used = inner.get("credit") if isinstance(inner.get("credit"), (int, float)) else None
        if limit is None or used is None:
            return None
        remain = max(0.0, float(limit) - float(used))
        return {
            "total": remain,
            "packages": [{"name": "企业积分", "remain": remain, "size": float(limit), "monthly": True}],
            "monthly": {"remain": remain, "size": float(limit)},
        }
    inner = (data.get("Response") or {}).get("Data") if isinstance(data.get("Response"), dict) else None
    accounts = inner.get("Accounts") if isinstance(inner, dict) else None
    if not isinstance(accounts, list):
        return None

    def number(acct, key):
        v = acct.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0

    def precise(acct, key):
        raw = acct.get(key + "Precise")
        if isinstance(raw, str) and raw:
            try:
                return float(raw)
            except Exception:
                pass
        elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return number(acct, key)

    total = 0.0
    packages = []
    for acct in accounts:
        if not isinstance(acct, dict):
            continue
        unit_raw = acct.get("CapacityUnit")
        has_unit = isinstance(unit_raw, str) and unit_raw.strip() != ""
        unit = unit_raw.strip().lower() if has_unit else ""
        if has_unit and unit not in ("credits", "credit"):
            continue
        sub = acct.get("SubProductCode")
        if not has_unit and isinstance(sub, str) and "resource_points" in sub.lower():
            continue
        # CN monthly resource = CapacityType 4; global subscription plans
        # (Pro subscription + version gift pack) = CapacityType 2.
        monthly = acct.get("CapacityType") in (2, 4)
        size = precise(acct, "CycleCapacitySize") or precise(acct, "CapacitySize")
        has_cycle = "CycleCapacityRemain" in acct or "CycleCapacityRemainPrecise" in acct
        remain = precise(acct, "CycleCapacityRemain" if has_cycle else "CapacityRemain")
        remain = max(0.0, remain)
        if not monthly:
            expires = _wb_parse_date(acct.get("ExpiredTime"))
            if remain <= 0 or (expires is not None and expires <= now):
                continue
        total += remain
        packages.append({
            "name": acct.get("PackageName") if isinstance(acct.get("PackageName"), str) else "(unnamed)",
            "remain": remain, "size": size, "monthly": monthly,
        })
    monthly_pkg = None
    monthly_list = [p for p in packages if p["monthly"]]
    if monthly_list:
        monthly_pkg = {
            "remain": sum(p["remain"] for p in monthly_list),
            "size": sum(p["size"] for p in monthly_list),
            "name": monthly_list[0]["name"],
        }
    return {"total": total, "packages": packages, "monthly": monthly_pkg}


def fetch_workbuddy_credits():
    """Read the token from the desktop auth file and ask the billing API."""
    # The global desktop (www.workbuddy.ai) writes workbuddy-desktop-ai.info;
    # the CN one writes workbuddy-desktop.info. Prefer whichever exists.
    path = next((p for p in WB_AUTH_ORDER if p and os.path.exists(p)), None)
    if path is None:
        return None
    doc = json.load(open(path, "r", encoding="utf-8"))
    auth = doc.get("auth") if isinstance(doc.get("auth"), dict) else doc
    account = doc.get("account") if isinstance(doc.get("account"), dict) else {}
    token = auth.get("accessToken")
    if isinstance(token, dict):
        exe = _wb_running_exe()
        if not exe:
            return None
        key = _wb_key(exe)
        if key is None:
            return None
        token = _wb_open_field(token, key)
    if not isinstance(token, str) or not token:
        return None
    domain = (auth.get("domain") or "").strip().lower()
    region = "global" if domain == "workbuddy.ai" or domain.endswith(".workbuddy.ai") else "cn"
    base = WB_BILLING_GLOBAL if region == "global" else WB_BILLING_CN
    ent = account.get("enterpriseId")
    if isinstance(ent, str) and ent:
        try:
            env = _wb_post(base, "/billing/meter/get-enterprise-user-usage", {}, token, account)
        except Exception:
            return None
        parsed = _wb_parse_credits(env, enterprise=True)
        if parsed is None:
            return None
        return parsed
    now = time.localtime()
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", t)
    end = time.localtime(time.time() + 365 * 101 * 24 * 3600)
    body = {
        "PageNumber": 1, "PageSize": 100, "ProductCode": "p_tcaca", "Status": [0, 3],
        "PackageEndTimeRangeBegin": fmt(now), "PackageEndTimeRangeEnd": fmt(end),
    }
    try:
        env = _wb_post(base, "/v2/billing/meter/get-user-resource", body, token, account)
    except Exception:
        return None
    return _wb_parse_credits(env)


class CreditFloat:
    def __init__(self):
        self.app_start_ms = get_app_start_ms() or self._midnight_ms()

        # Per-session TPS state: session_id -> {used, events, started}
        self.tps_state = {}
        # 1 Hz samples of the summed TPS, drawn as the header sparkline.
        self.tps_hist = []
        self._spark_t = 0.0
        self._tps_total = 0.0
        self._ring_key = None
        self._prog_key = None

        # Data snapshot
        self.usage_rows = []
        self.sessions = {}
        self.current_session_id = None
        self.today_credits = 0.0
        self.since_open_credits = 0.0
        self.plan_total = None
        self.plan_used = 0.0
        self.plan_pct = None

        # Official billing credits, filled by the background thread below.
        self.credits_info = None
        self.credits_updated_at = 0.0

        self.u = ctypes.windll.user32
        try:
            self.u.SetProcessDPIAware()
        except Exception:
            pass
        try:
            self.S = self.u.GetDpiForSystem() / 96.0
        except Exception:
            self.S = 1.0
        self.Wp = int(round(W * self.S))
        self.Hp = int(round(H * self.S))
        self.mini_w = int(round(MINI_W * self.S))
        self.mini_h = int(round(MINI_H * self.S))
        self.mini_embedded = True
        self._mini_pos_key = None

        self._pending_menu = None
        self.root = tk.Tk()
        self.root.overrideredirect(True)
        # Main card: an opaque rounded rectangle. Transparency is done by the
        # rounded polygon + matching window background, never by colour keying
        # (colorkey leaves purple anti-aliasing fringes around the rounded edge).
        self.root.configure(bg=TRANSPARENT)
        self.root.attributes("-topmost", True)

        self.sw = self.root.winfo_screenwidth()
        self.sh = self.root.winfo_screenheight()
        m = int(round(24 * self.S))
        self.x = self.sw - self.Wp - m
        self.y = m
        self.root.geometry(f"{self.Wp}x{self.Hp}+{self.x}+{self.y}")

        self.canvas = tk.Canvas(
            self.root, width=self.Wp, height=self.Hp, bg=TRANSPARENT,
            highlightthickness=0, bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        setup_win32_prototypes()
        self.g = ctypes.windll.gdi32
        self.k = ctypes.windll.kernel32
        self.native_hwnd = 0
        self.native_old_proc = None
        self.native_proc_ref = None
        self.native_font = self.g.CreateFontW(
            -int(round(13 * self.S)), 0, 0, 0, 600, 0, 0, 0, 1, 7, 0, 5, 0, "Microsoft YaHei UI"
        )
        # Per-pixel-alpha (premultiplied) strip surface: a 32-bit DIB that
        # WM_PAINT renders into; UpdateLayeredWindow pushes it to the taskbar.
        self.native_dib_dc = None
        self.native_dib_bitmap = None
        self.native_dib_old = None
        self.native_dib_bits = None
        self.native_screen_dc = None
        self.native_lwa_blend = BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
        self._native_ticks = 0

        self._mini_text = "今日消耗 0.0  ·  TPS 0.0"
        self._mini_text_color = 0x00F9F3F0
        self._mini_dot_on = False
        self._build_main()
        self.canvas.scale("all", 0, 0, self.S, self.S)
        self.mini_visible = True
        self._build_mini()
        self._bind_events()
        if not self.mini_embedded:
            self._destroy_mini()
            self._make_mini_floating()
        self._credits_thread = threading.Thread(target=self._credits_loop, daemon=True)
        self._credits_thread.start()
        self._poll()

    def _credits_loop(self):
        """Background loop: fetch the official credits every CREDITS_REFRESH_S.

        Never touches Tk from here: only self.credits_info is published, and
        the UI reads it in _render.
        """
        while True:
            try:
                info = fetch_workbuddy_credits()
            except Exception:
                info = None
            if info is not None:
                self.credits_info = info
                self.credits_updated_at = time.time()
            time.sleep(CREDITS_REFRESH_S)

    @staticmethod
    def _midnight_ms():
        now = datetime.datetime.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(midnight.timestamp() * 1000)

    def f(self, name, neg_px):
        return (name, -int(round(-neg_px * self.S)))

    def _px(self, v):
        """Logical px -> device px (canvas.scale handles positions, not widths)."""
        return max(1, int(round(v * self.S)))

    def _set_round(self, item, x1, y1, x2, y2, r):
        self.canvas.coords(item, *[v * self.S for v in rounded_coords(x1, y1, x2, y2, r)])

    # ---------------------------------------------------------------- UI
    def _build_main(self):
        c = self.canvas
        round_rect(c, 1, 1, W - 1, H - 1, RADIUS, fill=CARD_BG, outline=CARD_BORDER, width=1)

        # Header
        c.create_oval(20, 15, 26, 21, fill=ACCENT, outline="")
        c.create_text(
            34, 18, anchor="w", text="WORKBUDDY 实时面板",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )
        self.close_id = c.create_text(
            W - 20, 18, anchor="e", text="×",
            font=self.f("Segoe UI", -17), fill=DIM,
        )

        # Credits block (left: numbers, right: monthly ring)
        c.create_text(
            22, 42, anchor="w", text="今日消耗",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )
        self.today_id = c.create_text(
            20, 50, anchor="nw", text="0.0",
            font=self.f("Segoe UI Semibold", -32), fill=TEXT,
        )
        self.since_open_id = c.create_text(
            22, 98, anchor="w", text="本次打开以来 +0.0",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )

        cx, cy, r = W - 46, 70, 24
        self.ring_box = (cx - r, cy - r, cx + r, cy + r)
        c.create_arc(
            cx - r, cy - r, cx + r, cy + r, start=0, extent=359.9, style="arc",
            outline=TRACK, width=self._px(7),
        )
        # 60 six-degree slices: recoloured per render to fake a gradient ring.
        self.ring_seg_ids = []
        for k in range(60):
            self.ring_seg_ids.append(
                c.create_arc(
                    cx - r, cy - r, cx + r, cy + r, start=90 - k * 6, extent=-6.6,
                    style="arc", outline=TRACK, width=self._px(7),
                )
            )
        self.ring_pct_id = c.create_text(
            cx, cy, anchor="center", text="--",
            font=self.f("Segoe UI Semibold", -13), fill=TEXT,
        )

        self.plan_label_id = c.create_text(
            22, 114, anchor="w", text="已用 -- / --",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )
        self.plan_use_id = c.create_text(
            W - 22, 114, anchor="e", text="余额 --",
            font=self.f("Microsoft YaHei UI", -11), fill=ACCENT,
        )

        c.create_line(20, 130, W - 20, 130, fill=DIVIDER, width=1)

        # Per-session TPS rows + header sparkline
        c.create_text(
            22, 143, anchor="w", text="会话 TPS",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )
        self.tps_total_id = c.create_text(
            76, 143, anchor="w", text="近 60s · 合计 0.0",
            font=self.f("Microsoft YaHei UI", -11), fill=DIM,
        )
        self.spark_box = (W - 22 - 66, 136, W - 22, 150)
        self.spark_area_id = c.create_polygon(0, 0, 0, 0, 0, 0, fill=SPARK_FILL, outline="")
        self.spark_id = c.create_line(0, 0, 0, 0, fill=ACCENT, width=self._px(1.5))

        self.row_dot_ids = []
        self.row_title_ids = []
        self.row_tps_ids = []
        for i in range(3):
            y = 164 + i * 21
            self.row_dot_ids.append(
                c.create_oval(22, y - 2.5, 27, y + 2.5, fill=DIM, outline="")
            )
            self.row_title_ids.append(
                c.create_text(
                    34, y, anchor="w", text="",
                    font=self.f("Microsoft YaHei UI", -12), fill=TEXT,
                )
            )
            self.row_tps_ids.append(
                c.create_text(
                    W - 22, y, anchor="e", text="",
                    font=self.f("Segoe UI Semibold", -12), fill=DIM,
                )
            )

        c.create_line(20, 224, W - 20, 224, fill=DIVIDER, width=1)

        # Current-session summary
        c.create_text(
            22, 237, anchor="w", text="当前会话摘要",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )
        self.pill_id = round_rect(c, W - 22 - 54, 227, W - 22, 247, 10, fill=PILL_BG, outline="")
        self.sum_status_id = c.create_text(
            W - 22 - 27, 237, anchor="center", text="--",
            font=self.f("Microsoft YaHei UI", -10), fill=DIM,
        )
        self.sum_title_id = c.create_text(
            22, 258, anchor="w", text="--",
            font=self.f("Microsoft YaHei UI", -13), fill=TEXT,
        )
        self.sum_sub_id = c.create_text(
            22, 277, anchor="w", text="模型 -- · -- 更新",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )
        self.sum_prog_id = c.create_text(
            22, 296, anchor="w", text="进度 --",
            font=self.f("Microsoft YaHei UI", -11), fill=MUTED,
        )
        round_rect(c, 22, 306, W - 22, 310, 2, fill=TRACK, outline="")
        self.prog_bar_id = round_rect(c, 22, 306, 24, 310, 2, fill=MINT, outline="")

    def _build_mini(self):
        self.mini = None
        self.mini_canvas = None
        self.native_hwnd = 0
        if self.mini_embedded:
            if not self._make_mini_native():
                self.mini_embedded = False
                self._make_mini_floating()
        else:
            self._make_mini_floating()

    def _native_wnd_proc(self, hwnd, msg, wp, lp):
        try:
            if msg == 0x000F:  # WM_PAINT
                # Note: UpdateLayeredWindow is NOT called from WM_PAINT. The
                # taskbar (DirectComposition) re-composes its children from the
                # layered surface and a ULW call inside WM_PAINT does not
                # survive that; the poll loop pushes the DIB after each paint.
                self._paint_native_strip()
                ps = ctypes.create_string_buffer(128)
                hdc = self.u.BeginPaint(hwnd, ps)
                self.u.EndPaint(hwnd, ps)
                return 0
            if msg == 0x0014:  # WM_ERASEBKGND
                return 1
            if msg == 0x0205:  # WM_RBUTTONUP
                # Do not touch Tk here: this callback runs on the taskbar's window
                # procedure (GIL held); the Tk poll loop picks the request up.
                pt = wintypes.POINT()
                self.u.GetCursorPos(ctypes.byref(pt))
                self._pending_menu = (pt.x, pt.y)
                return 0
        except Exception:
            return 0
        if self.native_old_proc:
            return self.u.CallWindowProcW(self.native_old_proc, hwnd, msg, wp, lp)
        return 0

    def _anchor_screen_xy(self, hwnd, pt):
        """Fill pt with the strip's absolute screen position, anchored to the
        tray area left of the notification icons (same rule as
        _position_mini_embedded, independent of the window rect because ULW
        moves taskbar children on its own)."""
        tray = self.u.FindWindowW("Shell_TrayWnd", None)
        trn = self.u.FindWindowExW(tray, None, "TrayNotifyWnd", None) if tray else 0
        tr = self._rect(tray)
        trn_rect = self._rect(trn) if trn else None
        tray_h = tr.bottom - tr.top
        width = self.mini_w
        right_edge = trn_rect.left if trn_rect else tr.right
        x_screen = right_edge - width - int(round(10 * self.S))
        x_screen = max(tr.left + 8, x_screen)
        y_screen = tr.top + (tray_h - self.mini_h) // 2
        pt.x, pt.y = int(x_screen), int(y_screen)

    def _create_dib(self, width, height):
        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height          # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0           # BI_RGB
        bits = ctypes.c_void_p()
        memdc = self.g.CreateCompatibleDC(None)
        bmp = self.g.CreateDIBSection(memdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not memdc or not bmp or not bits.value:
            return None
        old = self.g.SelectObject(memdc, bmp)
        return memdc, bmp, old, bits.value

    def _paint_native_strip(self):
        if not self.native_dib_dc or not self.native_dib_bits:
            return False
        w, h = self.mini_w, self.mini_h
        size = w * h * 4
        # Premultiplied BGRA, fully transparent.
        ctypes.memset(self.native_dib_bits, 0, size)
        dot = wintypes.RECT(14, (h - 9) // 2, 23, (h - 9) // 2 + 9)
        r, g, b = 0xB9, 0xA7, 0xFF
        self._fill_premul_rect(self.native_dib_bits, dot, r, g, b, 255)
        memdc = self.native_dib_dc
        old_font = self.g.SelectObject(memdc, self.native_font)
        self.g.SetBkMode(memdc, 1)
        tr = wintypes.RECT(32, 0, w - 8, h)
        # NOTE: DrawText with glyph antialiasing writes *garbage* alpha into
        # a zero-A 32bpp DIB (measured: alpha stayed 0 for every glyph pixel,
        # so ULW showed nothing at all). Draw the glyphs opaque (no
        # antialiasing -> every glyph pixel arrives as "colour + A=255"), then
        # derive the per-pixel coverage alpha ourselves from the luminance of
        # the rendered glyph (see _premultiply_text_layer).
        r, g, b = (self._mini_text_color & 0xFF, (self._mini_text_color >> 8) & 0xFF, (self._mini_text_color >> 16) & 0xFF)
        self.g.SetTextColor(memdc, 0x00FFFFFF)
        self.u.DrawTextW(memdc, self._mini_text, len(self._mini_text), ctypes.byref(tr), 0x4 | 0x20 | 0x800 | 0x1000)
        self.g.SelectObject(memdc, old_font)
        self.g.GdiFlush()
        # DrawText's ClearType/GDI blends into the (zeroed) DIB as white/grey
        # text; flatten it into premultiplied white so ULW_ALPHA edges stay clean.
        self._premultiply_text_layer(self.native_dib_bits, dot.left, dot.top, dot.right, dot.bottom)
        return True

    def _fill_premul_rect(self, bits, rect, r, g, b, a):
        """Paint an opaque premultiplied BGRA rectangle into the DIB."""
        w = self.mini_w
        span = rect.right - rect.left
        pixel = bytes((b & 0xFF, g & 0xFF, r & 0xFF, a & 0xFF))
        row_bytes = pixel * span
        for y in range(rect.top, rect.bottom):
            ctypes.memmove(bits + (y * w + rect.left) * 4, row_bytes, len(row_bytes))

    def _premultiply_text_layer(self, bits, dot_l, dot_t, dot_r, dot_b):
        """Turn the opaque white glyph pixels into premultiplied BGRA text.

        DrawTextW (with NO antialiasing) writes white glyph pixels with
        A=255 and leaves the background untouched; GDI's antialiased path is
        unusable here because it writes A=0 for every glyph pixel in a zeroed
        32bpp DIB (observed: ULW then shows nothing). Coverage is therefore
        recovered from the glyph luminance itself (white -> alpha = coverage)
        and RGB are recoloured to the taskbar text colour, premultiplied by
        that alpha. Pixels inside the dot rectangle are left alone.
        """
        w, h = self.mini_w, self.mini_h
        tr, tg, tb = (
            self._mini_text_color & 0xFF,
            (self._mini_text_color >> 8) & 0xFF,
            (self._mini_text_color >> 16) & 0xFF,
        )
        buf = (ctypes.c_ubyte * (w * h * 4)).from_address(bits)
        for y in range(h):
            row = y * w
            for x in range(40, w):          # skip the dot (x < 40)
                if dot_l <= x < dot_r and dot_t <= y < dot_b:
                    continue
                i = (row + x) * 4
                lum = (buf[i] * 299 + buf[i + 1] * 587 + buf[i + 2] * 114) // 1000
                if lum == 0:
                    continue
                a = lum                         # white glyph pixel -> coverage
                buf[i] = (tb * a + 127) // 255
                buf[i + 1] = (tg * a + 127) // 255
                buf[i + 2] = (tr * a + 127) // 255
                buf[i + 3] = a

    def _make_mini_native(self):
        self._destroy_mini()
        tray = self.u.FindWindowW("Shell_TrayWnd", None)
        if not tray:
            return False
        inst = self.k.GetModuleHandleW(None)
        # Top-level WS_POPUP, not a taskbar child: UpdateLayeredWindow does not
        # render reliably for OWNERLESS children of Shell_TrayWnd (Win11
        # taskbar is DirectComposition; the layered surface was accepted by ULW
        # but never composed). A top-level layered popup anchored over the tray
        # area does compose; the poll loop re-anchors it like before.
        hwnd = self.u.CreateWindowExW(
            0x00080080 | 0x00000008,  # WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            "STATIC", "", 0x80000000 | 0x02000000,  # WS_POPUP | WS_CLIPSIBLINGS
            0, 0, self.mini_w, self.mini_h, 0, 0, inst, None,
        )
        # Not topmost: placed at the bottom of the z-order; the taskbar paints
        # above but does not cover the tray area, so the popup stays visible.
        if not hwnd:
            return False
        self.native_proc_ref = WNDPROC(self._native_wnd_proc)
        self.native_old_proc = self.u.SetWindowLongPtrW(
            hwnd, -4, ctypes.cast(self.native_proc_ref, ctypes.c_void_p)
        )
        dib = self._create_dib(self.mini_w, self.mini_h)
        if not dib:
            self.u.DestroyWindow(hwnd)
            return False
        self.native_dib_dc, self.native_dib_bitmap, self.native_dib_old, self.native_dib_bits = dib
        if not self.native_screen_dc:
            self.native_screen_dc = self.u.GetDC(None)
        self.native_hwnd = hwnd
        self.mini = None
        self.mini_canvas = None
        self.mini_embedded = True
        self.u.SetWindowPos(hwnd, wintypes.HWND(0), 0, 0, self.mini_w, self.mini_h, 0x0010 | 0x0040 | 0x0004 | 0x0020)
        self.u.ShowWindow(hwnd, 5)
        self._position_mini_embedded(force=True)
        self._paint_native_strip()
        self._flush_layered_strip()
        self.u.InvalidateRect(hwnd, None, False)
        if not self.u.IsWindow(hwnd):
            return False
        return True

    def _make_mini_floating(self):
        self._destroy_mini()
        self.mini_embedded = False
        self.mini = tk.Toplevel(self.root)
        self.mini.overrideredirect(True)
        # Floating strip keeps the old card look (colour-key transparency on
        # Tk gives fringed text; opaque strip + taskbar-derived text colour
        # looks clean next to the taskbar).
        self.mini.configure(bg=CARD_BG)
        self.mini.attributes("-topmost", True)

        self.mini_canvas = tk.Canvas(
            self.mini, width=self.mini_w, height=self.mini_h,
            bg=CARD_BG, highlightthickness=0, bd=0,
        )
        self.mini_canvas.pack(fill="both", expand=True)

        c = self.mini_canvas
        c.create_oval(13, 10, 19, 16, fill=ACCENT, outline="")
        self.mini_text_id = c.create_text(
            26, 13, anchor="w", text=self._mini_text,
            font=self.f("Microsoft YaHei UI", -12), fill=TEXT,
        )
        c.scale("all", 0, 0, self.S, self.S)

        self.mini_canvas.bind("<Button-1>", self._on_mini_press)
        self.mini_canvas.bind("<B1-Motion>", self._on_mini_drag)
        self.mini_canvas.bind("<Button-3>", self._show_menu)
        self._position_mini_floating()
        self.mini.update()

    def _make_mini(self):
        self._make_mini_floating()

    def _destroy_mini(self):
        if self.native_hwnd:
            try:
                hwnd = self.native_hwnd
                if self.u.IsWindow(hwnd):
                    if self.native_old_proc:
                        self.u.SetWindowLongPtrW(hwnd, -4, self.native_old_proc)
                    self.u.DestroyWindow(hwnd)
            except Exception:
                pass
        self.native_hwnd = 0
        self.native_old_proc = None
        self.native_proc_ref = None
        if self.native_dib_dc and self.native_dib_bitmap:
            try:
                self.g.SelectObject(self.native_dib_dc, self.native_dib_old)
                self.g.DeleteObject(self.native_dib_bitmap)
                self.g.DeleteDC(self.native_dib_dc)
            except Exception:
                pass
        self.native_dib_dc = None
        self.native_dib_bitmap = None
        self.native_dib_old = None
        self.native_dib_bits = None

        if self.mini is not None:
            try:
                self.mini.destroy()
            except Exception:
                pass
        self.mini = None
        self.mini_canvas = None

    def _rect(self, hwnd):
        r = wintypes.RECT()
        self.u.GetWindowRect(hwnd, ctypes.byref(r))
        return r

    def _position_mini_floating(self):
        if self.mini is None:
            return
        mx = self.sw - self.mini_w - int(round(18 * self.S))
        my = self.sh - self.mini_h - int(round(72 * self.S))
        self.mini_x, self.mini_y = mx, my
        self.mini.geometry(f"{self.mini_w}x{self.mini_h}+{mx}+{my}")

    def _flush_layered_strip(self):
        """Push the current DIB to the compositor at the anchored screen spot."""
        if not (self.native_hwnd and self.native_dib_dc and self.native_screen_dc):
            return
        pt = wintypes.POINT(0, 0)
        self._anchor_screen_xy(self.native_hwnd, pt)
        pt_src = wintypes.POINT(0, 0)
        sz = wintypes.SIZE(self.mini_w, self.mini_h)
        ok = self.u.UpdateLayeredWindow(
            self.native_hwnd, self.native_screen_dc,
            ctypes.byref(pt), ctypes.byref(sz),
            self.native_dib_dc, ctypes.byref(pt_src),
            0, ctypes.byref(self.native_lwa_blend), 0x00000002,  # ULW_ALPHA
        )
        # fallback when UpdateLayeredWindow fails (e.g. window not yet
        # visible/layered state not ready): classic layered attributes.
        if not ok and self.native_dib_dc:
            self.u.SetLayeredWindowAttributes(self.native_hwnd, 0, 255, 0x2)
        self._ulw_last = (ok, pt.x, pt.y, sz.cx, sz.cy)

    def _position_mini_embedded(self, force=False):
        if not self.native_hwnd or not self.u.IsWindow(self.native_hwnd):
            return False
        try:
            tray = self.u.FindWindowW("Shell_TrayWnd", None)
            trn = self.u.FindWindowExW(tray, None, "TrayNotifyWnd", None) if tray else 0
            if not tray:
                return False
            tr = self._rect(tray)
            trn_rect = self._rect(trn) if trn else None
            tray_h = tr.bottom - tr.top
            width = self.mini_w
            height = min(self.mini_h, tray_h - 8)
            right_edge = trn_rect.left if trn_rect else tr.right
            x_screen = right_edge - width - int(round(10 * self.S))
            x_screen = max(tr.left + 8, x_screen)
            y_screen = tr.top + (tray_h - height) // 2

            hwnd = self.native_hwnd
            cur = self._rect(hwnd)
            moved = (
                abs(cur.left - x_screen) > 1
                or abs(cur.top - y_screen) > 1
                or abs((cur.right - cur.left) - width) > 1
                or abs((cur.bottom - cur.top) - height) > 1
            )
            if force or moved:
                # Keep the layered popup at the BOTTOM of the z-order (no
                # TOPMOST / NOZORDER): Win11's taskbar is composed by DWM and
                # a TOPMOST layered popup's UpdateLayeredWindow surface is not
                # painted over the taskbar area (verified by pixel sampling);
                # a normal bottom popup at the same spot shows fine because
                # the taskbar's DirectComposition content has per-pixel alpha.
                self.u.SetWindowPos(
                    hwnd, wintypes.HWND(0), x_screen, y_screen, width, height,
                    0x0010 | 0x0040 | 0x0004,                              # SWP_NOACTIVATE|SHOWWINDOW|SWP_NOZORDER
                )
            return True
        except Exception:
            return False

    def _bind_events(self):
        r = self.root

        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.tag_bind(self.close_id, "<Button-1>", lambda e: r.destroy())
        self.canvas.tag_bind(self.close_id, "<Enter>", lambda e: self.canvas.itemconfigure(self.close_id, fill=TEXT))
        self.canvas.tag_bind(self.close_id, "<Leave>", lambda e: self.canvas.itemconfigure(self.close_id, fill=DIM))

        self.menu = tk.Menu(
            r, tearoff=0, bg="#151b26", fg="#dfe6f3",
            activebackground="#2b3345", activeforeground="#ffffff", bd=0,
        )
        self.menu.add_command(label="隐藏任务栏迷你条", command=self._toggle_mini)
        self.mini_menu_item = self.menu.index("end")
        self.menu.add_command(label="取消任务栏嵌入（浮动）", command=self._toggle_embed)
        self.embed_menu_item = self.menu.index("end")
        self.menu.add_command(label="重置会话 TPS", command=self._reset_tps)
        self.menu.add_command(label="回到右上角", command=self._move_top_right)
        self.menu.add_separator()
        self.menu.add_command(label="退出", command=r.destroy)

        self.canvas.bind("<Button-3>", self._show_menu)

    def _show_menu(self, e):
        self.menu.tk_popup(e.x_root, e.y_root)

    def _on_mini_ctx(self, _event=None):
        pos = self._pending_menu
        self._pending_menu = None
        if not pos:
            return
        try:
            self.menu.tk_popup(pos[0], pos[1])
        except Exception:
            pass

    def _toggle_mini(self):
        if self.mini_visible:
            self._destroy_mini()
            self.mini_visible = False
            label = "显示任务栏迷你条"
        else:
            self.mini_visible = True
            if self.mini_embedded:
                if not self._make_mini_native():
                    self._make_mini_floating()
            else:
                self._make_mini_floating()
            label = "隐藏任务栏迷你条" if self.mini_embedded else "隐藏迷你条"
        self.menu.entryconfigure(self.mini_menu_item, label=label)

    def _toggle_embed(self):
        if self.mini_embedded:
            self._make_mini_floating()
            self.mini_visible = True
            label = "嵌入到任务栏"
        else:
            self.mini_visible = True
            if self._make_mini_native():
                label = "取消任务栏嵌入（浮动）"
            else:
                self._make_mini_floating()
                label = "嵌入到任务栏"
        self.menu.entryconfigure(self.embed_menu_item, label=label)
        if self.mini is not None and self.mini_canvas is not None:
            self.mini_canvas.itemconfigure(self.mini_text_id, text=self._mini_text)

    def _reset_tps(self):
        self.tps_state.clear()
        self.tps_hist = []
        self._spark_t = 0.0

    def _move_top_right(self):
        m = int(round(24 * self.S))
        self.x = self.sw - self.Wp - m
        self.y = m
        self.root.geometry(f"{self.Wp}x{self.Hp}+{self.x}+{self.y}")

    def _on_press(self, e):
        self._drag_dx = e.x_root - self.x
        self._drag_dy = e.y_root - self.y

    def _on_drag(self, e):
        nx = max(0, min(e.x_root - self._drag_dx, self.sw - self.Wp))
        ny = max(0, min(e.y_root - self._drag_dy, self.sh - self.Hp))
        self.x, self.y = nx, ny
        self.root.geometry(f"{self.Wp}x{self.Hp}+{nx}+{ny}")

    def _on_mini_press(self, e):
        if self.mini_embedded:
            return
        self._mini_dx = e.x_root - self.mini_x
        self._mini_dy = e.y_root - self.mini_y

    def _on_mini_drag(self, e):
        if self.mini_embedded:
            return
        nx = max(0, min(e.x_root - self._mini_dx, self.sw - self.mini_w))
        ny = max(0, min(e.y_root - self._mini_dy, self.sh - self.mini_h))
        self.mini_x, self.mini_y = nx, ny
        self.mini.geometry(f"{self.mini_w}x{self.mini_h}+{nx}+{ny}")

    # ------------------------------------------------------------ data
    def _read_db(self):
        if not os.path.exists(DB_PATH):
            return [], {}
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=0.25)
        try:
            usage = con.execute(
                "SELECT session_id, used, size, updated_at, credit_json "
                "FROM session_usage ORDER BY updated_at DESC"
            ).fetchall()
            sessions = {}
            for sid, title, model, status, updated in con.execute(
                "SELECT id, title, model, status, updated_at FROM sessions WHERE deleted_at IS NULL"
            ).fetchall():
                sessions[sid] = {
                    "title": title,
                    "model": model,
                    "status": status,
                    "updated_at": updated or 0,
                }
            return usage, sessions
        finally:
            con.close()

    def _load_plan_config(self):
        default = {"plan_name": "Pro", "total_credits": 2000, "used_credits": None}
        if os.path.exists(PLAN_CONFIG_PATH):
            try:
                with open(PLAN_CONFIG_PATH, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if isinstance(cfg, dict):
                    default.update(cfg)
            except Exception:
                pass
        return default

    def _update_tps_state(self, usage_rows, now):
        active = set()
        for sid, used, size, updated, credit_json in usage_rows:
            active.add(sid)
            try:
                used = int(used)
            except Exception:
                continue
            st = self.tps_state.get(sid)
            if st is None:
                self.tps_state[sid] = {"used": used, "events": [], "started": now}
                continue
            if used > st["used"]:
                st["events"].append((now, used - st["used"]))
            elif used < st["used"]:
                # Context compaction / reset: don't count a negative delta.
                st["events"].clear()
                st["started"] = now
            st["used"] = used
            st["events"] = [(t, d) for t, d in st["events"] if now - t <= RATE_WINDOW]
        for sid in list(self.tps_state):
            if sid not in active:
                del self.tps_state[sid]

    def _tps_for(self, sid, now):
        st = self.tps_state.get(sid)
        if not st:
            return 0.0
        total = sum(d for _, d in st["events"])
        if total <= 0:
            return 0.0
        span = max(1.0, min(RATE_WINDOW, now - st["started"]))
        return total / span

    def _task_progress(self, sid):
        if not sid:
            return None
        folder = os.path.join(TASKS_DIR, sid)
        if not os.path.isdir(folder):
            return None
        done = 0
        total = 0
        active = None
        try:
            names = [n for n in os.listdir(folder) if n.endswith(".json")]
        except Exception:
            return None
        for name in names:
            try:
                with open(os.path.join(folder, name), "r", encoding="utf-8") as f:
                    item = json.load(f)
            except Exception:
                continue
            if not isinstance(item, dict):
                continue
            total += 1
            if item.get("status") == "completed":
                done += 1
            elif item.get("status") in ("in_progress", "pending"):
                active = item.get("activeForm") or item.get("subject")
        if total == 0:
            return None
        return {"done": done, "total": total, "active": active}

    def _compute(self, usage_rows, sessions, now):
        self.sessions = sessions
        usage_by_id = {}
        for row in usage_rows:
            sid, used, size, updated, credit_json = row
            credits = sum_credits(credit_json)
            usage_by_id[sid] = {
                "used": int(used or 0),
                "updated_at": int(updated or 0),
                "credits": credits,
            }

        # Today's consumption: sum the individual credit entries whose request
        # timestamp falls inside today (credit_json accumulates over a
        # session's whole life, so summing the totals of every session touched
        # today would re-count yesterday's usage).
        midnight_ms = self._midnight_ms()
        today_total = 0.0
        since_open = 0.0
        all_used = 0.0
        for sid, data in usage_by_id.items():
            all_used += data["credits"]
        for sid, used, size, updated, credit_json in usage_rows:
            try:
                entries = json.loads(credit_json or "{}")
            except Exception:
                continue
            if not isinstance(entries, dict):
                continue
            for key, value in entries.items():
                try:
                    val = float(value)
                except Exception:
                    continue
                ts = credit_entry_ts(key)
                if ts is None:
                    ts = int(updated or 0)      # unknown id format: last activity
                if ts >= midnight_ms:
                    today_total += val
                if ts >= self.app_start_ms:
                    since_open += val
        self.today_credits = today_total
        self.since_open_credits = since_open

        cfg = self._load_plan_config()
        try:
            total_credits = float(cfg.get("total_credits"))
        except Exception:
            total_credits = None
        override = cfg.get("used_credits")
        try:
            plan_used = float(override) if override is not None else all_used
        except Exception:
            plan_used = all_used
        self.plan_total = total_credits
        self.plan_used = plan_used
        self.plan_pct = (plan_used / total_credits * 100.0) if total_credits and total_credits > 0 else None

        # Current session: prefer the latest working session, otherwise latest session.
        all_sessions = []
        for sid, data in usage_by_id.items():
            meta = sessions.get(sid, {})
            all_sessions.append((sid, data, meta))
        all_sessions.sort(key=lambda x: x[1]["updated_at"], reverse=True)
        working = [x for x in all_sessions if x[2].get("status") == "working"]
        order = working + [x for x in all_sessions if x[2].get("status") != "working"]
        self.current_session_id = order[0][0] if order else None

        self.usage_rows = usage_rows
        self._order_sessions = order
        self._now = now

    def _set_ring(self, pct, warn=False):
        """Repaint the 60-slice ring: gradient slices up to pct, track beyond."""
        pct = min(100.0, max(0.0, pct))
        key = (round(pct, 1), bool(warn))
        if key == self._ring_key:
            return
        self._ring_key = key
        c = self.canvas
        c0, c1 = (WARN_FROM, WARN_TO) if warn else (ACCENT_DEEP, ACCENT)
        pos = pct * 0.6                      # slices (60 x 6 degrees)
        full = int(pos)
        part = pos - full
        for k, item in enumerate(self.ring_seg_ids):
            if k < full:
                c.itemconfigure(item, outline=mix(c0, c1, k / 59.0), extent=-6.6)
            elif k == full and part >= 0.5:
                c.itemconfigure(item, outline=mix(c0, c1, k / 59.0), extent=-6.0 * part)
            else:
                c.itemconfigure(item, outline=TRACK, extent=-6.6)

    def _set_spark(self):
        """Redraw the header sparkline from the 1 Hz TPS history.

        Hidden while there is nothing to show (no samples yet, or an all-zero
        history): a flat line at the baseline reads as a stray divider.
        """
        x0, ytop, x1, ybot = self.spark_box
        hist = self.tps_hist
        n = len(hist)
        if n < 2 or max(hist) <= 0:
            # coords(item) with no arguments only queries; park the items
            # off-canvas instead so nothing is drawn.
            off = [-20 * self.S] * 4
            self.canvas.coords(self.spark_id, *off)
            self.canvas.coords(self.spark_area_id, *off)
            return
        top = max(max(hist), 5.0)
        pts = []
        for i, v in enumerate(hist):
            x = x0 + (x1 - x0) * i / (n - 1)
            y = ybot - (ybot - ytop) * min(1.0, v / top)
            pts += [x, y]
        S = self.S
        self.canvas.coords(self.spark_id, *[v * S for v in pts])
        area = [pts[0], ybot] + pts + [pts[-2], ybot]
        self.canvas.coords(self.spark_area_id, *[v * S for v in area])

    # ---------------------------------------------------------- render
    def _render(self, now):
        c = self.canvas

        # Credits
        c.itemconfigure(self.today_id, text=f"{self.today_credits:,.1f}")
        c.itemconfigure(self.since_open_id, text=f"本次打开以来 +{self.since_open_credits:,.1f}")

        # Monthly usage ring + numbers: official billing API first (balance +
        # monthly cycle usage), old plan_quota.json only when the API has not
        # landed.
        info = self.credits_info
        ring_pct = 0.0
        ring_text = "--"
        if isinstance(info, dict):
            total = float(info.get("total") or 0.0)
            monthly = info.get("monthly")
            if isinstance(monthly, dict) and float(monthly.get("size") or 0) > 0:
                size = float(monthly["size"])
                remain = float(monthly.get("remain") or 0.0)
                ring_pct = min(100.0, max(0.0, (size - remain) / size * 100.0))
                ring_text = f"{ring_pct:.0f}%"
                c.itemconfigure(
                    self.plan_label_id,
                    text=f"月度已用 {size - remain:,.0f} / {size:,.0f}",
                )
            else:
                c.itemconfigure(
                    self.plan_label_id, text=f"{len(info.get('packages') or [])} 个积分包"
                )
            c.itemconfigure(self.plan_use_id, text=f"余额 {total:,.1f}")
        elif self.plan_pct is not None and self.plan_total and self.plan_total > 0:
            ring_pct = min(100.0, max(0.0, self.plan_pct))
            ring_text = f"{ring_pct:.0f}%"
            c.itemconfigure(self.plan_label_id, text=f"套餐已用 {ring_pct:.1f}%")
            c.itemconfigure(
                self.plan_use_id, text=f"{self.plan_used:,.1f} / {self.plan_total:,.0f}"
            )
        else:
            c.itemconfigure(self.plan_label_id, text="套餐已用 --")
            c.itemconfigure(self.plan_use_id, text="请填写 plan_quota.json")
        warn = ring_pct >= 90.0
        self._set_ring(ring_pct, warn)
        c.itemconfigure(self.ring_pct_id, text=ring_text, fill=WARN_TO if warn else TEXT)

        # Per-session TPS rows (top 3 sessions)
        c.itemconfigure(self.tps_total_id, text=f"近 60s · 合计 {self._tps_total:.1f}")
        rows = self._order_sessions[:3]
        for i in range(3):
            if i < len(rows):
                sid, data, meta = rows[i]
                working = meta.get("status") == "working"
                title = truncate(meta.get("title") or f"会话 {sid[:8]}", 15)
                tps = self._tps_for(sid, now)
                c.itemconfigure(self.row_dot_ids[i], fill=MINT if working else DIM)
                c.itemconfigure(
                    self.row_title_ids[i], text=title, fill=TEXT if working else MUTED
                )
                c.itemconfigure(
                    self.row_tps_ids[i], text=f"{tps:.1f} TPS",
                    fill=MINT if tps > 0 else DIM,
                )
            else:
                c.itemconfigure(self.row_dot_ids[i], fill=CARD_BG)
                c.itemconfigure(self.row_title_ids[i], text="")
                c.itemconfigure(self.row_tps_ids[i], text="")

        # Current-session summary
        prog_frac = 0.0
        if self.current_session_id:
            sid = self.current_session_id
            data = None
            for r in self.usage_rows:
                if r[0] == sid:
                    data = {"used": int(r[1]), "updated_at": int(r[3])}
                    break
            meta = self.sessions.get(sid, {})
            title = truncate(meta.get("title") or "未命名会话", 15)
            status_raw = meta.get("status") or ""
            status_map = {"working": "进行中", "completed": "已完成", "archived": "已归档", "active": "在线"}
            status = status_map.get(status_raw, status_raw or "—")
            live = status_raw == "working"
            model = (meta.get("model") or "—").split(":")[-1]
            updated_ms = meta.get("updated_at") or (data or {}).get("updated_at") or 0
            updated_str = ""
            try:
                updated_str = time.strftime("%H:%M", time.localtime(updated_ms / 1000.0))
            except Exception:
                pass
            c.itemconfigure(self.sum_title_id, text=title)
            c.itemconfigure(self.pill_id, fill=PILL_LIVE_BG if live else PILL_BG)
            c.itemconfigure(self.sum_status_id, text=status, fill=MINT if live else MUTED)
            c.itemconfigure(self.sum_sub_id, text=f"模型 {model} · {updated_str or '--'} 更新")
            prog = self._task_progress(sid)
            if prog:
                active = ""
                if prog.get("active"):
                    active = " · " + truncate(str(prog["active"]), 14)
                c.itemconfigure(
                    self.sum_prog_id, text=f"进度 {prog['done']}/{prog['total']} 任务{active}"
                )
                prog_frac = prog["done"] / max(1, prog["total"])
            else:
                c.itemconfigure(self.sum_prog_id, text="进度 进行中 · 暂无任务清单")
        else:
            c.itemconfigure(self.sum_title_id, text="等待 WorkBuddy 会话…")
            c.itemconfigure(self.pill_id, fill=PILL_BG)
            c.itemconfigure(self.sum_status_id, text="--", fill=DIM)
            c.itemconfigure(self.sum_sub_id, text="模型 -- · -- 更新")
            c.itemconfigure(self.sum_prog_id, text="进度 --")

        # Task progress bar (hidden while there is nothing to show).
        frac = min(1.0, max(0.0, prog_frac))
        bar_w = max(2, int((W - 44) * frac)) if frac > 0 else 0
        if bar_w != self._prog_key:
            self._prog_key = bar_w
            if bar_w <= 0:
                self.canvas.itemconfigure(self.prog_bar_id, fill=TRACK)
                self._set_round(self.prog_bar_id, 22, 306, 24, 310, 2)
            else:
                self.canvas.itemconfigure(self.prog_bar_id, fill=MINT)
                self._set_round(self.prog_bar_id, 22, 306, 22 + bar_w, 310, 2)

        # Compact taskbar strip
        cur_tps = self._tps_for(self.current_session_id, now) if self.current_session_id else 0.0
        self._mini_text = f"今日消耗 {self.today_credits:.1f}  ·  TPS {cur_tps:.1f}"
        if self.mini is not None and self.mini_canvas is not None:
            self.mini_canvas.itemconfigure(self.mini_text_id, text=self._mini_text)
        self._apply_mini_theme()
        if self.native_hwnd and self.u.IsWindow(self.native_hwnd) and self.u.IsWindowVisible(self.native_hwnd):
            self.u.InvalidateRect(self.native_hwnd, None, False)

    def _taskbar_is_light(self):
        # COLOR_BTNFACE is a legacy constant (always 0xF0F0F0), useless for the
        # Win11 taskbar theme. The documented switch is the user's 'system uses
        # light theme' preference: SystemUsesLightTheme in the Personalize key.
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as k:
                v, _ = winreg.QueryValueEx(k, "SystemUsesLightTheme")
                return int(v) != 0
        except Exception:
            # Fall back to the old luminance guess if the key is unreadable.
            return self.u.GetSysColor(15) > 128

    def _apply_mini_theme(self):
        # Follow the Windows taskbar text colour (light text on dark taskbar,
        # dark text on light taskbar) so the strip reads like native tray text.
        try:
            taskbar_light = self._taskbar_is_light()
            self._mini_text_color = 0x00202020 if taskbar_light else 0x00F9F3F0
        except Exception:
            pass
        if self.mini_canvas is not None:
            try:
                self.mini_canvas.itemconfigure(
                    self.mini_text_id,
                    fill="#202020" if self._mini_text_color == 0x00202020 else TEXT,
                )
            except Exception:
                pass

    # ----------------------------------------------------------- poll
    def _poll(self):
        now = time.time()
        self._drain_ctx_message()
        try:
            usage_rows, sessions = self._read_db()
        except Exception:
            usage_rows, sessions = [], {}
        self._update_tps_state(usage_rows, now)
        self._compute(usage_rows, sessions, now)
        # Summed TPS: shown in the section header and sampled at 1 Hz for the
        # sparkline.
        self._tps_total = sum(self._tps_for(sid, now) for sid in self.tps_state)
        if now - self._spark_t >= 1.0:
            self._spark_t = now
            self.tps_hist.append(self._tps_total)
            if len(self.tps_hist) > SPARK_SAMPLES:
                self.tps_hist.pop(0)
            self._set_spark()
        self._render(now)
        if self.mini_visible and self.mini_embedded:
            if not self.native_hwnd or not self.u.IsWindow(self.native_hwnd):
                if not self._make_mini_native():
                    self._make_mini_floating()
            else:
                # The taskbar can be hidden/restored by Explorer (auto-hide,
                # display change): the layered surface silently stops being
                # composed on screen while the HWND stays alive and
                # IsWindowVisible still returns True (tested: ShowWindow(SW_SHOW)
                # alone is a no-op; hiding then showing it again re-registers
                # the surface with the compositor and the strip comes back).
                self._native_ticks += 1
                if self._native_ticks % 8 == 0 and self.u.IsWindowVisible(self.native_hwnd):
                    hwnd = self.native_hwnd
                    self.u.ShowWindow(hwnd, 0)
                    self.u.ShowWindow(hwnd, 5)
                    self._position_mini_embedded(force=True)
                self._position_mini_embedded()
                self._flush_layered_strip()
        self.root.after(POLL_MS, self._poll)

    def _drain_ctx_message(self):
        if self._pending_menu is not None:
            self._on_mini_ctx()

    def run(self):
        self.root.mainloop()


def acquire_single_instance():
    """Named mutex so double-clicking the shortcut twice never spawns a
    second panel/strip. Returns the mutex handle (keep it alive) or None if
    another instance already owns it."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.CreateMutexW(None, False, "Local\\WorkBuddyTokenFloat")
    if not h:
        return None
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        k.CloseHandle(h)
        return None
    return h


if __name__ == "__main__":
    _mutex = acquire_single_instance()
    if _mutex is None:
        raise SystemExit(0)
    CreditFloat().run()
