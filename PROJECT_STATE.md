# OmniCore — Project State

- **Canonical Local Folder:** `C:\Users\Snehal\.gemini\antigravity\scratch\omnicoredata\ocdone\backend`
  *(Note: ignore stale copies at `G:\omnicoredata`, `scratch\OmniCore`, or `scratch\omnicoredata\backend` — only `ocdone\backend` pushes to `origin`.)*
- **GitHub Repository:** `https://github.com/Surudmahajan/omnicore` (branch: `main`)
- **Production Backend:** Render (`omnicoreapi` / `https://omnicoreapi.onrender.com`), Postgres, 2-way storage (`HF_ORG_NAME=SurudMahajan/omnicore-registry` + S3 failover `omnicore-backup`), plus daily GitHub Actions sync (`.github/workflows/sync.yml`).

## Completed State
- `100` verified datasets across `11` domains + `15` Solution Packs, BuildPilot downloadable blueprints + URL-to-API failover, MCP connector, and Desktop installer (`OmniCoreSetup.exe`).
- **Commit `2db2a8b` (OOM & Memory Leak Fix):**
  - `ArduinoLibrariesConnector` now stream-parses `library_index.json` from a temp file object-by-object via `json.JSONDecoder().raw_decode()` (< 15 MB RAM instead of ~350 MB).
  - `SyncScheduler` uses `_SYNC_SEMAPHORE = 1`, `SYNC_STARTUP_DELAY_SECONDS = 60`, `SYNC_MAX_PER_CYCLE = 5`, sequential execution, and `gc.collect()` between syncs.
  - Closed `httpx.Client` connections in `BaseConnector.sync()`, streamed SHA-256 hashing without duplicate full-dataset JSON buffers, cleared `result.records`/`df` after upload, and cached the `boto3` S3 client in `storage.py`.
  - **Tests verified:** `69 passed` (`pytest -q`).

## Pending Next Steps
- Set `DISABLE_SCHEDULER=true` on Render if you want dataset syncs handled exclusively by GitHub Actions.
- **Univo Ecosystem Integration (Phase 3):** Wire OmniCore auth & Razorpay billing (`Free ₹0`, `Pro ₹50/mo`, `Max ₹200/mo`, Full Ecosystem vs Single-App) into the central **Univo** identity service (`Surudmahajan/univo`).
