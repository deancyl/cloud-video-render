"""Windows desktop host shell for Cloud Video Render Studio.

Combines the battle-tested patterns from colab-video-gui and colab-image-gui:
- pythonw-safe `ensure_valid_stdio`, bounded log file, and global excepthooks
- `compute_disk_build_id` monitoring .py/.html/.js/.css for live `buildStale` detection
- `SO_EXCLUSIVEADDRUSE` port probing + Win32 Mutex single-instance guard
- Isolated Edge/Chrome `--app` window (never passing CREATE_NO_WINDOW to browser GUI)
- `pystray` system tray with explicit offline-safe exit vs. explicit GPU release
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

APP_ID = "cloud-video-render"
APP_TITLE = "Cloud Video Render Studio"
DEFAULT_PORT = 18815
MUTEX_NAME = "Local\\CloudVideoRenderStudioSingleInstance"


@dataclass(frozen=True)
class ShellConfig:
    app_id: str = APP_ID
    app_title: str = APP_TITLE
    app_subtitle: str = "离线云端视频渲染台"
    default_port: int = DEFAULT_PORT
    mutex_name: str = MUTEX_NAME
    tray_icon_name: str = "CloudVideoRenderStudio"


def ensure_valid_stdio(logs_dir: Path) -> None:
    """Protect pythonw.exe (where sys.stdout/sys.stderr are None) from crashing uvicorn/print."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        fp = open(logs_dir / "stdio.log", "a", encoding="utf-8", errors="replace")
    except OSError:
        fp = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = fp
    if sys.stderr is None:
        sys.stderr = fp


def append_bounded_log(path: Path, line: str, *, max_bytes: int = 2 * 1024 * 1024) -> None:
    """Append UTF-8 log line while keeping log size bounded."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > max_bytes:
        try:
            tail = path.read_bytes()[-(max_bytes // 2):]
            path.write_bytes(tail)
        except OSError:
            pass
    with open(path, "a", encoding="utf-8", errors="replace") as fh:
        fh.write(line)


def compute_disk_build_id(src_dir: Path) -> str:
    """Hash mtime+size across .py/.html/.js/.css so backend and frontend updates both trigger buildStale."""
    h = hashlib.sha256()
    root = Path(src_dir).resolve()
    patterns = ("*.py", "*.html", "*.js", "*.css")
    files: List[Path] = []
    for pat in patterns:
        files.extend(root.rglob(pat))
    for p in sorted({f.resolve() for f in files}):
        if "__pycache__" in p.parts:
            continue
        try:
            st = p.stat()
            rel = p.relative_to(root).as_posix()
            h.update(f"{rel}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
        except OSError:
            continue
    return h.hexdigest()[:12]


def find_available_port(start_port: int = DEFAULT_PORT, max_tries: int = 25) -> int:
    for offset in range(max_tries):
        port = int(start_port) + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"Unable to bind any port in range {start_port}..{start_port + max_tries - 1}")


def _local_urlopen(url: str, timeout: float = 2.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(url, timeout=timeout)


def wait_for_server_ready(port: int, app_id: str = APP_ID, timeout_sec: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    url = f"http://127.0.0.1:{port}/api/health"
    while time.monotonic() < deadline:
        with contextlib.suppress(Exception):
            with _local_urlopen(url, timeout=1.5) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if data.get("app") == app_id and data.get("ok"):
                        return True
        time.sleep(0.25)
    return False


def runtime_info_path(data_dir: Path) -> Path:
    return Path(data_dir).resolve() / "gui_runtime.json"


def write_gui_runtime_info(data_dir: Path, *, port: int, url: str, app_id: str = APP_ID) -> Path:
    target = runtime_info_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    payload = {
        "app": app_id,
        "port": int(port),
        "url": str(url),
        "pid": os.getpid(),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()
    return target


def read_gui_runtime_info(data_dir: Path) -> Dict[str, Any]:
    path = runtime_info_path(data_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clear_gui_runtime_info(data_dir: Path, *, only_pid: Optional[int] = None) -> None:
    path = runtime_info_path(data_dir)
    if not path.is_file():
        return
    if only_pid is not None:
        info = read_gui_runtime_info(data_dir)
        if info.get("pid") not in (None, only_pid):
            return
    with contextlib.suppress(OSError):
        path.unlink()


def acquire_single_instance_mutex(mutex_name: str = MUTEX_NAME) -> tuple[Optional[int], bool]:
    """Return (handle, already_running) using Win32 CreateMutexW."""
    if os.name != "nt":
        return None, False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    last_err = kernel32.GetLastError()
    return (int(handle) if handle else None), (last_err == 183)


def focus_existing_gui_window(app_title: str = APP_TITLE) -> bool:
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        found: List[int] = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if app_title.lower() in buf.value.lower():
                found.append(int(hwnd))
                return False
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        if not found:
            return False
        hwnd = found[0]
        user32.ShowWindow(hwnd, 9 if user32.IsIconic(hwnd) else 5)
        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            user32.AllowSetForegroundWindow(0xFFFFFFFF)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return True
    except Exception:
        return False


def _find_chromium_browser() -> Optional[str]:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path(os.environ.get("LOCALAPPDATA", "")) / r"Microsoft\Edge\Application\msedge.exe"),
        str(Path(os.environ.get("LOCALAPPDATA", "")) / r"Google\Chrome\Application\chrome.exe"),
        shutil.which("msedge"),
        shutil.which("chrome"),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(Path(cand).resolve())
    return None


def launch_app_window(
    url: str,
    *,
    app_title: str = APP_TITLE,
    data_dir: Path,
    log_fn: Optional[Callable[[str], None]] = None,
) -> bool:
    """Activate existing GUI window or spawn Edge/Chrome --app with isolated user-data-dir."""
    if focus_existing_gui_window(app_title):
        return True

    browser = _find_chromium_browser()
    profile_dir = (data_dir / "cvr-profile").resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    if browser:
        args = [
            browser,
            f"--app={url}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1280,820",
        ]
        # Never pass CREATE_NO_WINDOW to browser GUI host!
        si = None
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 1  # SW_SHOWNORMAL
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            startupinfo=si,
            close_fds=True,
        )
        if log_fn:
            log_fn(f"已唤起独立桌面窗口: {url}")
        return True

    import webbrowser

    webbrowser.open(url)
    if log_fn:
        log_fn(f"未检测到 Edge/Chrome，已回退默认浏览器打开: {url}")
    return True


def _load_tray_image(assets_dir: Path):
    from PIL import Image, ImageDraw

    ico_path = assets_dir / "logo.ico"
    if ico_path.is_file():
        try:
            return Image.open(ico_path).convert("RGBA")
        except Exception:
            pass
    img = Image.new("RGBA", (64, 64), (15, 23, 42, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((6, 6, 58, 58), radius=14, fill=(37, 99, 235, 255))
    draw.polygon([(22, 18), (47, 32), (22, 46)], fill=(255, 255, 255, 255))
    draw.ellipse((42, 40, 54, 52), fill=(34, 197, 94, 255))
    return img


def run_tray_main_loop(
    shell_cfg: ShellConfig,
    *,
    url: str,
    data_dir: Path,
    assets_dir: Path,
    outputs_dir: Path,
    stop_event: threading.Event,
    on_release_gpu: Callable[[], None],
    on_exit_cleanup: Callable[[], None],
    log_fn: Callable[[str], None],
) -> None:
    """Run pystray system tray loop with offline-safe exit and explicit GPU release."""
    try:
        import pystray

        img = _load_tray_image(assets_dir)

        def on_open(_icon, _item):
            threading.Thread(
                target=launch_app_window,
                args=(url,),
                kwargs={"app_title": shell_cfg.app_title, "data_dir": data_dir, "log_fn": log_fn},
                daemon=True,
            ).start()

        def on_open_outputs(_icon, _item):
            outputs_dir.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                subprocess.Popen(
                    ["explorer.exe", str(outputs_dir.resolve())],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

        def on_release(_icon, _item):
            log_fn("托盘请求：释放全部云端 GPU 算力...")
            threading.Thread(target=on_release_gpu, daemon=True).start()

        def on_exit(icon, _item):
            log_fn("托盘请求：退出桌面端（保留已脱钩的离线云渲染任务）...")
            stop_event.set()
            with contextlib.suppress(Exception):
                on_exit_cleanup()
            with contextlib.suppress(Exception):
                icon.stop()
            os._exit(0)

        menu = pystray.Menu(
            pystray.MenuItem(f"打开 {shell_cfg.app_title}", on_open, default=True),
            pystray.MenuItem("打开输出目录", on_open_outputs),
            pystray.MenuItem("释放云端 GPU（停止全部算力）", on_release),
            pystray.MenuItem("退出桌面端（保留离线云渲染）", on_exit),
        )
        tooltip = f"{shell_cfg.app_title} ({shell_cfg.app_subtitle})"
        icon = pystray.Icon(shell_cfg.tray_icon_name, img, tooltip, menu)

        def _watch():
            stop_event.wait()
            with contextlib.suppress(Exception):
                icon.stop()

        threading.Thread(target=_watch, daemon=True).start()
        icon.run()
    except Exception as exc:
        log_fn(f"系统托盘不可用 ({exc})，转入后台常驻。")
        while not stop_event.is_set():
            time.sleep(0.5)


def install_excepthooks(log_fn: Callable[[str], None]) -> None:
    def _sys_excepthook(exc_type, exc_val, exc_tb) -> None:
        tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
        log_fn(f"[UNCAUGHT] {tb.strip()}")

    def _thread_excepthook(t_args) -> None:
        tb = "".join(traceback.format_exception(t_args.exc_type, t_args.exc_value, t_args.exc_traceback))
        log_fn(f"[THREAD_UNCAUGHT:{getattr(t_args.thread, 'name', '?')}] {tb.strip()}")

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook
