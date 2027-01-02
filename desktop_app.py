"""
OmniCore — Native PC Desktop Application Entrypoint
Launches an isolated, single-user OmniCore runtime on localhost with:
  - Per-user data folder (%LOCALAPPDATA%/OmniCore on Windows)
  - Per-install random JWT secret (zero developer secrets shipped!)
  - Desktop-only dynamic JS URL-to-API support enabled (DESKTOP_MODE=true)
  - Native desktop window via pywebview (or Edge/Chrome --app mode fallback)
"""
import logging
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser

import httpx

logger = logging.getLogger("omnicore.desktop")


def get_app_data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "OmniCore"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "OmniCore"
    return Path.home() / ".local" / "share" / "omnicore"


def get_or_create_desktop_secret(app_dir: Path) -> str:
    app_dir.mkdir(parents=True, exist_ok=True)
    key_file = app_dir / "desktop_secret.key"
    if key_file.exists():
        existing = key_file.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    fresh = secrets.token_hex(32)
    key_file.write_text(fresh, encoding="utf-8")
    return fresh


def configure_desktop_environment(app_dir: Path | None = None, port: int | None = None) -> int:
    """Configure isolated desktop env vars BEFORE importing backend modules."""
    target_dir = app_dir or get_app_data_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "database").mkdir(parents=True, exist_ok=True)
    (target_dir / "cache").mkdir(parents=True, exist_ok=True)

    chosen_port = port or _find_free_port()
    jwt_secret = get_or_create_desktop_secret(target_dir)

    # Set clean per-PC defaults (never overwrite explicit user overrides)
    os.environ["ENVIRONMENT"] = "desktop"
    os.environ["DESKTOP_MODE"] = "true"
    os.environ["DISABLE_SCHEDULER"] = "true"
    os.environ["JWT_SECRET"] = jwt_secret
    os.environ["DATABASE_PATH"] = (target_dir / "database" / "omnicore_desktop.db").as_posix()
    os.environ.pop("DATABASE_URL", None)
    os.environ["DATASET_STORAGE_PATH"] = (target_dir / "cache").as_posix()
    os.environ.setdefault("DESKTOP_REMOTE_API_URL", "https://omnicoreapi.onrender.com")
    os.environ.setdefault("UNIVO_APP_URL", "https://univosystems.vercel.app")
    os.environ.setdefault("FIREBASE_PROJECT_ID", "univo-35cf7")
    os.environ.setdefault("FIREBASE_WEB_API_KEY", "AIzaSyBqBseZyeJu3rh8Fso6vXuIlZYvs2krRg4")
    os.environ.setdefault("FIREBASE_WEB_AUTH_DOMAIN", "univo-35cf7.firebaseapp.com")
    os.environ.setdefault("FIREBASE_WEB_APP_ID", "1:197246109821:web:da0b7eaf4d54b073060914")
    os.environ["PUBLIC_BASE_URL"] = f"http://127.0.0.1:{chosen_port}"
    os.environ["FRONTEND_URL"] = f"http://127.0.0.1:{chosen_port}"
    os.environ["ALLOWED_ORIGINS"] = f"http://127.0.0.1:{chosen_port},http://localhost:{chosen_port}"
    return chosen_port


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=1.5)
            if r.status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def _open_fallback_app_window(url: str) -> None:
    """Open Edge/Chrome in clean chromeless --app window if pywebview isn't installed."""
    for exe in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge") or "",
        shutil.which("google-chrome") or "",
    ):
        if exe and Path(exe).exists():
            subprocess.Popen([exe, f"--app={url}", "--window-size=1320,860"])
            return
    webbrowser.open(url)


def _configure_frozen_streams(app_dir: Path) -> None:
    """Redirect stdout/stderr to desktop.log when running console=False on Windows."""
    app_dir.mkdir(parents=True, exist_ok=True)
    log_path = app_dir / "desktop.log"
    if sys.stdout is None or sys.stderr is None:
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8")],
        force=True,
    )


def _set_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Univo.OmniCore.Desktop.1")
    except Exception:
        pass


def _resolve_icon_path() -> Path | None:
    candidates = [
        Path("desktop/omnicore.ico"),
        Path(sys.executable).resolve().parent / "_internal" / "desktop" / "omnicore.ico",
        Path(sys.executable).resolve().parent / "desktop" / "omnicore.ico",
    ]
    for p in candidates:
        if p.exists():
            return p.resolve()
    return None


def _apply_win32_window_icon(icon_path: Path | None) -> None:
    """Explicitly apply WM_SETICON on Windows so taskbar & Alt-Tab always display omnicore.ico."""
    if sys.platform != "win32" or not icon_path or not icon_path.exists():
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        hicon_big = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
        hicon_small = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
        for _ in range(25):
            hwnd = user32.FindWindowW(None, "OmniCore — Developer Data Infrastructure")
            if hwnd:
                if hicon_big:
                    user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
                if hicon_small:
                    user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
                return
            time.sleep(0.2)
    except Exception:
        pass


def main() -> None:
    _set_windows_app_id()
    # When frozen with PyInstaller, ensure working directory resolves to bundle dir
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        bundle_dir = Path(sys._MEIPASS)
        os.chdir(bundle_dir)
        sys.path.insert(0, str(bundle_dir))
    else:
        backend_dir = Path(__file__).resolve().parent
        os.chdir(backend_dir)
        sys.path.insert(0, str(backend_dir))

    app_dir = get_app_data_dir()
    _configure_frozen_streams(app_dir)

    try:
        port = configure_desktop_environment(app_dir=app_dir)
        base_url = f"http://127.0.0.1:{port}"
        logger.info("Starting OmniCore Desktop on %s", base_url)

        import uvicorn
        from main import app

        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", log_config=None)
        server = uvicorn.Server(config)
        srv_thread = threading.Thread(target=server.run, daemon=True, name="omnicore-desktop-api")
        srv_thread.start()

        if not _wait_for_server(base_url, timeout_s=25.0):
            logger.error("OmniCore local backend failed to start within 25s.")
            sys.exit(1)

        try:
            import webview

            icon_candidate = _resolve_icon_path()
            kwargs = {
                "title": "OmniCore — Developer Data Infrastructure",
                "url": base_url,
                "width": 1320,
                "height": 860,
                "min_size": (960, 640),
            }
            webview.create_window(**kwargs)
            if icon_candidate:
                threading.Thread(
                    target=_apply_win32_window_icon, args=(icon_candidate,), daemon=True
                ).start()
            webview.start(icon=str(icon_candidate) if icon_candidate else None)
        except Exception as exc:
            logger.warning("pywebview unavailable (%s); falling back to browser --app window.", exc)
            _open_fallback_app_window(base_url)
            try:
                while srv_thread.is_alive():
                    time.sleep(1.0)
            except KeyboardInterrupt:
                pass
        finally:
            server.should_exit = True
    except Exception:
        logger.exception("Fatal error starting OmniCore Desktop")
        raise


if __name__ == "__main__":
    main()
