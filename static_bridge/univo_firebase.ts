/**
 * OmniCore UI Bridge -> Central Univo SSO
 * - Handles incoming `#univo_sso=<firebase_id_token>` from Univo Web.
 * - Replaces standalone #/login & #/register forms with a direct "Sign in via Univo" flow
 *   (Univo Web `#/sso-authorize` on Web; `#/desktop-auth` loopback on OmniCore.exe Desktop).
 */
interface FirebaseWebConfig {
  configured?: boolean;
  univoUrl?: string;
}

const TOKEN_KEY = "omnicore_access_token";
const REFRESH_KEY = "omnicore_refresh_token";
const USER_KEY = "omnicore_user";

let cachedConfig: FirebaseWebConfig | null = null;
let cachedDesktopMode: boolean | null = null;
let desktopPollTimer: number | null = null;

interface ExtractorPreviewCache {
  source_url?: string;
  extract_mode?: string;
  record_count?: number;
  sample_records?: Record<string, unknown>[];
}

let lastExtractorPreview: ExtractorPreviewCache | null = null;
let fetchPatched = false;

function triggerTextDownload(filename: string, content: string, mime: string): void {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function recordsToCsv(rows: Record<string, unknown>[]): string {
  if (!rows.length) return "";
  const headers: string[] = [];
  for (const r of rows) {
    for (const k of Object.keys(r)) {
      if (!headers.includes(k)) headers.push(k);
    }
  }
  const esc = (v: unknown): string => {
    const s = v === null || v === undefined ? "" : typeof v === "object" ? JSON.stringify(v) : String(v);
    return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  return [headers.map(esc).join(","), ...rows.map((r) => headers.map((h) => esc(r[h])).join(","))].join("\r\n");
}

function installPreviewFetchTap(): void {
  if (fetchPatched || typeof window.fetch !== "function") return;
  fetchPatched = true;
  const origFetch = window.fetch.bind(window);
  window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const res = await origFetch(input, init);
    try {
      const reqUrl = typeof input === "string" ? input : input instanceof Request ? input.url : String(input);
      if (reqUrl.includes("/my-datasets/preview") && res.ok) {
        const cloned = res.clone();
        const body = (await cloned.json()) as { data?: ExtractorPreviewCache };
        if (body?.data && Array.isArray(body.data.sample_records)) {
          lastExtractorPreview = body.data;
        }
      }
    } catch {
      // ignore tap parse errors
    }
    return res;
  };
}

function makeExtractorBtn(label: string, onClick: () => void): HTMLButtonElement {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = label;
  b.style.cssText =
    "display:inline-flex;align-items:center;gap:4px;border-radius:6px;border:1px solid #34322C;background:#141412;padding:4px 10px;font-size:12px;color:#D8C49A;cursor:pointer;transition:border-color .15s;";
  b.onmouseenter = () => {
    b.style.borderColor = "rgba(198,170,117,0.65)";
  };
  b.onmouseleave = () => {
    b.style.borderColor = "#34322C";
  };
  b.onclick = onClick;
  return b;
}

async function downloadPublishedExport(slug: string, fmt: "json" | "csv"): Promise<void> {
  const tok = localStorage.getItem(TOKEN_KEY) || "";
  const res = await fetch(`/api/v1/my-datasets/${encodeURIComponent(slug)}/export?format=${fmt}`, {
    headers: tok ? { Authorization: `Bearer ${tok}` } : {},
    credentials: "include",
  });
  if (!res.ok) return;
  const text = await res.text();
  triggerTextDownload(`${slug}.${fmt}`, text, fmt === "csv" ? "text/csv;charset=utf-8" : "application/json;charset=utf-8");
}

function enhanceExtractorUi(): void {
  const h = window.location.hash || "";
  if (!h.includes("/extractor")) return;

  // 1) Add Download JSON & Download CSV buttons into "Extracted JSON Preview" header bar
  const spans = Array.from(document.querySelectorAll<HTMLElement>("span"));
  const titleSpan = spans.find((s) => s.textContent?.trim() === "Extracted JSON Preview");
  if (titleSpan) {
    const headerBar = titleSpan.parentElement?.parentElement;
    if (headerBar && !headerBar.querySelector("[data-oc-json-dl]")) {
      const actions = document.createElement("div");
      actions.setAttribute("data-oc-json-dl", "1");
      actions.style.cssText = "display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;";

      const slugFromUrl = (): string => {
        try {
          const u = new URL(lastExtractorPreview?.source_url || "");
          return (u.hostname.replace(/^www\./, "") + u.pathname).replace(/[^a-z0-9]+/gi, "-").replace(/^-|-$/g, "").slice(0, 48) || "extracted";
        } catch {
          return "extracted";
        }
      };

      const dlJson = makeExtractorBtn("Download JSON", () => {
        if (lastExtractorPreview?.sample_records?.length) {
          triggerTextDownload(
            `${slugFromUrl()}.json`,
            JSON.stringify(lastExtractorPreview.sample_records, null, 2),
            "application/json;charset=utf-8",
          );
          return;
        }
        const pre = headerBar.parentElement?.querySelector("pre code");
        if (pre?.textContent) {
          triggerTextDownload("omnicore-preview.json", pre.textContent, "application/json;charset=utf-8");
        }
      });

      const dlCsv = makeExtractorBtn("Download CSV", () => {
        if (lastExtractorPreview?.sample_records?.length) {
          const csv = recordsToCsv(lastExtractorPreview.sample_records);
          if (csv) triggerTextDownload(`${slugFromUrl()}.csv`, csv, "text/csv;charset=utf-8");
        }
      });

      actions.appendChild(dlJson);
      actions.appendChild(dlCsv);
      const existingCopy = headerBar.querySelector("button");
      if (existingCopy && existingCopy.parentElement === headerBar) {
        headerBar.insertBefore(actions, existingCopy);
      } else {
        headerBar.appendChild(actions);
      }
    }
  }

  // 2) Add JSON / CSV export buttons next to Refresh/Delete on published custom APIs
  const codes = Array.from(document.querySelectorAll<HTMLElement>("code"));
  for (const codeEl of codes) {
    const m = /\/my-datasets\/([a-z0-9-]+)\/data/i.exec(codeEl.textContent || "");
    if (!m) continue;
    const slug = m[1];
    const row = codeEl.closest<HTMLElement>("div.flex.flex-wrap.items-center.justify-between");
    if (!row || row.getAttribute("data-oc-export-added") === "1") continue;
    const btnGroup = row.lastElementChild as HTMLElement | null;
    if (!btnGroup) continue;
    row.setAttribute("data-oc-export-added", "1");
    const jsonBtn = makeExtractorBtn("JSON", () => void downloadPublishedExport(slug, "json"));
    const csvBtn = makeExtractorBtn("CSV", () => void downloadPublishedExport(slug, "csv"));
    btnGroup.prepend(csvBtn);
    btnGroup.prepend(jsonBtn);
  }
}

async function getConfig(): Promise<FirebaseWebConfig> {
  if (cachedConfig) return cachedConfig;
  try {
    const res = await fetch("/api/v1/auth/firebase-config", { cache: "no-store" });
    const body = (await res.json()) as { data?: FirebaseWebConfig };
    cachedConfig = body.data ?? {};
  } catch {
    cachedConfig = {};
  }
  return cachedConfig;
}

async function isDesktopMode(): Promise<boolean> {
  if (cachedDesktopMode !== null) return cachedDesktopMode;
  try {
    const res = await fetch("/health", { cache: "no-store" });
    const data = (await res.json()) as { desktop_mode?: boolean };
    cachedDesktopMode = Boolean(data.desktop_mode);
  } catch {
    cachedDesktopMode = false;
  }
  return cachedDesktopMode;
}

async function exchangeIdToken(idToken: string): Promise<void> {
  const res = await fetch("/api/v1/auth/univo-handoff", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ id_token: idToken }),
    credentials: "include",
  });
  const payload = (await res.json()) as {
    detail?: string;
    data?: { access_token?: string; refresh_token?: string; user?: Record<string, unknown> };
  };
  if (!res.ok || !payload.data?.access_token || !payload.data?.user) {
    throw new Error(typeof payload.detail === "string" ? payload.detail : `Authentication failed (HTTP ${res.status})`);
  }
  localStorage.setItem(TOKEN_KEY, payload.data.access_token);
  if (payload.data.refresh_token) localStorage.setItem(REFRESH_KEY, payload.data.refresh_token);
  localStorage.setItem(USER_KEY, JSON.stringify(payload.data.user));
}

function showStatus(box: HTMLElement, text: string, isError = false): void {
  let msg = box.querySelector<HTMLElement>("[data-univo-msg]");
  if (!msg) {
    msg = document.createElement("div");
    msg.setAttribute("data-univo-msg", "1");
    msg.style.cssText =
      "margin-top:12px;padding:10px 12px;border-radius:10px;font-size:12.5px;line-height:1.45;text-align:center;";
    box.appendChild(msg);
  }
  msg.textContent = text;
  msg.style.border = isError ? "1px solid rgba(244,63,94,0.45)" : "1px solid rgba(227,199,138,0.4)";
  msg.style.background = isError ? "rgba(244,63,94,0.10)" : "rgba(227,199,138,0.10)";
  msg.style.color = isError ? "#fca5a5" : "#E3C78A";
}

function stopDesktopPolling(): void {
  if (desktopPollTimer !== null) {
    window.clearInterval(desktopPollTimer);
    desktopPollTimer = null;
  }
}

async function startUnivoAuthFlow(box: HTMLElement, btn: HTMLButtonElement): Promise<void> {
  const orig = btn.innerHTML;
  btn.disabled = true;
  btn.style.opacity = "0.75";
  try {
    if (await isDesktopMode()) {
      const startRes = await fetch("/api/v1/desktop/firebase-start?open=1", { cache: "no-store" });
      const startBody = (await startRes.json()) as {
        data?: { state?: string; authorize_url?: string; opened_browser?: boolean };
      };
      const authUrl = startBody.data?.authorize_url;
      const authState = startBody.data?.state;
      if (!authUrl || !authState) throw new Error("Unable to initiate Univo browser sign-in.");
      if (!startBody.data?.opened_browser) {
        window.open(authUrl, "_blank", "noopener,noreferrer");
      }
      showStatus(box, "Opened Univo in your browser. Complete sign-in there to connect OmniCore Desktop automatically…");
      stopDesktopPolling();
      desktopPollTimer = window.setInterval(async () => {
        try {
          const r = await fetch(`/api/v1/desktop/firebase-poll?state=${encodeURIComponent(authState)}`, {
            cache: "no-store",
          });
          const j = (await r.json()) as {
            data?: {
              status?: string;
              access_token?: string;
              refresh_token?: string;
              user?: Record<string, unknown>;
            };
          };
          if (j.data?.status === "completed" && j.data.access_token && j.data.user) {
            stopDesktopPolling();
            localStorage.setItem(TOKEN_KEY, j.data.access_token);
            if (j.data.refresh_token) localStorage.setItem(REFRESH_KEY, j.data.refresh_token);
            localStorage.setItem(USER_KEY, JSON.stringify(j.data.user));
            window.location.hash = "#/dashboard";
            window.location.reload();
          }
        } catch {
          // ignore poll failure
        }
      }, 1200);
      return;
    }

    const cfg = await getConfig();
    const univoBase = (cfg.univoUrl || "http://localhost:5173").replace(/\/$/, "");
    const nextOrigin = window.location.origin;
    window.location.href = `${univoBase}/#/sso-authorize?app=omnicore&next=${encodeURIComponent(nextOrigin)}`;
  } catch (err) {
    showStatus(box, err instanceof Error ? err.message : "Unable to start Univo sign-in.", true);
  } finally {
    btn.disabled = false;
    btn.style.opacity = "1";
    btn.innerHTML = orig;
  }
}

function replaceAuthCardWithUnivoPortal(): void {
  const h = window.location.hash || "";
  if (!h.includes("/login") && !h.includes("/register")) {
    stopDesktopPolling();
    return;
  }

  const form = document.querySelector<HTMLFormElement>("form");
  if (!form || form.getAttribute("data-univo-replaced") === "1") return;
  form.setAttribute("data-univo-replaced", "1");

  const card = form.parentElement;
  if (!card) return;

  // Hide legacy email/password fields & form inside OmniCore UI — logins flow strictly through Univo Web
  form.style.display = "none";
  for (const child of Array.from(card.children)) {
    const el = child as HTMLElement;
    const tag = el.tagName.toLowerCase();
    if (el !== form && (tag === "div" || tag === "p") && /don't have an account|already have an account/i.test(el.textContent || "")) {
      el.style.display = "none";
    }
  }

  if (card.querySelector("[data-univo-portal-card]")) return;

  const box = document.createElement("div");
  box.setAttribute("data-univo-portal-card", "1");
  box.style.cssText = "margin-top:14px;display:flex;flex-direction:column;gap:12px;text-align:center;";

  const info = document.createElement("p");
  info.style.cssText = "margin:0;font-size:13px;line-height:1.5;color:#B8B4AC;";
  info.textContent =
    "OmniCore uses your central Univo account and unified plan — no separate signup or password required.";

  const btn = document.createElement("button");
  btn.type = "button";
  btn.style.cssText =
    "width:100%;padding:12px 18px;border-radius:10px;border:1px solid #E3C78A;background:#E3C78A;color:#141412;font-size:14px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:8px;transition:opacity .15s;";
  btn.innerHTML = '<span>Continue with Univo Account &rarr;</span>';
  btn.onmouseenter = () => {
    btn.style.opacity = "0.92";
  };
  btn.onmouseleave = () => {
    btn.style.opacity = "1";
  };
  btn.onclick = () => void startUnivoAuthFlow(box, btn);

  const sub = document.createElement("p");
  sub.style.cssText = "margin:0;font-size:11.5px;color:#8D8B84;";
  sub.textContent = "Sign in with Google or Email on Univo and return automatically.";

  box.appendChild(info);
  box.appendChild(btn);
  box.appendChild(sub);
  card.appendChild(box);
}

async function handleIncomingUnivoSso(): Promise<void> {
  const hash = window.location.hash || "";
  const idx = hash.indexOf("univo_sso=");
  if (idx < 0) return;
  const raw = hash.slice(idx + "univo_sso=".length).split("&")[0];
  const token = decodeURIComponent(raw || "").trim();
  window.history.replaceState(null, "", "#/dashboard");
  if (!token) return;
  try {
    await exchangeIdToken(token);
    window.location.hash = "#/dashboard";
    window.location.reload();
  } catch (err) {
    console.error("Univo SSO handoff failed:", err);
  }
}

installPreviewFetchTap();
void handleIncomingUnivoSso().then(() => {
  replaceAuthCardWithUnivoPortal();
  enhanceExtractorUi();
  const root = document.getElementById("root") || document.body;
  const obs = new MutationObserver(() => {
    replaceAuthCardWithUnivoPortal();
    enhanceExtractorUi();
  });
  obs.observe(root, { childList: true, subtree: true });
  window.addEventListener("hashchange", () => {
    void handleIncomingUnivoSso();
    setTimeout(replaceAuthCardWithUnivoPortal, 50);
    setTimeout(enhanceExtractorUi, 80);
  });
});
