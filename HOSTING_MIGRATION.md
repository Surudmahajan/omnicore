# OmniCore — Zero-Rewrite Always-On Hosting Guide

Because OmniCore uses standard `Dockerfile` packaging + external PostgreSQL (Neon) + external 2-way object storage (Hugging Face + Backblaze B2), you can move off Render's 15-minute free-tier sleep anytime with **zero application code changes**.

## Required Environment Variables (Any Host)
Copy your exact production variables from Render:
- `ENVIRONMENT=production`
- `DATABASE_URL=postgresql+psycopg2://...` *(Neon)*
- `JWT_SECRET=...` *(>= 32 chars)*
- `ADMIN_EMAILS=...`
- `PUBLIC_BASE_URL`, `FRONTEND_URL`, `ALLOWED_ORIGINS` -> point to the new host URL
- `OPENROUTER_API_KEY`, `NVIDIA_API_KEY`, `NVIDIA_MODEL`, `AI_PROVIDER_ORDER`
- `STORAGE_PRIMARY=hf`, `STORAGE_SECONDARY=s3`, `HF_TOKEN`, `HF_ORG_NAME`
- `S3_ENDPOINT_URL`, `S3_REGION=us-east-005`, `S3_BUCKET=omnicore-backup`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_PREFIX=omnicore-registry`

## Portable Deployment Options (Same `Dockerfile`)
1. **Always-On Cloud Container (Railway / Fly.io / Render Starter):**
   - Point directly to `ocdone/backend/Dockerfile` (`PORT=7860` default, or host-injected `$PORT`).
   - Startup automatically runs `alembic upgrade head && uvicorn main:app`.
2. **Hugging Face Docker Space (Free Persistent CPU Tier):**
   - Create a Docker Space -> set secrets above in **Space Settings -> Variables & Secrets** -> push `ocdone/backend/`.
3. **Any Ubuntu VPS (Docker Compose / Coolify / Caddy HTTPS):**
   ```bash
   docker build -t omnicore-api .
   docker run -d --restart unless-stopped -p 7860:7860 --env-file .env.prod omnicore-api
   ```
4. **Health Probe URL:** `GET /health` returns HTTP `200` with `database`, `datasets`, `storage_configured`, and `uptime_s`.
