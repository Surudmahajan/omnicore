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

void handleIncomingUnivoSso().then(() => {
  replaceAuthCardWithUnivoPortal();
  const root = document.getElementById("root") || document.body;
  const obs = new MutationObserver(() => replaceAuthCardWithUnivoPortal());
  obs.observe(root, { childList: true, subtree: true });
  window.addEventListener("hashchange", () => {
    void handleIncomingUnivoSso();
    setTimeout(replaceAuthCardWithUnivoPortal, 50);
  });
});
