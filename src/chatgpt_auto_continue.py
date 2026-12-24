#!/usr/bin/env python3
"""
ChatGPT / Codex Desktop (Windows, OpenAI.Codex) 5-Hour Usage Limit Auto-Continue Watcher.

Windows port modeled directly after the macOS chatgpt-auto-continue design:
- Detects 5-hour usage limit events ("You've hit your usage limit" / usage_limit_exceeded)
  via official session transcripts (%USERPROFILE%\\.codex\\sessions\\...\\rollout-*.jsonl),
  state_5.sqlite, native Windows UI Automation helper (ChatGPTUIHelper.exe), and live
  `account/rateLimits/read` JSON-RPC via the bundled `codex.exe app-server --stdio`.
- Waits until the 5-hour window actually recovers (`ordinaryUsageAllowed == true` and
  `primary.usedPercent < 100`), then automatically sends "Continue" into the affected
  ChatGPT Desktop thread (via `codex://threads/<thread_id>` deep link + ProseMirror UI
  Automation helper with clipboard backup/restore and Ctrl+V, or CLI fallback when
  unlocked / desktop app is closed), and verifies in the transcript that a new turn started.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wintypes
import datetime
import json
import os
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

if sys.platform == "win32":
    import winreg  # type: ignore[import-not-found]

# Ensure UTF-8 console output on Windows (avoids GBK/cp936 UnicodeEncodeError)
for _stream in (sys.stdout, sys.stderr):
    try:
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import chatgpt_ui_helper as ui_helper

# Default paths
HOME = Path.home()
LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData" / "Local"))
CODEX_HOME = Path(os.environ.get("CODEX_HOME", HOME / ".codex"))
APP_STATE_DIR = Path(os.environ.get("CHATGPT_AUTO_CONTINUE_HOME", HOME / ".chatgpt-auto-continue"))
STATE_FILE = APP_STATE_DIR / "state.json"
LOG_FILE = APP_STATE_DIR / "watcher.log"
PID_FILE = APP_STATE_DIR / "watcher.pid"
LOCK_FILE = APP_STATE_DIR / "watcher.lock"

PROJECT_ROOT = Path(__file__).resolve().parent.parent

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0

USAGE_LIMIT_TEXT_RE = re.compile(
    r"(you['\u2019]ve\s+hit\s+your\s+usage\s+limit|usage_limit_exceeded|out\s+of\s+usage\s+until)",
    re.IGNORECASE,
)


def now_ts() -> float:
    return time.time()


def fmt_local_time(ts: Optional[float]) -> str:
    if not ts:
        return "N/A"
    return datetime.datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def parse_iso_ts(iso_str: Optional[str]) -> Optional[float]:
    if not iso_str:
        return None
    try:
        s = iso_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def log(msg: str, log_path: Optional[Path] = LOG_FILE) -> None:
    line = f"[{fmt_local_time(now_ts())}] {msg}"
    print(line, flush=True)
    if log_path:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def send_windows_notification(title: str, subtitle: str, body: str) -> None:
    """Trigger a non-blocking native Windows notification using signed PowerShell + System.Windows.Forms."""
    if sys.platform != "win32":
        return

    def _ps_esc(s: str) -> str:
        return s.replace("'", "''").replace("\r", " ").replace("\n", " ")

    full_body = f"{subtitle} - {body}".strip(" -") if subtitle else body
    script = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info; "
        f"$n.BalloonTipTitle = '{_ps_esc(title)}'; "
        f"$n.BalloonTipText = '{_ps_esc(full_body)}'; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(4000); "
        "Start-Sleep -Milliseconds 4200; "
        "$n.Dispose()"
    )
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class RateLimitSnapshot:
    ok: bool
    fetched_at: float
    ordinary_usage_allowed: Optional[bool] = None
    limit_id: Optional[str] = None
    primary_used_percent: Optional[float] = None
    primary_window_mins: Optional[int] = None
    primary_resets_at: Optional[int] = None
    secondary_used_percent: Optional[float] = None
    secondary_window_mins: Optional[int] = None
    secondary_resets_at: Optional[int] = None
    rate_limit_reached_type: Optional[str] = None
    plan_type: Optional[str] = None
    error: Optional[str] = None

    @property
    def is_five_hour_limited(self) -> bool:
        if not self.ok:
            return False
        primary_5h = (self.primary_window_mins in (None, 300))
        if not primary_5h:
            return False
        if self.primary_used_percent is not None and self.primary_used_percent >= 100:
            return True
        if self.ordinary_usage_allowed is False and (self.secondary_used_percent or 0) < 100:
            return True
        return False

    @property
    def is_weekly_limited(self) -> bool:
        if not self.ok:
            return False
        return (self.secondary_used_percent is not None and self.secondary_used_percent >= 100)

    def is_five_hour_recovered(self, recorded_resets_at: Optional[int] = None) -> bool:
        if not self.ok:
            return False
        if self.ordinary_usage_allowed is not True:
            return False
        if self.rate_limit_reached_type:
            return False
        if self.primary_used_percent is None or self.primary_used_percent >= 100:
            return False
        if self.is_weekly_limited:
            return False
        # Guard against stale pre-reset read:
        # Either wall-clock passed recorded_resets_at, OR resets_at rolled to a new window,
        # OR usage dropped substantially (< 90%, e.g. reset to 0 or added credits/upgraded).
        if recorded_resets_at:
            window_rolled = (self.primary_resets_at is not None and self.primary_resets_at != recorded_resets_at)
            time_passed = now_ts() >= recorded_resets_at
            usage_dropped = self.primary_used_percent < 90
            return window_rolled or time_passed or usage_dropped
        return True


@dataclass
class LimitedThread:
    thread_id: str
    title: str
    cwd: str
    rollout_path: str
    limit_event_ts: float
    limit_event_ordinal: int
    error_message: str
    primary_used_percent: Optional[float]
    primary_window_mins: Optional[int]
    primary_resets_at: Optional[int]
    secondary_used_percent: Optional[float]
    is_five_hour_limit: bool
    has_active_desktop_lock: bool

    @property
    def event_key(self) -> str:
        return f"{self.thread_id}:{self.limit_event_ordinal}:{int(self.limit_event_ts)}"


# ---------------------------------------------------------------------------
# Windows Process, PID, and Win32 File Lock Helpers
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _OPEN_EXISTING = 3
    _OPEN_ALWAYS = 4
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_ACCESS_DENIED = 5
    _ERROR_SHARING_VIOLATION = 32
    _ERROR_LOCK_VIOLATION = 33

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = wintypes.DWORD(0)
            if _kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == _STILL_ACTIVE
            return False
        finally:
            _kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def is_chatgpt_app_running() -> bool:
    """Fast native Win32 check for running ChatGPT.exe / Codex.exe desktop processes."""
    if sys.platform == "win32":
        snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snap and snap != _INVALID_HANDLE_VALUE:
            try:
                entry = _PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
                while ok:
                    exe = entry.szExeFile.lower()
                    if exe in ("chatgpt.exe", "codex.exe"):
                        return True
                    ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
                return False
            finally:
                _kernel32.CloseHandle(snap)
        # Fallback to tasklist if snapshot failed
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq ChatGPT.exe", "/NH"],
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
                timeout=5,
            )
            return "chatgpt.exe" in out.lower()
        except Exception:
            return False
    return False


def is_thread_locked(thread_id: str, codex_home: Path = CODEX_HOME) -> bool:
    """
    Check if another Codex process (e.g. ChatGPT Desktop) holds a Win32 exclusive lock
    (LockFileEx or sharing violation) on ~/.codex/thread-writer-locks/<thread_id>.lock.
    """
    lock_path = codex_home / "thread-writer-locks" / f"{thread_id}.lock"
    if not lock_path.exists():
        return False
    if sys.platform != "win32":
        return False

    h = _kernel32.CreateFileW(
        str(lock_path),
        _GENERIC_READ | _GENERIC_WRITE,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
        None,
        _OPEN_EXISTING,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if not h or h == _INVALID_HANDLE_VALUE:
        err = ctypes.get_last_error()
        return err in (_ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION, _ERROR_ACCESS_DENIED)

    try:
        ov = _OVERLAPPED()
        locked = _kernel32.LockFileEx(
            h,
            _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY,
            0,
            0xFFFFFFFF,
            0xFFFFFFFF,
            ctypes.byref(ov),
        )
        if not locked:
            err = ctypes.get_last_error()
            return err in (_ERROR_LOCK_VIOLATION, _ERROR_SHARING_VIOLATION, _ERROR_ACCESS_DENIED)
        _kernel32.UnlockFileEx(h, 0, 0xFFFFFFFF, 0xFFFFFFFF, ctypes.byref(ov))
        return False
    except Exception:
        return False
    finally:
        _kernel32.CloseHandle(h)


class ExclusiveFileLock:
    """Win32 LockFileEx-backed non-blocking exclusive process lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            return True
        h = _kernel32.CreateFileW(
            str(self.path),
            _GENERIC_READ | _GENERIC_WRITE,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            None,
            _OPEN_ALWAYS,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if not h or h == _INVALID_HANDLE_VALUE:
            return False
        ov = _OVERLAPPED()
        ok = _kernel32.LockFileEx(
            h,
            _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY,
            0,
            1,
            0,
            ctypes.byref(ov),
        )
        if not ok:
            _kernel32.CloseHandle(h)
            return False
        self._handle = h
        return True

    def release(self) -> None:
        if sys.platform == "win32" and self._handle:
            try:
                ov = _OVERLAPPED()
                _kernel32.UnlockFileEx(self._handle, 0, 1, 0, ctypes.byref(ov))
            except Exception:
                pass
            try:
                _kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


# ---------------------------------------------------------------------------
# Dynamic MSIX Package Discovery & Official Rate Limit JSON-RPC Reader
# ---------------------------------------------------------------------------

def _parse_version_tuple(name: str) -> tuple[int, ...]:
    m = re.search(r"_(\d+(?:\.\d+)+)_", name)
    if not m:
        return (0,)
    try:
        return tuple(int(p) for p in m.group(1).split("."))
    except ValueError:
        return (0,)


def _find_msix_package_roots(prefix: str, exclude_prefix: Optional[str] = None) -> list[Path]:
    """Read MSIX installed package roots directly from HKCU AppModel registry (fast & update-safe)."""
    roots: list[tuple[tuple[int, ...], Path]] = []
    if sys.platform == "win32":
        reg_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                i = 0
                while True:
                    try:
                        subname = winreg.EnumKey(key, i)
                        i += 1
                    except OSError:
                        break
                    if not subname.lower().startswith(prefix.lower()):
                        continue
                    if exclude_prefix and subname.lower().startswith(exclude_prefix.lower()):
                        continue
                    try:
                        with winreg.OpenKey(key, subname) as sk:
                            folder, _ = winreg.QueryValueEx(sk, "PackageRootFolder")
                            if folder and Path(folder).is_dir():
                                roots.append((_parse_version_tuple(subname), Path(folder)))
                    except OSError:
                        continue
        except OSError:
            pass

    # Fallback scan of Program Files\WindowsApps if readable
    if not roots:
        winapps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        try:
            if winapps.is_dir():
                for entry in winapps.iterdir():
                    if not entry.is_dir():
                        continue
                    n = entry.name
                    if not n.lower().startswith(prefix.lower()):
                        continue
                    if exclude_prefix and n.lower().startswith(exclude_prefix.lower()):
                        continue
                    roots.append((_parse_version_tuple(n), entry))
        except OSError:
            pass

    roots.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in roots]


def resolve_codex_bin() -> Path:
    env_bin = os.environ.get("CODEX_CLI_PATH")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)

    for pkg_root in _find_msix_package_roots("OpenAI.Codex_", exclude_prefix="OpenAI.CodexPrimaryRuntime"):
        for rel in (
            Path("app") / "resources" / "codex.exe",
            Path("app") / "resources" / "codex-cli" / "codex.exe",
            Path("resources") / "codex.exe",
        ):
            cand = pkg_root / rel
            if cand.is_file():
                return cand

    which_codex = shutil.which("codex")
    if which_codex and Path(which_codex).is_file():
        return Path(which_codex)

    for extra in (
        HOME / ".cargo" / "bin" / "codex.exe",
        LOCAL_APPDATA / "Programs" / "Codex" / "codex.exe",
    ):
        if extra.is_file():
            return extra

    return Path("codex.exe")


def read_rate_limits_rpc(timeout_sec: float = 12.0, codex_bin: Optional[Path] = None) -> RateLimitSnapshot:
    cli = codex_bin or resolve_codex_bin()
    if not cli.is_file():
        return RateLimitSnapshot(ok=False, fetched_at=now_ts(), error=f"codex binary not found: {cli}")

    proc: Optional[subprocess.Popen[str]] = None
    try:
        proc = subprocess.Popen(
            [str(cli), "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        assert proc.stdin and proc.stdout

        line_queue: queue.Queue[Optional[str]] = queue.Queue()

        def _reader() -> None:
            try:
                assert proc and proc.stdout
                for raw_line in proc.stdout:
                    line_queue.put(raw_line)
            except Exception:
                pass
            finally:
                line_queue.put(None)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()

        reqs = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "chatgpt-auto-continue-win", "version": "1.0.0"},
                    "capabilities": {},
                },
            },
            {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}},
        ]
        for r in reqs:
            proc.stdin.write(json.dumps(r) + "\n")
        proc.stdin.flush()

        deadline = time.time() + timeout_sec
        resp_msg: Optional[dict[str, Any]] = None
        while time.time() < deadline:
            remaining = max(0.05, deadline - time.time())
            try:
                line = line_queue.get(timeout=min(0.5, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            if line is None:
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == 2:
                resp_msg = msg
                break

        if not resp_msg:
            err_tail = ""
            try:
                proc.terminate()
                _, err_tail = proc.communicate(timeout=2)
            except Exception:
                pass
            return RateLimitSnapshot(
                ok=False,
                fetched_at=now_ts(),
                error=f"no response to account/rateLimits/read ({err_tail.strip()[:200]})",
            )

        if "error" in resp_msg:
            return RateLimitSnapshot(ok=False, fetched_at=now_ts(), error=str(resp_msg["error"]))

        result = resp_msg.get("result") or {}
        rl_by_id = result.get("rateLimitsByLimitId") or {}
        rl = rl_by_id.get("codex") or result.get("rateLimits") or {}
        primary = rl.get("primary") or {}
        secondary = rl.get("secondary") or {}

        return RateLimitSnapshot(
            ok=True,
            fetched_at=now_ts(),
            ordinary_usage_allowed=result.get("ordinaryUsageAllowed"),
            limit_id=rl.get("limitId"),
            primary_used_percent=primary.get("usedPercent"),
            primary_window_mins=primary.get("windowDurationMins"),
            primary_resets_at=primary.get("resetsAt"),
            secondary_used_percent=secondary.get("usedPercent"),
            secondary_window_mins=secondary.get("windowDurationMins"),
            secondary_resets_at=secondary.get("resetsAt"),
            rate_limit_reached_type=rl.get("rateLimitReachedType"),
            plan_type=rl.get("planType"),
        )
    except Exception as e:
        return RateLimitSnapshot(ok=False, fetched_at=now_ts(), error=str(e))
    finally:
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Transcript & SQLite Inspection
# ---------------------------------------------------------------------------

def tail_jsonl_lines(path: Path, max_bytes: int = 512 * 1024) -> list[dict[str, Any]]:
    """Read tail of a rollout JSONL file safely and parse valid JSON lines."""
    if not path.is_file():
        return []
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()  # discard partial first line
        raw = f.read().decode("utf-8-sig", errors="ignore")
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def analyze_transcript_for_limit(
    rollout_path: Path,
    thread_id: str,
    title: str = "",
    cwd: str = "",
    codex_home: Path = CODEX_HOME,
) -> Optional[LimitedThread]:
    """
    Inspect a rollout JSONL file and return LimitedThread if the thread's latest turn
    ended due to a usage limit and has NOT yet been resumed/continued afterward.
    """
    events = tail_jsonl_lines(rollout_path)
    if not events:
        return None

    last_limit_idx: Optional[int] = None
    last_limit_ts: float = 0.0
    last_limit_ord: int = -1
    last_limit_msg: str = ""

    # Track last known codex rate_limits from token_count events
    primary_used: Optional[float] = None
    primary_window: Optional[int] = None
    primary_resets_at: Optional[int] = None
    secondary_used: Optional[float] = None

    for idx, ev in enumerate(events):
        etype = ev.get("type")
        payload = ev.get("payload")
        if not isinstance(payload, dict):
            continue

        if etype == "event_msg":
            ptype = payload.get("type")
            if ptype == "token_count":
                rl = payload.get("rate_limits")
                if isinstance(rl, dict) and rl.get("limit_id") in (None, "codex"):
                    prim = rl.get("primary")
                    sec = rl.get("secondary")
                    if isinstance(prim, dict):
                        primary_used = prim.get("used_percent")
                        primary_window = prim.get("window_minutes")
                        primary_resets_at = prim.get("resets_at")
                    if isinstance(sec, dict):
                        secondary_used = sec.get("used_percent")

            elif ptype == "task_complete":
                err = payload.get("error")
                if isinstance(err, dict):
                    code = str(err.get("codex_error_info") or "")
                    msg = str(err.get("message") or "")
                    if code == "usage_limit_exceeded" or USAGE_LIMIT_TEXT_RE.search(msg):
                        last_limit_idx = idx
                        last_limit_ord = int(ev.get("ordinal") or idx)
                        last_limit_ts = (
                            float(payload.get("completed_at"))
                            if payload.get("completed_at") is not None
                            else (parse_iso_ts(ev.get("timestamp")) or rollout_path.stat().st_mtime)
                        )
                        last_limit_msg = msg
                    else:
                        last_limit_idx = None
                else:
                    last_limit_idx = None

            elif ptype in ("user_message", "task_started"):
                if last_limit_idx is not None and idx > last_limit_idx:
                    last_limit_idx = None

        elif etype == "response_item":
            if payload.get("type") == "message" and payload.get("role") == "user":
                if last_limit_idx is not None and idx > last_limit_idx:
                    last_limit_idx = None

    if last_limit_idx is None:
        return None

    is_5h = True
    if secondary_used is not None and secondary_used >= 100 and (primary_used or 0) < 100:
        is_5h = False
    elif primary_window is not None and primary_window != 300:
        is_5h = False

    return LimitedThread(
        thread_id=thread_id,
        title=title or thread_id,
        cwd=cwd,
        rollout_path=str(rollout_path),
        limit_event_ts=last_limit_ts,
        limit_event_ordinal=last_limit_ord,
        error_message=last_limit_msg,
        primary_used_percent=primary_used,
        primary_window_mins=primary_window,
        primary_resets_at=primary_resets_at,
        secondary_used_percent=secondary_used,
        is_five_hour_limit=is_5h,
        has_active_desktop_lock=is_thread_locked(thread_id, codex_home),
    )


_UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.IGNORECASE)


def _open_sqlite_readonly(db_path: Path) -> Optional[sqlite3.Connection]:
    uri = db_path.resolve().as_uri()
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        try:
            return sqlite3.connect(uri + suffix, uri=True, timeout=3)
        except sqlite3.Error:
            continue
    return None


def find_limited_threads(
    codex_home: Path = CODEX_HOME,
    lookback_hours: float = 24.0,
    five_hour_only: bool = True,
) -> list[LimitedThread]:
    """Scan recent threads from state_5.sqlite, locks, and recent session JSONLs for un-resumed limit stops."""
    cutoff = now_ts() - lookback_hours * 3600
    candidates: dict[str, tuple[str, str, Path]] = {}  # thread_id -> (title, cwd, rollout_path)

    state_db = codex_home / "state_5.sqlite"
    if state_db.is_file():
        con = _open_sqlite_readonly(state_db)
        if con is not None:
            try:
                cur = con.cursor()
                rows = cur.execute(
                    "SELECT id, title, cwd, rollout_path, updated_at FROM threads "
                    "WHERE archived = 0 AND updated_at >= ? ORDER BY updated_at DESC LIMIT 30",
                    (int(cutoff),),
                ).fetchall()
                for tid, title, cwd, rpath, _upd in rows:
                    if tid and rpath:
                        candidates[str(tid)] = (str(title or ""), str(cwd or ""), Path(rpath))
            except Exception:
                pass
            finally:
                try:
                    con.close()
                except Exception:
                    pass

    sessions_dir = codex_home / "sessions"

    # Include any thread currently locked in thread-writer-locks
    locks_dir = codex_home / "thread-writer-locks"
    if locks_dir.is_dir() and sessions_dir.is_dir():
        for lf in locks_dir.glob("*.lock"):
            tid = lf.stem
            if tid.startswith(".") or tid in candidates:
                continue
            for rp in sessions_dir.rglob(f"*{tid}*.jsonl"):
                candidates[tid] = (tid, "", rp)
                break

    # Fallback: include recently modified rollout JSONLs directly (covers uncheckpointed WAL writes)
    if sessions_dir.is_dir():
        try:
            for rp in sessions_dir.rglob("rollout-*.jsonl"):
                try:
                    if rp.stat().st_mtime < cutoff:
                        continue
                except OSError:
                    continue
                m = _UUID_RE.search(rp.name)
                if m:
                    tid = m.group(1)
                    if tid not in candidates:
                        candidates[tid] = (tid, "", rp)
        except OSError:
            pass

    results: list[LimitedThread] = []
    for tid, (title, cwd, rpath) in candidates.items():
        if not rpath.is_file():
            continue
        lt = analyze_transcript_for_limit(rpath, tid, title=title, cwd=cwd, codex_home=codex_home)
        if lt is None:
            continue
        if five_hour_only and not lt.is_five_hour_limit:
            continue
        results.append(lt)

    results.sort(key=lambda x: x.limit_event_ts, reverse=True)
    return results


def verify_thread_resumed(
    rollout_path: Path,
    after_ts: float,
    after_ordinal: int,
    timeout_sec: float = 15.0,
) -> tuple[bool, str]:
    """Poll the thread transcript to confirm a new user message or turn actually started."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        events = tail_jsonl_lines(rollout_path, max_bytes=256 * 1024)
        for ev in reversed(events):
            ord_val = int(ev.get("ordinal") or -1)
            ev_ts = parse_iso_ts(ev.get("timestamp")) or 0.0
            if ord_val <= after_ordinal and ev_ts <= after_ts:
                break
            etype = ev.get("type")
            payload = ev.get("payload")
            if not isinstance(payload, dict):
                continue
            if etype == "event_msg":
                ptype = payload.get("type")
                if ptype == "task_complete":
                    err = payload.get("error")
                    if isinstance(err, dict) and err.get("codex_error_info") == "usage_limit_exceeded":
                        return False, f"hit usage_limit_exceeded again: {err.get('message', '')}"
                if ptype in ("user_message", "task_started"):
                    return True, f"confirmed via event_msg:{ptype} (ordinal={ord_val})"
            elif etype == "response_item":
                if payload.get("type") == "message" and payload.get("role") == "user":
                    return True, f"confirmed via response_item:user (ordinal={ord_val})"
        time.sleep(1.0)
    return False, "timeout waiting for new turn in transcript"


# ---------------------------------------------------------------------------
# UI Helper & Delivery (Native Win32 + COM UIAutomationCore.dll)
# ---------------------------------------------------------------------------

def run_ui_inspect() -> dict[str, Any]:
    try:
        return ui_helper.inspect_ui()
    except Exception as e:
        return {"ok": False, "error": str(e)}


def deliver_via_ui(
    thread_id: Optional[str],
    message: str,
    dry_run: bool = False,
    force: bool = False,
    nudge_refresh: bool = False,
) -> dict[str, Any]:
    try:
        return ui_helper.send_message_ui(
            message=message,
            thread_id=thread_id,
            dry_run=dry_run,
            force=force,
            nudge_refresh=nudge_refresh,
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}


def deliver_via_cli(thread_id: str, message: str, cwd: str = "", codex_bin: Optional[Path] = None) -> dict[str, Any]:
    cli = codex_bin or resolve_codex_bin()
    if not cli.is_file():
        return {"ok": False, "error": f"codex cli missing: {cli}"}
    cmd = [str(cli), "exec", "resume", thread_id, message]
    try:
        p = subprocess.Popen(
            cmd,
            cwd=cwd if cwd and Path(cwd).is_dir() else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        try:
            out, err = p.communicate(timeout=4)
            if p.returncode == 0:
                return {"ok": True, "method": "codex-exec-resume", "stdout": out[:300]}
            return {"ok": False, "method": "codex-exec-resume", "error": (err or out).strip()[:400]}
        except subprocess.TimeoutExpired:
            # Still running after 4s means it acquired the thread and started the turn!
            return {"ok": True, "method": "codex-exec-resume", "pid": p.pid}
    except Exception as e:
        return {"ok": False, "method": "codex-exec-resume", "error": str(e)}


# ---------------------------------------------------------------------------
# Persistent State
# ---------------------------------------------------------------------------

def load_state(path: Path = STATE_FILE) -> dict[str, Any]:
    if not path.is_file():
        return {"version": 1, "completed": {}, "attempts": {}, "lastCheckAt": None}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("version", 1)
            data.setdefault("completed", {})
            data.setdefault("attempts", {})
            return data
    except Exception:
        pass
    return {"version": 1, "completed": {}, "attempts": {}, "lastCheckAt": None}


def save_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Watcher Loop
# ---------------------------------------------------------------------------

class AutoContinueWatcher:
    def __init__(
        self,
        message: str = "Continue",
        mode: str = "auto",
        five_hour_only: bool = True,
        grace_seconds: float = 4.0,
        max_retries: int = 3,
        retry_delay: float = 15.0,
        only_when_chatgpt_running: bool = True,
        watch_active_ui: bool = False,
        state_path: Path = STATE_FILE,
        log_path: Optional[Path] = LOG_FILE,
    ) -> None:
        self.message = message
        self.mode = mode  # auto | ui | cli
        self.five_hour_only = five_hour_only
        self.grace_seconds = grace_seconds
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.only_when_chatgpt_running = only_when_chatgpt_running
        self.watch_active_ui = watch_active_ui
        self.state_path = state_path
        self.log_path = log_path
        self.stop_requested = False
        self.notified_limits: set[str] = set()
        self.last_rpc_at: float = 0.0
        self.last_rpc: Optional[RateLimitSnapshot] = None
        # Optional UI-banner-only tracking (when --watch-active-ui is enabled for cloud chats)
        self.active_ui_limit: Optional[dict[str, Any]] = None

    def _compute_rpc_interval(self, target_resets_at: Optional[int]) -> float:
        if not target_resets_at:
            return 20.0
        remaining = target_resets_at - now_ts()
        if remaining > 300:
            return 60.0
        if remaining > 30:
            return 15.0
        return 5.0

    def _send_and_verify(self, thread: LimitedThread, state: dict[str, Any]) -> bool:
        ekey = thread.event_key
        attempt_rec = state["attempts"].setdefault(ekey, {"count": 0, "history": []})

        for attempt_idx in range(1, self.max_retries + 1):
            if self.stop_requested:
                return False

            # Re-verify thread wasn't already continued manually
            latest = analyze_transcript_for_limit(
                Path(thread.rollout_path), thread.thread_id, title=thread.title, cwd=thread.cwd
            )
            if latest is None:
                log(f"Thread {thread.thread_id} already resumed manually; skipping send.", self.log_path)
                state["completed"][ekey] = {
                    "threadId": thread.thread_id,
                    "resumedAt": now_ts(),
                    "method": "already-resumed",
                    "verified": True,
                }
                save_state(state, self.state_path)
                return True

            app_running = is_chatgpt_app_running()
            locked = is_thread_locked(thread.thread_id)
            use_ui = (self.mode == "ui") or (self.mode == "auto" and (app_running or locked))

            send_start_ts = now_ts()
            log(
                f"Attempt {attempt_idx}/{self.max_retries}: sending {self.message!r} to "
                f"thread={thread.thread_id} ({thread.title[:40]}) via {'UI' if use_ui else 'CLI'} "
                f"(appRunning={app_running}, locked={locked})",
                self.log_path,
            )

            if use_ui:
                res = deliver_via_ui(
                    thread.thread_id,
                    self.message,
                    dry_run=False,
                    nudge_refresh=(attempt_idx >= 2),
                )
            else:
                res = deliver_via_cli(thread.thread_id, self.message, cwd=thread.cwd)

            attempt_rec["count"] += 1
            attempt_rec["history"].append({"at": now_ts(), "mode": "ui" if use_ui else "cli", "result": res})
            save_state(state, self.state_path)

            log(f"Delivery response: {json.dumps(res, ensure_ascii=False)}", self.log_path)

            if res.get("ok"):
                verified, detail = verify_thread_resumed(
                    Path(thread.rollout_path),
                    after_ts=send_start_ts - 2.0,
                    after_ordinal=thread.limit_event_ordinal,
                    timeout_sec=15.0,
                )
                log(f"Transcript verification: verified={verified} ({detail})", self.log_path)
                if verified:
                    state["completed"][ekey] = {
                        "threadId": thread.thread_id,
                        "title": thread.title,
                        "message": self.message,
                        "resumedAt": now_ts(),
                        "method": res.get("method"),
                        "verified": True,
                        "detail": detail,
                    }
                    save_state(state, self.state_path)
                    send_windows_notification(
                        "ChatGPT Auto-Continue",
                        "5小时额度已恢复",
                        f'已自动发送 "{self.message}" 并确认会话继续运行。',
                    )
                    return True
            else:
                if use_ui and self.mode == "auto" and not locked:
                    log("UI delivery failed and thread is unlocked; trying CLI fallback...", self.log_path)
                    cli_res = deliver_via_cli(thread.thread_id, self.message, cwd=thread.cwd)
                    log(f"CLI fallback response: {json.dumps(cli_res, ensure_ascii=False)}", self.log_path)
                    if cli_res.get("ok"):
                        verified, detail = verify_thread_resumed(
                            Path(thread.rollout_path),
                            after_ts=send_start_ts - 2.0,
                            after_ordinal=thread.limit_event_ordinal,
                            timeout_sec=15.0,
                        )
                        if verified:
                            state["completed"][ekey] = {
                                "threadId": thread.thread_id,
                                "title": thread.title,
                                "message": self.message,
                                "resumedAt": now_ts(),
                                "method": "codex-exec-resume-fallback",
                                "verified": True,
                                "detail": detail,
                            }
                            save_state(state, self.state_path)
                            return True

            if attempt_idx < self.max_retries:
                log(f"Waiting {self.retry_delay}s before retry...", self.log_path)
                time.sleep(self.retry_delay)

        log(f"ERROR: Failed to auto-continue thread {thread.thread_id} after {self.max_retries} attempts.", self.log_path)
        send_windows_notification(
            "ChatGPT Auto-Continue 失败",
            "请检查 ChatGPT 窗口",
            f'尝试 {self.max_retries} 次自动发送 "{self.message}" 未能确认恢复，请查看日志。',
        )
        return False

    def _tick_active_ui_fallback(self, state: dict[str, Any]) -> dict[str, Any]:
        """Optional fallback for cloud/non-rollout chats when --watch-active-ui is explicitly enabled."""
        target_reset = self.active_ui_limit.get("resetsAt") if self.active_ui_limit else None
        rpc_interval = self._compute_rpc_interval(target_reset)
        if self.last_rpc is None or (now_ts() - self.last_rpc_at) >= rpc_interval:
            self.last_rpc = read_rate_limits_rpc()
            self.last_rpc_at = now_ts()

        if self.active_ui_limit is None:
            if self.last_rpc and self.last_rpc.is_five_hour_limited and self.last_rpc.primary_resets_at:
                ui = run_ui_inspect()
                ekey = f"active-ui:{self.last_rpc.primary_resets_at}"
                if ui.get("limitDetected") and ekey not in state["completed"]:
                    self.active_ui_limit = {
                        "eventKey": ekey,
                        "resetsAt": self.last_rpc.primary_resets_at,
                        "documentTitle": ui.get("documentTitle") or "",
                        "limitTexts": ui.get("limitTexts") or [],
                        "detectedAt": now_ts(),
                    }
                    log(
                        f"Detected active-UI 5h limit (doc={self.active_ui_limit['documentTitle']!r}, "
                        f"resetAt={fmt_local_time(self.last_rpc.primary_resets_at)})",
                        self.log_path,
                    )
                    send_windows_notification(
                        "ChatGPT Auto-Continue 已监测到限额",
                        f"预计恢复时间：{fmt_local_time(self.last_rpc.primary_resets_at)}",
                        f'额度恢复后将向当前会话自动发送 "{self.message}"。',
                    )
            return {"status": "watching_no_limited_threads", "appRunning": True, "watchActiveUi": True}

        ekey = self.active_ui_limit["eventKey"]
        rec_reset = self.active_ui_limit["resetsAt"]
        if self.last_rpc and self.last_rpc.is_five_hour_recovered(recorded_resets_at=rec_reset):
            log(
                f"5-hour limit RECOVERED (active-UI mode)! Waiting {self.grace_seconds}s settle time...",
                self.log_path,
            )
            time.sleep(self.grace_seconds)
            res = deliver_via_ui(None, self.message, dry_run=False)
            log(f"Active-UI delivery response: {json.dumps(res, ensure_ascii=False)}", self.log_path)
            if res.get("ok"):
                state["completed"][ekey] = {
                    "threadId": None,
                    "title": self.active_ui_limit.get("documentTitle", ""),
                    "message": self.message,
                    "resumedAt": now_ts(),
                    "method": res.get("method"),
                    "verified": bool(res.get("submitted")),
                    "detail": "active-ui composer cleared after submit",
                }
                save_state(state, self.state_path)
                self.active_ui_limit = None
                send_windows_notification(
                    "ChatGPT Auto-Continue",
                    "5小时额度已恢复",
                    f'已向当前 ChatGPT 会话自动发送 "{self.message}"。',
                )
                return {"status": "triggered", "results": {"active-ui": True}}
            return {"status": "triggered", "results": {"active-ui": False}}

        return {
            "status": "waiting_for_reset",
            "mode": "active-ui",
            "earliestResetAt": rec_reset,
            "secondsRemaining": int(rec_reset - now_ts()) if rec_reset else None,
        }

    def tick(self) -> dict[str, Any]:
        state = load_state(self.state_path)
        state["lastCheckAt"] = now_ts()

        app_running = is_chatgpt_app_running()
        if self.only_when_chatgpt_running and not app_running:
            save_state(state, self.state_path)
            return {"status": "idle_chatgpt_not_running"}

        limited = find_limited_threads(five_hour_only=self.five_hour_only)
        pending = [t for t in limited if t.event_key not in state["completed"]]

        if not pending:
            state["pendingThreads"] = []
            save_state(state, self.state_path)
            if self.watch_active_ui and app_running:
                return self._tick_active_ui_fallback(state)
            return {"status": "watching_no_limited_threads", "appRunning": app_running}

        earliest_reset = min(
            (t.primary_resets_at for t in pending if t.primary_resets_at),
            default=None,
        )

        for t in pending:
            if t.event_key not in self.notified_limits:
                self.notified_limits.add(t.event_key)
                log(
                    f"Detected 5h usage limit on thread={t.thread_id} "
                    f"(title={t.title[:45]!r}, resetAt={fmt_local_time(t.primary_resets_at)}, "
                    f"locked={t.has_active_desktop_lock})",
                    self.log_path,
                )
                send_windows_notification(
                    "ChatGPT Auto-Continue 已监测到限额",
                    f"预计恢复时间：{fmt_local_time(t.primary_resets_at)}",
                    f'额度恢复后将自动发送 "{self.message}"。',
                )

        rpc_interval = self._compute_rpc_interval(earliest_reset)
        if self.last_rpc is None or (now_ts() - self.last_rpc_at) >= rpc_interval:
            self.last_rpc = read_rate_limits_rpc()
            self.last_rpc_at = now_ts()
            if self.last_rpc.ok:
                log(
                    f"RPC rateLimits: allowed={self.last_rpc.ordinary_usage_allowed} "
                    f"5h={self.last_rpc.primary_used_percent}% "
                    f"resetAt={fmt_local_time(self.last_rpc.primary_resets_at)} "
                    f"weekly={self.last_rpc.secondary_used_percent}%",
                    self.log_path,
                )
            else:
                log(f"RPC rateLimits error: {self.last_rpc.error}", self.log_path)

        state["pendingThreads"] = [asdict(t) for t in pending]
        if self.last_rpc:
            state["lastRateLimits"] = asdict(self.last_rpc)
        save_state(state, self.state_path)

        if self.last_rpc and self.last_rpc.is_five_hour_recovered(recorded_resets_at=earliest_reset):
            log(
                f"5-hour limit RECOVERED! (allowed={self.last_rpc.ordinary_usage_allowed}, "
                f"used={self.last_rpc.primary_used_percent}%). Waiting {self.grace_seconds}s settle time...",
                self.log_path,
            )
            time.sleep(self.grace_seconds)

            results = {}
            for t in pending:
                results[t.thread_id] = self._send_and_verify(t, state)
            return {"status": "triggered", "results": results}

        return {
            "status": "waiting_for_reset",
            "pendingCount": len(pending),
            "earliestResetAt": earliest_reset,
            "secondsRemaining": int(earliest_reset - now_ts()) if earliest_reset else None,
        }

    def run_forever(self, poll_interval: float = 5.0, once: bool = False) -> None:
        APP_STATE_DIR.mkdir(parents=True, exist_ok=True)
        proc_lock = ExclusiveFileLock(LOCK_FILE)
        if not once:
            if not proc_lock.acquire():
                log("Another ChatGPT Auto-Continue watcher is already running; exiting.", self.log_path)
                return
            try:
                PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
            except Exception:
                pass

        def _handle_sig(signum: int, _frame: Any) -> None:
            log(f"Received signal {signum}; shutting down watcher.", self.log_path)
            self.stop_requested = True

        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)

        ui_check = run_ui_inspect()
        uia_ok = ui_check.get("uiaAvailable")
        codex_path = resolve_codex_bin()
        log(
            f"ChatGPT Auto-Continue (Windows) watcher started (pid={os.getpid()}, message={self.message!r}, "
            f"mode={self.mode}, five_hour_only={self.five_hour_only}, watch_active_ui={self.watch_active_ui}, "
            f"uiBackend=com-UIAutomationCore, codex={codex_path}, uiaAvailable={uia_ok})",
            self.log_path,
        )

        try:
            while not self.stop_requested:
                try:
                    self.tick()
                except Exception as e:
                    log(f"Tick error: {e}", self.log_path)
                if once:
                    break
                for _ in range(int(max(1, poll_interval))):
                    if self.stop_requested:
                        break
                    time.sleep(1.0)
        finally:
            try:
                if not once and PID_FILE.is_file() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    PID_FILE.unlink()
            except Exception:
                pass
            if not once:
                proc_lock.release()


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def cmd_status(_args: argparse.Namespace) -> int:
    app_running = is_chatgpt_app_running()
    ui = run_ui_inspect()
    rpc = read_rate_limits_rpc()
    limited = find_limited_threads(five_hour_only=False)
    state = load_state()

    watcher_pid = None
    watcher_alive = False
    if PID_FILE.is_file():
        try:
            watcher_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            watcher_alive = is_pid_alive(watcher_pid)
        except Exception:
            watcher_alive = False

    report = {
        "now": fmt_local_time(now_ts()),
        "platform": "windows",
        "pythonBin": sys.executable,
        "codexBin": str(resolve_codex_bin()),
        "uiBackend": "native-com-UIAutomationCore",
        "chatgptAppRunning": app_running,
        "watcher": {"alive": watcher_alive, "pid": watcher_pid},
        "rateLimitsRpc": {
            **asdict(rpc),
            "primaryResetsAtLocal": fmt_local_time(rpc.primary_resets_at),
            "secondaryResetsAtLocal": fmt_local_time(rpc.secondary_resets_at),
            "isFiveHourLimited": rpc.is_five_hour_limited,
            "isWeeklyLimited": rpc.is_weekly_limited,
        },
        "uiInspect": ui,
        "limitedThreads": [
            {
                **asdict(t),
                "limitEventLocal": fmt_local_time(t.limit_event_ts),
                "primaryResetsAtLocal": fmt_local_time(t.primary_resets_at),
                "alreadyCompletedByWatcher": t.event_key in state.get("completed", {}),
            }
            for t in limited
        ],
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="chatgpt-auto-continue",
        description="Auto-continue Windows ChatGPT/Codex Desktop threads when the 5-hour usage limit resets.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show live ChatGPT status, UI banner check, RPC rate limits, and limited threads")
    sub.add_parser("inspect-ui", help="Inspect ChatGPT.exe UI via Windows UI Automation helper")
    sub.add_parser("rate-limits", help="Query official codex app-server account/rateLimits/read")

    p_watch = sub.add_parser("watch", help="Run the 5-hour usage limit watcher daemon")
    p_watch.add_argument("--message", default="Continue", help='Message to send upon recovery (default: "Continue")')
    p_watch.add_argument("--mode", choices=["auto", "ui", "cli"], default="auto")
    p_watch.add_argument("--all-limits", action="store_true", help="Also watch non-5h limits (default: 5h only)")
    p_watch.add_argument("--poll-interval", type=float, default=5.0)
    p_watch.add_argument("--grace-seconds", type=float, default=4.0)
    p_watch.add_argument("--once", action="store_true", help="Run a single watch tick and exit")
    p_watch.add_argument("--allow-when-closed", action="store_true", help="Watch even when ChatGPT.exe is not running")
    p_watch.add_argument(
        "--watch-active-ui",
        action="store_true",
        help="Also watch active ChatGPT window limit banner when no local rollout transcript exists (for cloud chats)",
    )

    p_send = sub.add_parser("send-now", help="Manually trigger (or dry-run) sending Continue to a thread")
    p_send.add_argument("--thread-id", help="Target thread UUID (defaults to latest limited thread)")
    p_send.add_argument("--current", action="store_true", help="Target the currently open ChatGPT conversation directly")
    p_send.add_argument("--message", default="Continue")
    p_send.add_argument("--dry-run", action="store_true")
    p_send.add_argument("--force", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "status":
        return cmd_status(args)
    if args.command == "inspect-ui":
        print(json.dumps(run_ui_inspect(), indent=2, ensure_ascii=False))
        return 0
    if args.command == "rate-limits":
        rl = read_rate_limits_rpc()
        print(
            json.dumps(
                {
                    **asdict(rl),
                    "primaryResetsAtLocal": fmt_local_time(rl.primary_resets_at),
                    "secondaryResetsAtLocal": fmt_local_time(rl.secondary_resets_at),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0 if rl.ok else 1
    if args.command == "watch":
        w = AutoContinueWatcher(
            message=args.message,
            mode=args.mode,
            five_hour_only=not args.all_limits,
            grace_seconds=args.grace_seconds,
            only_when_chatgpt_running=not args.allow_when_closed,
            watch_active_ui=args.watch_active_ui,
        )
        w.run_forever(poll_interval=args.poll_interval, once=args.once)
        return 0
    if args.command == "send-now":
        tid: Optional[str] = None if args.current else args.thread_id
        if not args.current and not tid:
            limited = find_limited_threads(five_hour_only=False)
            if limited:
                tid = limited[0].thread_id
            elif args.dry_run:
                # For --dry-run convenience, allow inspecting the currently open window
                tid = None
            else:
                print(
                    json.dumps(
                        {"ok": False, "error": "no limited thread found; pass --thread-id <UUID> or --current"},
                        ensure_ascii=False,
                    )
                )
                return 1
        res = deliver_via_ui(tid, args.message, dry_run=args.dry_run, force=args.force)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
