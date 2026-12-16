// Quantum Shield site worker.
//
// Everything is served from static assets except /manual*, which is a
// password-protected area that serves a private document from R2.
//
// Nothing sensitive lives in this repository:
//   - the document itself is an object in the private R2 bucket bound as
//     MANUAL_BUCKET (keys: manual.html, optionally manual.pdf, and
//     sia.html for the SIA guide at /manual/sia, and acronyms.html for the
//     acronym dictionary at /manual/acronyms);
//   - the credentials are Worker secrets, one pair per reader:
//     MANUAL_USER / MANUAL_PASSWORD for the first, then MANUAL_USER2 /
//     MANUAL_PASSWORD2, MANUAL_USER3 / MANUAL_PASSWORD3, and so on
//     (optionally MANUAL_SESSION_SECRET for extra key material).
//     Deleting a pair revokes that reader, including any open session.
// If no complete pair is set the area fails closed.

const COOKIE = "__Secure-qs_manual";
const SESSION_TTL = 7 * 24 * 60 * 60; // seconds
const HTML_KEY = "manual.html";
const PDF_KEY = "manual.pdf";
const SIA_KEY = "sia.html"; // SIA field guide + training, served at /manual/sia
const ACRO_KEY = "acronyms.html"; // acronym dictionary, served at /manual/acronyms
const PDF_NAME = "RMF_Authorization_Field_Manual_2nd_Edition.pdf";
const FAIL_DELAY_MS = 900;

const enc = new TextEncoder();

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/manual" || path.startsWith("/manual/")) {
      try {
        return await handleManual(request, env, url);
      } catch (err) {
        console.error("manual route error", err && err.stack ? err.stack : err);
        return page(500, shell("Something went wrong", `<p class="msg err">Something went wrong on our side. Please try again in a moment.</p>`));
      }
    }
    return env.ASSETS.fetch(request);
  },
};

async function handleManual(request, env, url) {
  const path = url.pathname.replace(/\/+$/, "") || "/";
  const method = request.method;

  if (url.pathname !== path) return redirect(path + url.search, 308);

  if (accounts(env).length === 0) {
    return page(503, shell("Not available", `<p class="msg">This area hasn't been set up yet.</p>`));
  }

  if (path === "/manual/login") {
    if (method !== "POST") return redirect("/manual", 303);
    return login(request, env, url);
  }

  if (path === "/manual/logout") {
    return redirect("/manual?signedout=1", 303, { "Set-Cookie": clearCookie() });
  }

  if (method !== "GET" && method !== "HEAD") {
    return page(405, shell("Not allowed", `<p class="msg">That request isn't allowed here.</p>`), { Allow: "GET, HEAD" });
  }

  const authed = await hasValidSession(request, env);

  if (path === "/manual") {
    if (!authed) {
      const note = url.searchParams.has("signedout") ? "You've been signed out." : "";
      return page(200, loginPage({ note }));
    }
    const res = await serveObject(env, HTML_KEY, {
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": DOC_CSP,
    });
    return res.status === 200 ? withSiaLink(res) : res;
  }

  if (path === "/manual/sia") {
    if (!authed) return redirect("/manual", 303);
    return serveObject(env, SIA_KEY, {
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": DOC_CSP,
    });
  }

  if (path === "/manual/acronyms") {
    if (!authed) return redirect("/manual", 303);
    return serveObject(env, ACRO_KEY, {
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": DOC_CSP,
    });
  }

  if (path === "/manual/download") {
    if (!authed) return redirect("/manual", 303);
    return serveObject(env, PDF_KEY, {
      "Content-Type": "application/pdf",
      "Content-Disposition": `inline; filename="${PDF_NAME}"`,
    });
  }

  return authed
    ? page(404, shell("Not found", `<p class="msg">There's nothing here. <a href="/manual">Back to the manual</a>.</p>`))
    : redirect("/manual", 303);
}

// ---------------------------------------------------------------- login

async function login(request, env, url) {
  if (isCrossSite(request, url)) {
    return page(403, shell("Not allowed", `<p class="msg err">Sign-in must come from this site.</p>`));
  }

  if (env.LOGIN_LIMITER) {
    const ip = request.headers.get("CF-Connecting-IP") || "unknown";
    const { success } = await env.LOGIN_LIMITER.limit({ key: `login:${ip}` });
    if (!success) {
      return page(429, loginPage({ error: "Too many sign-in attempts. Wait a minute and try again." }), { "Retry-After": "60" });
    }
  }

  const len = Number(request.headers.get("Content-Length") || 0);
  if (len > 4096) return page(413, loginPage({ error: "That request was too large." }));

  let user = "";
  let pass = "";
  try {
    const form = await request.formData();
    user = String(form.get("username") || "").trim();
    pass = String(form.get("password") || "");
  } catch {
    return page(400, loginPage({ error: "Please enter your user ID and password." }));
  }

  // Check every account, even after a match, so timing doesn't reveal which
  // user IDs exist.
  const name = user.toLowerCase();
  let match = null;
  for (const acct of accounts(env)) {
    const [userOk, passOk] = await Promise.all([safeEqual(name, acct.user), safeEqual(pass, acct.pass)]);
    if (userOk & passOk && !match) match = acct;
  }

  if (!match || !user || !pass) {
    await sleep(FAIL_DELAY_MS);
    return page(401, loginPage({ error: "That user ID and password don't match.", user }));
  }

  const token = await makeToken(env, match);
  return redirect("/manual", 303, { "Set-Cookie": sessionCookie(token) });
}

// Browsers send Sec-Fetch-Site on every request; fall back to Origin for old
// ones. Origin can legitimately be "null" (e.g. privacy settings), so only a
// real, different origin counts as cross-site.
function isCrossSite(request, url) {
  const site = request.headers.get("Sec-Fetch-Site");
  if (site) return site !== "same-origin" && site !== "none";
  const origin = request.headers.get("Origin");
  return !!origin && origin !== "null" && origin !== url.origin;
}

// ---------------------------------------------------------------- sessions

// Every complete MANUAL_USER<n> / MANUAL_PASSWORD<n> pair. The slot is the
// number on the end ("" for the unnumbered first pair).
function accounts(env) {
  const list = [];
  for (const key of Object.keys(env)) {
    const m = /^MANUAL_USER(\d{0,3})$/.exec(key);
    if (!m) continue;
    const slot = m[1];
    const user = String(env[key] || "").trim().toLowerCase();
    const pass = env["MANUAL_PASSWORD" + slot];
    if (!user || !pass) continue;
    list.push({ slot, user, pass: String(pass) });
  }
  return list;
}

async function hmacKey(env, acct) {
  const material = [
    "qs-manual-v2",
    env.MANUAL_SESSION_SECRET || "",
    acct.slot,
    acct.user,
    acct.pass,
  ].join("\u0000");
  // Each reader gets their own key, derived from their own credentials, so
  // changing or deleting one pair signs out only that reader.
  const raw = await crypto.subtle.digest("SHA-256", enc.encode(material));
  return crypto.subtle.importKey("raw", raw, { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}

async function makeToken(env, acct) {
  const exp = Math.floor(Date.now() / 1000) + SESSION_TTL;
  const sig = await crypto.subtle.sign("HMAC", await hmacKey(env, acct), enc.encode(`v2|${exp}|${acct.slot}`));
  return `${exp}.${acct.slot}.${b64url(new Uint8Array(sig))}`;
}

async function hasValidSession(request, env) {
  const token = readCookie(request.headers.get("Cookie"), COOKIE);
  if (!token) return false;
  const m = /^(\d{9,12})\.(\d{0,3})\.([A-Za-z0-9_-]{43})$/.exec(token);
  if (!m) return false;
  const exp = Number(m[1]);
  if (exp < Math.floor(Date.now() / 1000)) return false;
  const acct = accounts(env).find((a) => a.slot === m[2]);
  if (!acct) return false;
  const sig = fromB64url(m[3]);
  if (!sig) return false;
  return crypto.subtle.verify("HMAC", await hmacKey(env, acct), sig, enc.encode(`v2|${exp}|${m[2]}`));
}

function sessionCookie(token) {
  return `${COOKIE}=${token}; Path=/manual; Max-Age=${SESSION_TTL}; HttpOnly; Secure; SameSite=Lax`;
}

function clearCookie() {
  return `${COOKIE}=; Path=/manual; Max-Age=0; HttpOnly; Secure; SameSite=Lax`;
}

function readCookie(header, name) {
  if (!header) return null;
  for (const part of header.split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return null;
}

async function safeEqual(a, b) {
  const [da, db] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(da, db) ? 1 : 0;
  }
  const x = new Uint8Array(da);
  const y = new Uint8Array(db);
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0 ? 1 : 0;
}

function b64url(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function fromB64url(s) {
  try {
    const bin = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (s.length % 4)) % 4));
    return Uint8Array.from(bin, (c) => c.charCodeAt(0));
  } catch {
    return null;
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------- responses

const BASE_HEADERS = {
  "Cache-Control": "private, no-store",
  "X-Robots-Tag": "noindex, nofollow",
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
};

const DOC_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self' data:; " +
  "form-action 'self'; frame-ancestors 'none'; base-uri 'none'";

const SHELL_CSP =
  "default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; " +
  "img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'";

// Adds an "SIA" entry to the manual's top bar and contents sidebar, so the SIA
// guide is one click away without rebuilding manual.html from the PDF.
const SIA_SIDE_LINK =
  `<a href="/manual/sia" style="display:block;margin:0 0 14px;padding:10px 12px;border-radius:8px;` +
  `background:#0f2742;color:#fff;text-decoration:none;font-weight:700;font-size:14px;line-height:1.3">` +
  `SIA Field Guide &amp; Training &rarr;<span style="display:block;font-weight:400;font-size:12px;opacity:.8">` +
  `Security impact analysis reviews: checks, shortfalls, walkthrough</span></a>`;
const SIA_BAR_LINK =
  `<a class="btn" href="/manual/sia" title="Security Impact Analysis guide and training">SIA</a>` +
  `<a class="btn" href="/manual/acronyms" title="Acronym dictionary">Acronyms</a>`;
const ACRO_SIDE_LINK =
  `<a href="/manual/acronyms" style="display:block;margin:0 0 14px;padding:8px 12px;border-radius:8px;` +
  `border:1px solid #c9d0d8;color:#123c68;text-decoration:none;font-weight:700;font-size:14px">` +
  `Acronym Dictionary &rarr;</a>`;

function withSiaLink(res) {
  const h = new Headers(res.headers);
  h.delete("Content-Length");
  const out = new Response(res.body, { status: res.status, headers: h });
  return new HTMLRewriter()
    .on("aside#side", { element(el) { el.prepend(SIA_SIDE_LINK + ACRO_SIDE_LINK, { html: true }); } })
    .on("header.bar a.brand", { element(el) { el.after(SIA_BAR_LINK, { html: true }); } })
    .transform(out);
}

async function serveObject(env, key, headers) {
  const obj = env.MANUAL_BUCKET ? await env.MANUAL_BUCKET.get(key) : null;
  if (!obj) {
    const what = key === PDF_KEY ? "The PDF version hasn't been uploaded yet."
      : key === SIA_KEY ? "The SIA guide hasn't been uploaded yet."
      : key === ACRO_KEY ? "The acronym dictionary hasn't been uploaded yet."
      : "The manual hasn't been uploaded yet.";
    return page(404, shell("Not uploaded yet", `<p class="msg">${what}</p><p class="msg"><a href="/manual/logout">Sign out</a></p>`));
  }
  const h = new Headers({ ...BASE_HEADERS, ...headers });
  if (obj.size != null) h.set("Content-Length", String(obj.size));
  return new Response(obj.body, { status: 200, headers: h });
}

function page(status, html, extra = {}) {
  return new Response(html, {
    status,
    headers: {
      ...BASE_HEADERS,
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": SHELL_CSP,
      ...extra,
    },
  });
}

function redirect(location, status, extra = {}) {
  return new Response(null, { status, headers: { ...BASE_HEADERS, Location: location, ...extra } });
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function loginPage({ error = "", note = "", user = "" } = {}) {
  const msg = error
    ? `<p class="msg err" role="alert">${esc(error)}</p>`
    : note
      ? `<p class="msg ok" role="status">${esc(note)}</p>`
      : "";
  return shell(
    "Sign in",
    `<p class="lede">Restricted access. Sign in to read the <strong>RMF, Authorization &amp; Cybersecurity Engineering Field Manual</strong>.</p>
    ${msg}
    <form method="post" action="/manual/login" autocomplete="on">
      <label for="u">User ID</label>
      <input id="u" name="username" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" required value="${esc(user)}"${user ? "" : " autofocus"}>
      <label for="p">Password</label>
      <input id="p" name="password" type="password" autocomplete="current-password" required${user ? " autofocus" : ""}>
      <button type="submit">Sign in</button>
    </form>`,
  );
}

function shell(title, body) {
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>${esc(title)} · Quantum Shield</title>
<link rel="icon" type="image/png" href="/assets/logo.png">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@600;700&family=Rajdhani:wght@500;600;700&display=swap" rel="stylesheet">
<style>
:root{--bg-0:#04070d;--bg-2:#0c1424;--accent:#5ee3ff;--accent-deep:#1e6fa8;--text:#e8f3fb;--muted:#9ab0c2;--line:rgba(94,227,255,.22);--err:#ff8a8a;--ok:#7ee0a8}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%}
body{background:var(--bg-0);color:var(--text);font:500 17px/1.5 Rajdhani,system-ui,-apple-system,"Segoe UI",sans-serif;
  display:flex;align-items:center;justify-content:center;min-height:100vh;padding:24px 16px;
  background-image:linear-gradient(rgba(94,227,255,.05) 1px,transparent 1px),linear-gradient(90deg,rgba(94,227,255,.05) 1px,transparent 1px),
  radial-gradient(ellipse at 50% 0%,rgba(30,111,168,.35),transparent 60%);background-size:44px 44px,44px 44px,100% 100%}
.card{width:100%;max-width:400px;background:linear-gradient(180deg,rgba(12,20,36,.96),rgba(7,12,22,.96));border:1px solid var(--line);
  border-radius:14px;padding:32px 28px 26px;box-shadow:0 0 0 1px rgba(94,227,255,.04),0 24px 60px rgba(0,0,0,.55),0 0 40px rgba(94,227,255,.06)}
.brand{display:flex;justify-content:center;margin:-6px 0 22px}
.brand img{height:96px;width:auto;max-width:100%;border-radius:8px;border:1px solid rgba(94,227,255,.12)}
h1{font:700 21px/1.25 Orbitron,system-ui,sans-serif;letter-spacing:.04em;margin:0 0 10px;color:var(--text)}
.lede{color:var(--muted);margin:0 0 20px}
.lede strong{color:var(--text);font-weight:600}
label{display:block;font-weight:600;font-size:14px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin:14px 0 6px}
input{width:100%;font:500 18px/1.2 Rajdhani,system-ui,sans-serif;color:var(--text);background:var(--bg-0);border:1px solid rgba(154,176,194,.35);
  border-radius:8px;padding:11px 12px;outline:none}
input:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(94,227,255,.18)}
button{margin-top:22px;width:100%;font:700 14px/1 Orbitron,system-ui,sans-serif;letter-spacing:.12em;text-transform:uppercase;color:#031018;
  background:linear-gradient(180deg,#7debff,var(--accent));border:0;border-radius:8px;padding:15px 16px;cursor:pointer}
button:hover{filter:brightness(1.06)}
button:focus-visible{outline:2px solid var(--text);outline-offset:3px}
.msg{margin:0 0 14px;color:var(--muted)}
.msg.err{color:var(--err)}
.msg.ok{color:var(--ok)}
a{color:var(--accent)}
.foot{margin:22px 0 0;font-size:15px;text-align:center}
.foot a{color:var(--muted);text-decoration:none}
.foot a:hover{color:var(--accent)}
</style>
</head>
<body>
<main class="card">
  <a class="brand" href="/"><img src="/assets/logo.png" alt="Quantum Shield Consulting" width="176" height="96"></a>
  <h1>${esc(title)}</h1>
  ${body}
  <p class="foot"><a href="/">&larr; Back to quantum-shield-consulting.com</a></p>
</main>
</body>
</html>`;
}
