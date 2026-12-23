# OmniCore PC Desktop App (Windows / macOS / Linux)

## Architecture & Secret Isolation
- Runs as a native local window (`desktop_app.py`) via `pywebview` (or chromeless Edge/Chrome `--app` fallback).
- **Zero Developer Secrets Bundled:** `.env`, `HF_TOKEN`, `OPENROUTER_API_KEY`, `NVIDIA_API_KEY`, `S3_SECRET_ACCESS_KEY`, and `DATABASE_URL` are **never** packaged into the desktop build.
- Every PC installation automatically creates an isolated local database + Parquet cache in `%LOCALAPPDATA%\OmniCore` (`~/.local/share/omnicore` on Linux) with its own random local `JWT_SECRET`.
- **Desktop-Only Dynamic URL-to-API:** When running in `DESKTOP_MODE=true`, `URL-to-API` unlocks `desktop_dynamic` (headless local browser DOM rendering on your PC RAM) while still enforcing SSRF checks, `robots.txt`, and CAPTCHA/login refusal.

## Quick Run (From Source)
```powershell
pip install -r requirements.txt -r requirements-desktop.txt
python desktop/make_icon.py
python desktop_app.py
```

## Build Standalone Windows `.exe` + Desktop Icon
```powershell
.\desktop\build_desktop.ps1
# Optional: create Desktop shortcut with OmniCore icon
.\desktop\create_shortcut.ps1
```
Output executable: `dist\OmniCore\OmniCore.exe`
