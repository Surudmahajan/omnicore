from pathlib import Path
import json

BACKEND_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BACKEND_DIR.parent / "frontend"


def test_headless_hooks_and_pages_contract():
    if not FRONTEND_DIR.exists():
        # In isolated CI checkouts of backend only, verify built static SPA exists cleanly
        assert (BACKEND_DIR / "static" / "index.html").exists()
        assert list((BACKEND_DIR / "static").rglob("*.map")) == []
        return

    hooks_dir = FRONTEND_DIR / "src" / "hooks"
    expected_hooks = [
        "index.js",
        "useAuthForm.js",
        "useBuildPilot.js",
        "useDataExplorer.js",
        "useDatasetDetail.js",
        "useApiConsole.js",
        "useDashboard.js",
        "useUrlExtractor.js",
        "useAdminPanel.js",
        "useHomeData.js",
    ]
    for fname in expected_hooks:
        assert (hooks_dir / fname).exists(), f"Missing headless hook module: {fname}"

    page_hook_bindings = {
        "Home.js": "useHomeData",
        "Login.js": "useLoginForm",
        "Register.js": "useRegisterForm",
        "BuildPilot.js": "useBuildPilot",
        "DataExplorer.js": "useDataExplorer",
        "DatasetDetail.js": "useDatasetDetail",
        "ApiConsole.js": "useApiConsole",
        "Dashboard.js": "useDashboard",
        "UrlExtractor.js": "useUrlExtractor",
        "Admin.js": "useAdminPanel",
    }
    pages_dir = FRONTEND_DIR / "src" / "pages"
    for page_name, hook_name in page_hook_bindings.items():
        text = (pages_dir / page_name).read_text(encoding="utf-8")
        assert hook_name in text, f"{page_name} must consume headless hook {hook_name}"
        assert "fetch(" not in text, f"{page_name} must not call fetch() directly"

    assert (FRONTEND_DIR / "FRONTEND_REDESIGN_GUIDE.md").exists()


def test_built_static_bundle_is_valid_and_sourcemap_free():
    static_dir = BACKEND_DIR / "static"
    assert (static_dir / "index.html").exists()
    manifest_path = static_dir / "asset-manifest.json"
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "files" in manifest and "main.js" in manifest["files"]
    assert list(static_dir.rglob("*.map")) == []
