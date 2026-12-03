const express = require("express");
const { rejectMailPlans } = require("./services/email/mailPlanGuard");
const session = require("express-session");
const bcrypt = require("bcrypt");
const axios = require("axios");
const bodyParser = require("body-parser");
const path = require("path");
require("dotenv").config();
const FormData = require("form-data");
const multer = require("multer");
const cors = require("cors");
const helmet = require("helmet");
const rateLimit = require("express-rate-limit");
const crypto = require("crypto");
const {
  sendPasswordResetEmail,
  sendVerificationEmail,
} = require("./utils/mailer");
const { createLoginThrottle } = require("./utils/loginThrottle");
const firebaseAdmin = require("./services/firebaseAdmin");
const hostingActivityLogService = require("./services/hostingActivityLog");

// ---- Short-lived token store for password reset & email verification ----
// In-memory (matches the current single-instance session store). Tokens are the
// secret carried in the emailed link; we store only their SHA-256 hash.
const passwordResetTokens = new Map(); // tokenHash -> { docName, email, expires }
const emailVerifyTokens = new Map();   // tokenHash -> { docName, email, expires }

function hashToken(token) {
  return crypto.createHash("sha256").update(token).digest("hex");
}

function pruneTokenStore(store) {
  const now = Date.now();
  for (const [k, v] of store) {
    if (!v || v.expires < now) store.delete(k);
  }
}

function appBaseUrl(req) {
  if (process.env.APP_BASE_URL) return process.env.APP_BASE_URL.replace(/\/$/, "");
  // SECURITY: the Host header is attacker-controlled. Trusting it to build
  // password-reset / verification links enables host-header poisoning (an
  // attacker receives a working reset link pointing at their own domain).
  // In production we refuse to fall back to it — APP_BASE_URL must be set.
  if (process.env.NODE_ENV === "production") {
    console.error("APP_BASE_URL is not set in production — refusing to build links from the Host header.");
    throw new Error("APP_BASE_URL must be set in production.");
  }
  return `${req.protocol}://${req.get("host")}`;
}

// Reject obviously dangerous uploads at the multer layer (10 MB cap).
const ALLOWED_UPLOAD_EXT = new Set([
  ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".txt",
  ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
  ".zip", ".json", ".html", ".css", ".js", ".woff", ".woff2", ".ttf",
]);
const upload = multer({
  storage: multer.memoryStorage(),
  limits: { fileSize: 10 * 1024 * 1024, files: 20 },
  fileFilter: (req, file, cb) => {
    const ext = path.extname(file.originalname || "").toLowerCase();
    if (ALLOWED_UPLOAD_EXT.has(ext)) return cb(null, true);
    cb(new Error(`File type not allowed: ${ext || "unknown"}`));
  },
});

// ---- Fail fast on missing critical secrets in production ----
if (process.env.NODE_ENV === "production") {
  const required = ["SESSION_SECRET", "FRAPPE_BASE_URL", "FRAPPE_API_KEY", "FRAPPE_API_SECRET"];
  const missing = required.filter((k) => !process.env[k]);
  if (missing.length) {
    console.error(`FATAL: missing required env vars in production: ${missing.join(", ")}`);
    process.exit(1);
  }

  // These dev-only escape hatches bypass real auth / real Frappe data. A stray
  // `true` copied from a dev .env must never boot in production.
  const devFlags = ["DEV_AUTO_LOGIN", "MOCK_FRAPPE"].filter((k) => process.env[k] === "true");
  if (devFlags.length) {
    console.error(`FATAL: dev-only flag(s) set to true in production: ${devFlags.join(", ")}`);
    process.exit(1);
  }
}


const createPaypalRouter = require("./routes/paypalRoutes");
const createAiRouter = require("./routes/aiRoutes");
const { activateServicesForInvoice } = require("./services/billingActivationService");
const { effectiveChargeKes, isVerificationOnly } = require("./utils/billingAmount");
const { assertOrderWithinCapacity, assertFleetHasHeadroom } = require("./services/orderCapacity");
const { capturedAmountMatches, recordPaymentException } = require("./services/paypalService");
const { DARAJA_TIMEOUT_MS } = require("./services/mpesaService");
const {
  getServiceMeta,
  sumSelectedServicesMonthlyKes,
  sumSelectedServicesSetupKes,
} = require("./services/provisioning/catalog");
const { createAddonInvoice, createAddonPurchaseInvoice } = require("./services/addonInvoiceService");
const { remainingCheckoutSavingKes } = require("./services/checkout/bundles");
const { assertNotAnnualBeforePlanChange, getCurrentBillingTerm } = require("./services/checkoutBillingTerm");
const { PAID_SERVICE_STATUSES } = require("./services/addonEligibility");

// Which demo service seeds a trial sandbox (override per env). Used by the
// KES-1 trial-verification flow.
const TRIAL_SANDBOX_SERVICE_ID = process.env.TRIAL_SANDBOX_SERVICE_ID || "test-erpnext-demo";
const provisioningRunner = require("./services/provisioning/runner");
const provisioningQueue = require("./services/provisioning/queue");
const { JOB_DOCTYPE: PROVISIONING_JOB_DOCTYPE, getReservedRamMb } = require("./services/provisioning/provisioningService");
const { CAPACITY_REQUEST_DOCTYPE } = require("./services/provisioning/scaling");
const { createOrder, getOrder, cancelOrder, linkInvoice } = require("./services/checkout/orderStore");
const provisioningTargets = require("./services/provisioning/targets");
const { paypalConfig } = require("./config/paypal");
const fs = require("fs");
const fsp = fs.promises;

const clientIp = require("./utils/clientIp").clientIp;

const app = express();
app.set("trust proxy", 1);
// START
const PORT = process.env.PORT || 3001;

// ---- Paths ----
// Serve the *built* React app (Vite output) from /frontend/dist
const frontendDistPath = path.join(__dirname, "..", "frontend", "dist");

// ---- Middleware ----
// Security headers (HSTS, X-Frame-Options, nosniff, referrer-policy, etc.) plus a
// tailored CSP. Origins pinned: self for the bundled SPA, PayPal for checkout,
// esm.sh for the importmap, unsplash for a few marketing images, data/blob for
// inline assets. style-src keeps 'unsafe-inline' for Tailwind's injected styles.
// script-src uses a SHA-256 hash instead of 'unsafe-inline' — scoped to the one
// static inline script in index.html (theme-flash prevention). If that script's
// content ever changes, recompute the hash (see Task 2 of the security-seo plan)
// or the page will silently lose dark-mode-flash prevention with no error.
// NOTE: verify PayPal checkout + image loading after deploy; tweak origins here.
app.use(
  helmet({
    crossOriginEmbedderPolicy: false,
    contentSecurityPolicy: {
      useDefaults: true,
      directives: {
        "default-src": ["'self'"],
        "script-src": ["'self'", "'sha256-dpTy0EKZWTHrwaIaZzDQ44We5+7zjDc93mf2g9HGb1E='", "https://esm.sh", "https://*.paypal.com", "https://*.paypalobjects.com", "https://www.googletagmanager.com", "https://apis.google.com"],
        "style-src": ["'self'", "'unsafe-inline'", "https://esm.sh"],
        "img-src": ["'self'", "data:", "blob:", "https://images.unsplash.com", "https://*.paypal.com", "https://*.paypalobjects.com", "https://www.google-analytics.com", "https://*.google-analytics.com"],
        "font-src": ["'self'", "data:", "https://esm.sh"],
        "connect-src": ["'self'", "https://esm.sh", "https://*.paypal.com", "https://identitytoolkit.googleapis.com", "https://securetoken.googleapis.com", "https://www.googleapis.com", "https://firebaseinstallations.googleapis.com", "https://*.google-analytics.com", "https://*.googletagmanager.com", "https://*.firebaseio.com"],
        "frame-src": ["'self'", "https://*.paypal.com", "https://*.firebaseapp.com", "https://accounts.google.com"],
        "object-src": ["'none'"],
        "base-uri": ["'self'"],
        "form-action": ["'self'"],
        "frame-ancestors": ["'none'"],
        "upgrade-insecure-requests": [],
      },
    },
  })
);

// CORS: same-origin in production (frontend is served from this app), but allow
// an explicit allow-list for split deployments / local dev.
const allowedOrigins = (process.env.ALLOWED_ORIGINS || "")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);
app.use(
  cors(function corsOptionsDelegate(req, cb) {
    const origin = req.headers.origin;
    // No Origin header: server-to-server, curl, some same-origin GETs.
    if (!origin) return cb(null, { origin: true, credentials: true });

    // Browsers send Origin on ALL POSTs — including same-origin ones — so a
    // request from the very site this app serves must always pass, or an empty
    // allow-list would 403 every login/payment POST in production. Compare the
    // Origin against this request's own scheme+host (trust proxy is set, so
    // req.protocol honors X-Forwarded-Proto).
    const sameOrigin = origin === `${req.protocol}://${req.headers.host}`;
    // Dev convenience: Vite auto-increments its port (5173, 5174, ...) when one
    // is already taken by another running instance, so a hardcoded allow-list
    // entry goes stale the moment two dev servers are up. Accept any localhost
    // port outside production instead of chasing the port number.
    const isDevLocalhost =
      process.env.NODE_ENV !== "production" &&
      /^https?:\/\/(localhost|127\.0\.0\.1):\d+$/.test(origin);
    if (sameOrigin || isDevLocalhost || allowedOrigins.includes(origin)) {
      return cb(null, { origin: true, credentials: true });
    }

    // FAIL CLOSED for everything else. 403, not a generic 500 — a CORS denial
    // must be identifiable from the client (it once masqueraded as "Something
    // went wrong" and cost a debug).
    const err = new Error("Not allowed by CORS");
    err.statusCode = 403;
    return cb(err);
  })
);

// Bound request bodies to prevent memory-exhaustion payloads.
app.use(bodyParser.json({ limit: "1mb" }));
app.use(express.json({ limit: "1mb" }));
app.use(express.urlencoded({ extended: true, limit: "1mb" }));

const SESSION_SECRET = process.env.SESSION_SECRET;
if (!SESSION_SECRET && process.env.NODE_ENV === "production") {
  throw new Error("SESSION_SECRET must be set in production");
}

// ---- Session store ----
// Use Redis when REDIS_URL is configured (persistent + multi-instance safe);
// otherwise fall back to the in-memory store. A shared redisClient is exported
// for other state too (e.g. per-account login throttling). Init is guarded so a
// missing/misbehaving Redis never crashes boot.
let sessionStore; // undefined => express-session default MemoryStore
let redisClient = null;
if (process.env.REDIS_URL) {
  try {
    const { createClient } = require("redis");
    const { RedisStore } = require("connect-redis");
    redisClient = createClient({ url: process.env.REDIS_URL });
    redisClient.on("error", (e) => console.error("REDIS ERROR:", e.message));
    redisClient.connect()
      .then(() => console.log("Redis connected — session store active."))
      .catch((e) => console.error("REDIS CONNECT FAILED (using MemoryStore):", e.message));
    sessionStore = new RedisStore({ client: redisClient, prefix: "murzak:sess:" });
  } catch (e) {
    console.error("Redis session store init failed (using MemoryStore):", e.message);
    sessionStore = undefined;
    redisClient = null;
  }
}
if (!sessionStore && process.env.NODE_ENV === "production") {
  console.warn("WARNING: in-memory session store in production — set REDIS_URL for persistence/scale.");
}

// Per-account brute-force lockout (account-keyed, complements the IP limiter).
// Shares the session Redis client when present; otherwise in-memory.
const loginThrottle = createLoginThrottle(redisClient);

app.use(
  session({
    store: sessionStore,
    secret: SESSION_SECRET || "dev_only_insecure_secret",
    resave: false,
    saveUninitialized: false,
    cookie: {
      secure: process.env.NODE_ENV === "production",
      sameSite: "lax",
      httpOnly: true,
      maxAge: 1000 * 60 * 60 * 24 * 7,
    },
  })
);

// ---- Rate limiters ----
// The E2E suite runs ~115 tests against one long-lived backend process from a
// single CI-runner IP, and most specs register/log in a fresh account — that
// alone blows through these per-IP budgets (e.g. authLimiter's 20/15min) well
// before the suite finishes, causing unrelated tests to fail on 429s instead
// of the responses they're actually asserting on. Skip the broad IP limiters
// in that mode; the per-account loginThrottle below (which AUTH-02 exercises
// directly) is unaffected since it isn't one of these.
// NEVER honored in production -- E2E_TEST is a CI-only escape hatch with no
// production guard before this, and if it were ever set (or leaked into) a
// live environment it would silently disable brute-force protection on every
// auth endpoint.
const skipInE2E = () => process.env.E2E_TEST === "true" && process.env.NODE_ENV !== "production";

// Tight limiter for auth/credential endpoints to blunt brute force.
const authLimiter = rateLimit({
  windowMs: 15 * 60 * 1000,
  max: 20,
  standardHeaders: true,
  legacyHeaders: false,
  message: { error: "Too many attempts. Please try again later." },
  skip: skipInE2E,
});
// Broad limiter for the rest of the API surface.
const apiLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 120,
  standardHeaders: true,
  legacyHeaders: false,
  skip: skipInE2E,
});
app.use("/api/", apiLimiter);

// AI Limiter: 50 requests per hour per IP to protect OpenRouter tokens
const aiLimiter = rateLimit({
  windowMs: 60 * 60 * 1000, // 1 hour
  max: 50,
  standardHeaders: true,
  legacyHeaders: false,
  message: { error: "Murzaker is resting. Please try again later (Rate limit exceeded)." },
  skip: skipInE2E,
});
app.use("/api/ai", aiLimiter);

// Tight per-IP limiter for UNAUTHENTICATED endpoints that write to / query Frappe
// (contact requests, trial signups, domain lookups). Blunts spam/abuse that the
// broad apiLimiter is too loose to stop. Generous enough for real humans.
const publicFormLimiter = rateLimit({
  windowMs: 60 * 60 * 1000, // 1 hour
  max: 15,
  standardHeaders: true,
  legacyHeaders: false,
  message: { error: "Too many submissions from this device. Please try again later." },
  skip: skipInE2E,
});

// Domain availability is a lookup users hit repeatedly while searching, so it
// gets a looser limit than the write/signup forms — still tight enough to stop
// scripted enumeration of the registrar proxy.
const domainCheckLimiter = rateLimit({
  windowMs: 15 * 60 * 1000, // 15 minutes
  max: 40,
  standardHeaders: true,
  legacyHeaders: false,
  message: { error: "Too many domain lookups. Please slow down and try again shortly." },
  skip: skipInE2E,
});

// Public "is this shop address free?" lookup behind the /get/:app setup page —
// fired as the buyer types, so it is looser than the form limiters but still
// capped per IP to stop scripted enumeration of taken addresses.
const appAddressLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 60,
  standardHeaders: true,
  legacyHeaders: false,
  message: { error: "Too many address checks. Please slow down and try again shortly." },
  skip: skipInE2E,
});

// Front-end error reporting — no auth (must work for logged-out visitors and
// during the boot sequence itself), tight per-IP cap since it's an unauthenticated
// write endpoint, and a small manual body cap on top of the global 1mb bodyParser
// limit since a single client-error report should never need to be large.
const clientLogLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 20,
  standardHeaders: true,
  legacyHeaders: false,
  message: { error: "Too many reports." },
  skip: skipInE2E,
});
app.post("/api/client-log", clientLogLimiter, (req, res) => {
  const body = req.body || {};
  const message = String(body.message || "").slice(0, 2000);
  if (!message) return res.status(204).end();
  const payload = {
    message,
    stack: typeof body.stack === "string" ? body.stack.slice(0, 4000) : undefined,
    componentStack: typeof body.componentStack === "string" ? body.componentStack.slice(0, 2000) : undefined,
    source: String(body.source || "unknown").slice(0, 100),
    url: String(body.url || "").slice(0, 500),
    ua: String(body.ua || "").slice(0, 300),
    ts: String(body.ts || new Date().toISOString()).slice(0, 40),
  };
  console.error("[client]", JSON.stringify(payload));
  res.status(204).end();
});

app.use(
  "/api/paypal",
  createPaypalRouter({
    requireAuth,
    frappeClient,
    activateServicesForInvoice: async ({ req, invoiceDocName, paymentVerified }) => {
      return activateServicesForInvoice({
        req,
        invoiceDocName,
        paymentVerified,
        frappeClient,
        PORTAL_INVOICE_SERVICES_FIELD,
        CHILD_SERVICE_ID_FIELD,
        WEB_ACCOUNT_SERVICES_FIELD,
        CHILD_STATUS_FIELD,
        fetchInvoicesForUser,
        fetchSelectedServicesForUser,
        buildUserPayload,
      });
    },
  })
);

app.use("/api/ai", createAiRouter({ requireAuth, frappeClient }));

function requireAuth(req, res, next) {
  if (!req.session?.user) {
    // Log the path only — never the cookie header (session tokens in logs).
    console.log("requireAuth: no session user for", req.path);
  }

  if (process.env.DEV_AUTO_LOGIN === "true") {
    if (!req.session.user) {
      req.session.user = {
        id: "dev-user@example.com",
        name: "Dev User",
        email: "dev-user@example.com",
        plan: "Business",
        accountStatus: "Active",
        hasActiveTrial: false,
        services: [],
        invoices: []
      };
    }
    req.session.webAccount = req.session.user.id;
    return next();
  }

  if (!req.session?.user) {
    return res.status(401).json({ error: "Not authenticated." });
  }
  next();
}

// Admin access requires BOTH a matching email in ADMIN_EMAILS AND a verified
// inbox. Registration sends a verification link but never blocks login on it
// (see routes/authRoutes.js's verify-email handler), so an ADMIN_EMAILS entry
// nobody had registered yet -- a role address like admin@ or support@ -- could
// be self-registered by a stranger and used to pass this check immediately,
// with no proof they control that inbox. The verification state is re-read
// from Frappe on every check (not cached on the session) so a session created
// before verification can never carry a stale pass, and any Frappe failure
// fails CLOSED -- an outage must never silently grant admin.
async function requireAdmin(req, res, next) {
  const allow = (process.env.ADMIN_EMAILS || "")
    .split(",")
    .map(s => s.trim().toLowerCase())
    .filter(Boolean);

  const email = (req.session?.user?.email || "").toLowerCase();

  if (!email || !allow.includes(email)) {
    return res.status(403).json({ error: "Admin access only." });
  }

  const webAccountName = req.session?.webAccount || email;
  try {
    const client = frappeClient();
    const acctRes = await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`);
    const verified = !!acctRes?.data?.data?.email_verified;
    if (!verified) {
      return res.status(403).json({ error: "Admin access only." });
    }
  } catch (e) {
    console.error("REQUIRE ADMIN: could not confirm email_verified -- failing closed:", e.response?.data || e.message);
    return res.status(403).json({ error: "Admin access only." });
  }
  next();
}

// helper: basic but effective email shape validation
function isValidEmail(email) {
  return typeof email === "string" && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim());
}

// helper: a Frappe docname is a plain resource identifier, never a path.
// Rejects anything that could be interpreted as a path segment (slash, dot-dot,
// percent, query/fragment delimiters, control characters) BEFORE it is ever
// concatenated into a Frappe REST URL. Deliberately permissive on the charset
// actually used by real docnames (letters, digits, space, hyphen, underscore,
// @, ., :) rather than trying to match one exact naming series.
function isSafeFrappeDocname(id) {
  if (typeof id !== "string") return false;
  const trimmed = id.trim();
  if (!trimmed || trimmed.length > 140) return false;
  if (trimmed.includes("..")) return false;
  return /^[A-Za-z0-9 @._:-]+$/.test(trimmed);
}

// helper: MySQL DATETIME format (UTC+3)
function mysqlDatetimeUTC(d = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  const t = new Date(d.getTime() + 3 * 60 * 60 * 1000);
  return (
    t.getUTCFullYear() +
    "-" + pad(t.getUTCMonth() + 1) +
    "-" + pad(t.getUTCDate()) +
    " " + pad(t.getUTCHours()) +
    ":" + pad(t.getUTCMinutes()) +
    ":" + pad(t.getUTCSeconds())
  );
}

// 1) Serve static files (Vite build assets)
// This serves: /assets/*, favicon, etc.
app.use(express.static(frontendDistPath));

// Frappe config
const FRAPPE_BASE_URL = process.env.FRAPPE_BASE_URL;
const FRAPPE_AUTH = `token ${process.env.FRAPPE_API_KEY}:${process.env.FRAPPE_API_SECRET}`;

function frappeClient() {
  if (process.env.MOCK_FRAPPE === 'true') {
    // In-memory document store — shared across all mock client instances so the
    // provisioning runner (which gets a fresh client per tick) sees the same data.
    if (!global.__mockFrappeStore) {
      global.__mockFrappeStore = {};
      // Seed a Web Account so provisioning / billing flows have something to read.
      global.__mockFrappeStore['Web Account'] = [
        {
          name: 'dev-user@example.com', account_holder_name: 'Admin User',
          work_email: 'dev-user@example.com', plan: 'Business',
          password_hash: '$2b$10$WAAa5npnUZwiw80dUUzgduKy8hm.eUuygS4W8Hv6MsfsHbuH4xJ4O',
          account_status: 'Active',
          // Child-table rows, matching what fetchSelectedServicesForUser reads
          // (service_id/service_name/tier/status). This was previously a
          // JSON.stringify'd array of {serviceId}, which Array.isArray rejects
          // — so every mock account read as owning NO services and the whole
          // hosting lane 404'd locally. biz-web-hosting is seeded so the
          // domain/subdomain flows are exercisable at all; no domain_choice,
          // since Customer Domain replaced that purchase-time gate.
          selected_services: [
            { service_id: "test-erpnext-demo", service_name: "Premium ERP", tier: "Medium", status: "Active" },
            { service_id: "biz-web-hosting", service_name: "Website Hosting (Business)", tier: "Medium", status: "Active" }
          ]
        },
        {
          name: 'CLIENT_ACCOUNT', account_holder_name: 'Normal Client',
          work_email: 'client@example.com', plan: 'Business',
          password_hash: '$2b$10$WAAa5npnUZwiw80dUUzgduKy8hm.eUuygS4W8Hv6MsfsHbuH4xJ4O',
          account_status: 'Active',
          selected_services: [
            { service_id: "volume-web", service_name: "Client Site", tier: "Light", status: "Active" }
          ]
        }
      ];
      console.log('[mock-frappe] in-memory store initialised');
    }
    const store = global.__mockFrappeStore;
    const ensure = (dt) => { if (!store[dt]) store[dt] = []; };

    /** Simple filter matcher: supports [field, "=", val] and [field, "in", [...]] */
    const matchFilters = (doc, filters) => {
      if (!filters || !filters.length) return true;
      return filters.every(([field, op, val]) => {
        const v = doc[field];
        if (op === '=') return v === val;
        if (op === '!=' ) return v !== val;
        if (op === 'in') return Array.isArray(val) && val.includes(v);
        if (op === 'like') return String(v || '').includes(String(val).replace(/%/g, ''));
        return true;
      });
    };

    return {
      get: async (url, config) => {
        // Invoice PDF rendering — callers pass responseType: "arraybuffer" and
        // wrap the response in Buffer.from(), so the mock must return actual
        // bytes rather than falling through to the { data: [] } default below
        // (which Buffer.from() rejects with a cryptic type error).
        if (url.includes('/api/method/frappe.utils.print_format.download_pdf')) {
          const fakePdf = Buffer.from(`%PDF-1.4\n% mock invoice PDF for ${config?.params?.name || 'unknown'}\n`);
          return { data: fakePdf.buffer.slice(fakePdf.byteOffset, fakePdf.byteOffset + fakePdf.byteLength) };
        }
        // Detect doctype from URL: /api/resource/Provisioning%20Job/PRV-00001 or /api/resource/Provisioning%20Job
        const resourceMatch = url.match(/\/api\/resource\/([^/?]+)(?:\/([^/?]+))?/);
        if (resourceMatch) {
          const doctype = decodeURIComponent(resourceMatch[1]);
          const docName = resourceMatch[2] ? decodeURIComponent(resourceMatch[2]) : null;
          ensure(doctype);

          if (docName) {
            // Single document GET
            const doc = store[doctype].find(d => d.name === docName);
            if (!doc) {
              const err = new Error(`${doctype} ${docName} not found`);
              err.response = { status: 404 }; throw err;
            }
            return { data: { data: { ...doc } } };
          }

          // List GET with optional filters
          let rows = store[doctype];
          const params = config?.params || {};
          if (params.filters) {
            const f = typeof params.filters === 'string' ? JSON.parse(params.filters) : params.filters;
            rows = rows.filter(d => matchFilters(d, f));
          }
          const limit = params.limit_page_length != null ? Number(params.limit_page_length) : 20;
          if (limit > 0) rows = rows.slice(0, limit);
          // Field projection
          if (params.fields) {
            const fields = typeof params.fields === 'string' ? JSON.parse(params.fields) : params.fields;
            rows = rows.map(d => {
              const out = {};
              fields.forEach(f => { out[f] = d[f]; });
              return out;
            });
          }
          return { data: { data: rows } };
        }
        return { data: { data: [] } };
      },

      post: async (url, data) => {
        const resourceMatch = url.match(/\/api\/resource\/([^/?]+)/);
        if (resourceMatch) {
          const doctype = decodeURIComponent(resourceMatch[1]);
          ensure(doctype);
          // Auto-generate a name
          const seq = String(store[doctype].length + 1).padStart(5, '0');
          const prefix = doctype === 'Provisioning Job' ? 'PRV' :
                         doctype === 'Capacity Request' ? 'CAP' :
                         doctype === 'Portal Invoice'   ? 'INV' :
                         doctype === 'Web Account'      ? 'WA'  :
                         doctype === 'Checkout Order'   ? 'CHK' : 'DOC';
          // Tenant Slug is autonamed by its slug in real Frappe (field:slug), so the
          // name IS the uniqueness guarantee: mirror that, including the 409 on a
          // duplicate insert, or reservation lookups-by-name never find anything.
          if (doctype === 'Tenant Slug' && data?.slug) {
            if (store[doctype].some(d => d.name === data.slug)) {
              const err = new Error('DuplicateEntryError: Tenant Slug');
              err.response = { status: 409, data: { _error_message: 'duplicate' } }; throw err;
            }
          }
          const name = data?.name || (doctype === 'Tenant Slug' && data?.slug) || `${prefix}-MOCK-${seq}`;
          // Check unique job_key
          if (data?.job_key && store[doctype].some(d => d.job_key === data.job_key)) {
            const err = new Error('DuplicateEntryError: duplicate job_key');
            err.response = { status: 409, data: { _error_message: 'duplicate' } }; throw err;
          }
          const doc = { ...data, name, doctype, creation: new Date().toISOString(), modified: new Date().toISOString() };
          store[doctype].push(doc);
          console.log(`[mock-frappe] created ${doctype}/${name}`);
          return { data: { data: doc } };
        }
        return { data: { data: { name: 'doc-' + Date.now() } } };
      },

      put: async (url, data) => {
        const resourceMatch = url.match(/\/api\/resource\/([^/?]+)\/([^/?]+)/);
        if (resourceMatch) {
          const doctype = decodeURIComponent(resourceMatch[1]);
          const docName = decodeURIComponent(resourceMatch[2]);
          ensure(doctype);
          const idx = store[doctype].findIndex(d => d.name === docName);
          if (idx >= 0) {
            store[doctype][idx] = { ...store[doctype][idx], ...data, modified: new Date().toISOString() };
            return { data: { data: store[doctype][idx] } };
          }
          // Upsert if not found (e.g. Web Account rows written by runner)
          const doc = { name: docName, doctype, ...data, modified: new Date().toISOString() };
          store[doctype].push(doc);
          return { data: { data: doc } };
        }
        return { data: { data: { name: url } } };
      },
    };
  }
  return axios.create({
    baseURL: FRAPPE_BASE_URL,
    headers: {
      Authorization: FRAPPE_AUTH,
      "Content-Type": "application/json",
      Accept: "application/json",
    },
    timeout: 15000,
  });
}

const buildUserPayload = ({ record, planOverride, invoices = [], selectedServices = [], updates = [] }) => {
  const adminList = (process.env.ADMIN_EMAILS || "")
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  const email = record.work_email || "";
  return {
    id: record.name,
    name: record.account_holder_name,
    email,
    // Lets the portal show admin-only UI for whoever is in ADMIN_EMAILS (the same
    // list the backend enforces with requireAdmin) — not a hard-coded address.
    is_admin: !!email && adminList.includes(email.toLowerCase()),
    company: record.entity_name,
    plan: planOverride || record.plan || "None",
    accountStatus: record.account_status || "Active",
    sourceCode: record.source_code || "",
    evaluationGoal: record.purpose || "",

    // Portal shows immediately
    selectedServices: Array.isArray(selectedServices) ? selectedServices : [],

    addonServiceIds: (() => {
      try { return JSON.parse(record.addon_service_ids || "[]"); } catch { return []; }
    })(),    

    // REQUIRED ARRAYS
    projects: [],
    servers: [],
    invoices: Array.isArray(invoices) ? invoices : [],
    updates: Array.isArray(updates) ? updates : [],

  };
};

const SERVICE_ID_TO_PLAN = {
  // Test
  "test-web-hosting-demo": "Test",
  "test-erpnext-demo": "Test",
  "test-crm-demo": "Test",
  "test-staging-demo": "Test",

  // Starter
  "starter-web-hosting": "Starter",
  "starter-email": "Starter",
  "starter-storage": "Starter",
  "starter-hrpay": "Starter",
  "starter-erp-light": "Starter",
  "starter-db-light": "Starter",

  // Business
  "biz-erp-configured": "Business",
  "biz-erp-bring-your-own": "Business",
  "biz-web-hosting": "Business",
  "biz-crm-helpdesk": "Business",
  "biz-accounting": "Business",
  "biz-db-medium": "Business",
  "biz-email-large": "Business",
  "biz-pos-inventory": "Business",
  "biz-pos-duka": "Business",
  "biz-pos-chain": "Business",
  "biz-webapps": "Business",
  "biz-docs": "Business",

  // Enterprise
  "ent-erp-large": "Enterprise",
  "ent-db-large": "Enterprise",
  "ent-ecom-large": "Enterprise",
  "ent-bi": "Enterprise",
  "ent-pos-multibranch": "Enterprise",
  "ent-mail": "Enterprise",
  "ent-cctv": "Enterprise",
  "ent-backup-server": "Enterprise",
};

function normalizeChildRow(r) {
  return {
    doctype: WEB_ACCOUNT_SERVICE_CHILD_DOCTYPE,
    // Keep `name` if it exists (important for existing rows)
    ...(r?.name ? { name: r.name } : {}),
    [CHILD_SERVICE_ID_FIELD]: r?.[CHILD_SERVICE_ID_FIELD] || r?.serviceId || r?.service_id,
    [CHILD_SERVICE_NAME_FIELD]: r?.[CHILD_SERVICE_NAME_FIELD] || r?.serviceName || r?.service_name,
    [CHILD_TIER_FIELD]: r?.[CHILD_TIER_FIELD] || r?.tier,
    ...(r?.[CHILD_DOMAIN_CHOICE_FIELD] || r?.domainChoice
      ? { [CHILD_DOMAIN_CHOICE_FIELD]: r?.[CHILD_DOMAIN_CHOICE_FIELD] || r?.domainChoice }
      : {}),
    [CHILD_STATUS_FIELD]: r?.[CHILD_STATUS_FIELD] || r?.status || SERVICE_STATUS_AWAITING,
  };
}

function computeProratedCreditKes(latestPaidInv) {
  // Simple: 30-day cycle based on invoice_date
  // If invoice is older than 30 days → no credit
  try {
    const amount = Number(latestPaidInv?.amount || 0);
    const d0 = latestPaidInv?.invoice_date;
    if (!amount || !d0) return 0;

    const start = new Date(d0 + "T00:00:00Z").getTime();
    const now = Date.now();
    const days = Math.floor((now - start) / (1000 * 60 * 60 * 24));
    if (days < 0 || days >= 30) return 0;

    const remaining = 30 - days;
    const credit = Math.round((amount * remaining) / 30);
    return Math.max(0, credit);
  } catch {
    return 0;
  }
}

// INTENTIONALLY LOSSY — sanitizes CLIENT-SUPPLIED selections down to only
// "Active" | "Awaiting Payment". Do NOT use this to round-trip rows read
// back OUT of the Web Account (fetch -> normalize -> PUT the whole array):
// it silently demotes "Setting up"/"Suspended" to "Awaiting Payment",
// destroying both provisioning state (runner.js's markAccountServiceActive
// only flips rows that are exactly "Setting up") and add-on eligibility
// (addonEligibility.js's PAID_SERVICE_STATUSES). For that, use
// ordersRoutes.js's status-preserving normalizeExistingAccountServiceRows.
function normalizeSelectedServices(input) {
  const arr = Array.isArray(input) ? input : [];
  return arr
    .map((s) => ({
      serviceId: String(s?.serviceId || s?.service_id || "").trim(),
      serviceName: String(s?.serviceName || s?.service_name || "").trim(),
      tier: String(s?.tier || "").trim(),
      domainChoice: String(s?.domainChoice || s?.domain_choice || "").trim(),
      status: (String(s?.status || "").trim() === "Active") ? "Active" : "Awaiting Payment",
    }))
    .filter((s) => !!s.serviceId);
}

function buildWebAccountServiceRows(selectedServices) {
  return selectedServices.map((s) => ({
    doctype: WEB_ACCOUNT_SERVICE_CHILD_DOCTYPE,
    [CHILD_SERVICE_ID_FIELD]: s.serviceId,
    [CHILD_SERVICE_NAME_FIELD]: s.serviceName || "",
    [CHILD_TIER_FIELD]: s.tier || "",
    [CHILD_DOMAIN_CHOICE_FIELD]: s.domainChoice || "",
    [CHILD_STATUS_FIELD]: s.status || "Awaiting Payment",
  }));
}

function buildInvoiceServiceRows(selectedServices) {
  return selectedServices.map((s) => ({
    doctype: PORTAL_INVOICE_SERVICE_CHILD_DOCTYPE,
    [CHILD_SERVICE_ID_FIELD]: s.serviceId,
    [CHILD_SERVICE_NAME_FIELD]: s.serviceName || "",
    [CHILD_TIER_FIELD]: s.tier || "",
    [CHILD_DOMAIN_CHOICE_FIELD]: s.domainChoice || "",
    [CHILD_STATUS_FIELD]: s.status || "Awaiting Payment",
  }));
}


async function fetchWebAccount(client, webAccountName) {
  const res = await client.get(`/api/resource/${WEB_ACCOUNT_DOCTYPE}/${encodeURIComponent(webAccountName)}`);
  return res.data?.data;
}

async function updateWebAccountServices(client, webAccountName, newRows) {
  // newRows must be fully normalized rows with doctype + (name if existing)
  return client.put(`/api/resource/${WEB_ACCOUNT_DOCTYPE}/${encodeURIComponent(webAccountName)}`, {
    [WEB_ACCOUNT_SERVICES_FIELD]: newRows,
  });
}

async function hasPaidSubscriptionForPlan(client, webAccountName, planKey) {
  const res = await client.get("/api/resource/Portal Invoice", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["status", "=", "Paid"],
        ["type", "=", "Subscription"],
        ["plan", "=", planKey],
      ]),
      fields: JSON.stringify(["name"]),
      limit_page_length: 1,
    },
  });
  return !!res.data?.data?.[0];
}

async function findOpenInvoice(client, webAccountName, type = "Subscription") {
  const resp = await client.get("/api/resource/Portal Invoice", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["type", "=", type],
        ["status", "in", ["Unpaid", "Pending", "Draft"]], // adjust to statuses
        ["status", "!=", "Deleted"],
      ]),
      fields: JSON.stringify(["name", "invoice_no", "status", "plan", "amount"]),
      limit_page_length: 1,
      order_by: "modified desc",
    },
  });

  return resp.data?.data?.[0] || null;
}

function computeInvoiceAmount(planKey, selectedServices = []) {
  const base = PLAN_PRICING[planKey] ?? 0;

  // OPTIONAL: add-on pricing
  // for now base only (so billing doesn't break)
  return base;

  // later: sum addons by service pricing model
}

async function upsertPortalInvoice({ client, webAccountName, type, planKey, amount, servicesJson, invoiceDate }) {
  const open = await findOpenInvoice(client, webAccountName, type);

  if (open?.name) {
    await client.put(`/api/resource/Portal Invoice/${encodeURIComponent(open.name)}`, {
      plan: planKey,
      amount,
      status: open.status || "Unpaid",
      invoice_date: invoiceDate,
      [INVOICE_SERVICES_JSON_FIELD]: servicesJson,
      [INVOICE_SERVICES_COUNT_FIELD]: JSON.parse(servicesJson || "{}")?.selectedServices?.length || 0,
    });
    return open.name;
  }

  const accRes = await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`);
  const clientName = accRes.data?.data?.account_holder_name || "";

  const create = await client.post("/api/resource/Portal Invoice", {
    web_account: webAccountName,
    client_name: clientName,
    invoice_no: `INV-${Date.now()}`,
    type,
    plan: planKey,
    amount,
    status: "Unpaid",
    invoice_date: invoiceDate,
    [INVOICE_SERVICES_JSON_FIELD]: servicesJson,
    [INVOICE_SERVICES_COUNT_FIELD]: JSON.parse(servicesJson || "{}")?.selectedServices?.length || 0,
  });

  return create.data?.data?.name || null;
}

// Plan tiers no longer cap how many services an account may hold — a plan is a
// support/SLA tier, not a licence to buy. The real cap is physical and is
// enforced by assertOrderWithinCapacity / orderCapacity.js against the box's
// RAM and disk, which is the only limit that was ever true.
//
// (assertWithinPlanLimit and allowedAddonTiersForPlan lived here. The tier
// helper was already dead — defined and exported, never called.)

function formatSelectedServices(services = []) {
  const names = (services || [])
    .map((s) => String(s?.serviceName || s?.serviceId || "").trim())
    .filter(Boolean);

  if (names.length === 0) return "No services selected.";
  if (names.length <= 3) return `Services: ${names.join(", ")}.`;
  return `Services: ${names.slice(0, 3).join(", ")} +${names.length - 3} more.`;
}

// -----------------------------
// PLAN SELECTION + BILLING MAPS
// -----------------------------
const PLAN_PRICING = {
  None: 0,
  Starter: 5000,
  Business: 25000,
  Enterprise: 0, // custom handled elsewhere
  Test: 0,
};


const PLAN_NAME_TO_KEY = {
  "Test Setup": "Test",
  "Starter Plan": "Starter",
  "Business Plan": "Business",
  "Enterprise Plan": "Enterprise",
};

// -----------------------------
// SERVICES / PLAN CONFIG
// -----------------------------
const WEB_ACCOUNT_DOCTYPE = "Web Account";

// Child table doctype name in Frappe:
const WEB_ACCOUNT_SERVICE_CHILD_DOCTYPE = "Web Account Selected Service"; 

// Fieldname on Web Account that holds the child table rows:
const WEB_ACCOUNT_SERVICES_FIELD = "selected_services"; 

// Child row fieldnames:
const CHILD_SERVICE_ID_FIELD = "service_id";
const CHILD_SERVICE_NAME_FIELD = "service_name";
const CHILD_TIER_FIELD = "tier";
const CHILD_DOMAIN_CHOICE_FIELD = "domain_choice"; 
const CHILD_STATUS_FIELD = "status";               // "Active" | "Awaiting Payment"

// Allowed statuses for UI normalization:
const SERVICE_STATUS_ACTIVE = "Active";
const SERVICE_STATUS_AWAITING = "Awaiting Payment";

// Portal Invoice child table
const PORTAL_INVOICE_SERVICE_CHILD_DOCTYPE = "Portal Invoice Selected Service";
const PORTAL_INVOICE_SERVICES_FIELD = "selected_services";

// Portal Invoice JSON snapshot fields (used by upsertPortalInvoice helper)
const INVOICE_SERVICES_JSON_FIELD = "services_json";
const INVOICE_SERVICES_COUNT_FIELD = "services_count";

// plan limits (mirror frontend)

// Helper: normalize/guard arrays
const asArray = (v) => (Array.isArray(v) ? v : []);

// Store plan choice in session before login/register
app.post("/api/plan/select", (req, res) => {
  try {
    const { planName } = req.body;
    const planKey = PLAN_NAME_TO_KEY[planName];
    if (!planKey) return res.status(400).json({ error: "Invalid planName" });

    req.session.pendingPlan = planKey;
    return res.json({ ok: true, pendingPlan: planKey });
  } catch (err) {
    console.error("PLAN SELECT ERROR:", err.message);
    return res.status(500).json({ error: "Failed to store plan selection." });
  }
});

// --- DOMAIN AVAILABILITY + PRICING ---
// Public (used by the plan configurator before login).
// NOTE: availability is currently a deterministic stub. Wire this to the
// Hostinger domain API (or a WHOIS/RDAP lookup) for real availability — the
// frontend already consumes { results: [{ domain, tld, available, priceKes }] }.
//
// .com/.org/.net/.io corrected 2026-08-17 against Hostinger's LIVE wholesale
// cost (GET /api/billing/v1/catalog, category DOMAIN), converted at the
// day's ~129.3 KES/USD rate: the previous prices were all below wholesale —
// .com sold at 58% of cost, .io at 46% — meaning automating registration
// against them would have automated a loss on every sale. New prices carry
// roughly a 60% margin over cost with headroom for KES/USD moving to ~140
// before dipping under cost again. Re-check whenever Hostinger's catalog
// prices move or the shilling moves meaningfully.
//
// .co.ke/.ke/.africa are UNCHANGED: Hostinger's catalog does not sell these
// TLDs at all (confirmed by full-catalog search, not just an itemId miss),
// so there is no wholesale reference to price against here — they stay on
// whatever manual-fulfilment sourcing already prices them.
const DOMAIN_TLD_PRICES = {
  ".co.ke": 1200,
  ".com": 4200,
  ".ke": 1800,
  ".org": 3800,
  ".net": 3800,
  ".africa": 2500,
  ".io": 15500,
};

function normalizeDomainLabel(raw) {
  return String(raw || "")
    .trim()
    .toLowerCase()
    .replace(/^https?:\/\//, "")
    .replace(/\/.*$/, "")
    .replace(/\.[a-z.]+$/, "")
    .replace(/[^a-z0-9-]/g, "")
    .replace(/^-+|-+$/g, "");
}

function stableHash(s) {
  let h = 0;
  for (let i = 0; i < s.length; i++) {
    h = (h << 5) - h + s.charCodeAt(i);
    h |= 0;
  }
  return Math.abs(h);
}

// Availability lives in services/hostingerApi so it shares one host resolver
// with the other Hostinger callers (and can be unit-tested without booting
// Express). Pricing is always OUR KES retail — we resell, so we don't pass
// through Hostinger's wholesale price.
const hostingerAvailability = require("./services/hostingerApi").checkDomainAvailability;

app.post("/api/domains/check", domainCheckLimiter, async (req, res) => {
  try {
    const label = normalizeDomainLabel(req.body?.label);
    if (!label) return res.status(400).json({ error: "Invalid domain label." });

    const requested = Array.isArray(req.body?.tlds) && req.body.tlds.length
      ? req.body.tlds.filter((t) => DOMAIN_TLD_PRICES[t] != null)
      : Object.keys(DOMAIN_TLD_PRICES);

    // Real availability via Hostinger when configured; deterministic stub otherwise.
    const live = await hostingerAvailability(label, requested);

    const results = requested.map((tld) => {
      const domain = `${label}${tld}`;
      const available = live ? !!live.get(domain) : stableHash(domain) % 10 >= 3;
      return { domain, tld, available, priceKes: DOMAIN_TLD_PRICES[tld] };
    });

    return res.json({ results, source: live ? "hostinger" : "estimate" });
  } catch (err) {
    console.error("DOMAIN CHECK ERROR:", err.message);
    return res.status(500).json({ error: "Failed to check domain availability." });
  }
});

// --- TEST PLAN (TRIAL) INVOICE ---
app.post("/api/test-plan", publicFormLimiter, async (req, res) => {
  try {
    const {
      fullName,
      workEmail,
      companyName,
      testingGoal,
      usageLevel,
      pageUrl,
    } = req.body;

    if (!fullName || !workEmail || !companyName || !testingGoal) {
      return res.status(400).json({ error: "Missing required fields." });
    }

    const name = fullName.trim().replace(/\s+/g, " ");
    const client = frappeClient();

    const payload = {
      web_account_email: workEmail.toLowerCase().trim(),
      client_name: companyName.trim(),
      contact_name: name,
      plan: "Test",
      invoice_no: `TEST-${Date.now()}`,
      trial_hours: 36,
      testing_goal: testingGoal,
      usage_level: usageLevel || "Moderate",
      message: `36h trial request. Goal: ${testingGoal}. Usage: ${usageLevel || "Moderate"}.`,
      status: "Trial Pending",
      source: "Website",
      page_url: pageUrl || "",
      ip_address: clientIp(req),
      user_agent: req.headers["user-agent"] || "",
    };
    
    // 1) Find existing trial by email
    const findResp = await client.get("/api/resource/Test Plan Invoice", {
      params: {
        filters: JSON.stringify([["web_account_email", "=", workEmail.trim()]]),
        fields: JSON.stringify(["name", "status"]),
        limit_page_length: 1,
        order_by: "modified desc",
      },
    });

    const existing = findResp.data?.data?.[0];

    // 2) If exists, UPDATE (upsert)
    if (existing?.name) {
      const updateResp = await client.put(
        `/api/resource/Test Plan Invoice/${existing.name}`,
        {
          ...payload,
          // Optional: if they re-submit, reset status back to Trial Pending
          status: "Trial Pending",
        }
      );

      return res.json({ ok: true, id: updateResp.data?.data?.name, updated: true });
    }

    // 3) Else CREATE. The find-then-create above is racy; rely on a unique index
    //    on Test Plan Invoice.web_account_email and, if a concurrent submit won
    //    the race, re-fetch and return the existing trial (idempotent upsert).
    try {
      const createResp = await client.post("/api/resource/Test Plan Invoice", payload);
      return res.json({ ok: true, id: createResp.data?.data?.name, created: true });
    } catch (e) {
      const dup =
        e?.response?.status === 409 ||
        /duplicate|already exists|unique/i.test(`${e?.response?.data?.exception || e?.response?.data?._error_message || e?.message || ""}`);
      if (dup) {
        const again = await client.get("/api/resource/Test Plan Invoice", {
          params: {
            filters: JSON.stringify([["web_account_email", "=", workEmail.trim()]]),
            fields: JSON.stringify(["name"]),
            limit_page_length: 1,
            order_by: "modified desc",
          },
        });
        const found = again.data?.data?.[0]?.name;
        if (found) return res.json({ ok: true, id: found, deduped: true });
      }
      throw e;
    }

  } catch (err) {
    console.error("TEST PLAN CREATE ERROR:", err.response?.data || err.message);
    return res.status(500).json({ error: "Failed to submit test plan." });
  }
});

// Fetch a Test Plan Invoice by id (docname). Unauthenticated by necessity -- this prefills the signup form from a trial request submitted moments earlier by the SAME anonymous visitor, before any session exists. The docname is validated and encoded before ever reaching the privileged admin-token Frappe client, and the route is rate-limited like its sibling POST /api/test-plan.
app.get("/api/test-plan/:id", publicFormLimiter, async (req, res) => {
  try {
    const client = frappeClient();
    const id = req.params.id;
    if (!isSafeFrappeDocname(id)) {
      return res.status(400).json({ error: "Invalid id." });
    }

    const resp = await client.get(`/api/resource/Test Plan Invoice/${encodeURIComponent(id)}`);
    const doc = resp.data?.data;

    if (!doc) return res.status(404).json({ error: "Trial not found" });

    return res.json({
      ok: true,
      trial: {
        id: doc.name,
        contactName: doc.contact_name,
        email: doc.web_account_email,
        company: doc.client_name,
        testingGoal: doc.testing_goal,
        usageLevel: doc.usage_level,
      },
    });
  } catch (err) {
    console.error("GET TEST PLAN ERROR:", err.response?.data || err.message);
    return res.status(500).json({ error: "Failed to fetch trial" });
  }
});

function mergeServicesById(existing = [], incoming = []) {
  const merged = new Map();

  existing.forEach((s) => {
    if (!s?.serviceId) return;
    merged.set(String(s.serviceId).trim(), {
      serviceId: String(s.serviceId).trim(),
      serviceName: s.serviceName || "",
      tier: s.tier || "",
      domainChoice: s.domainChoice || "",
      status: s.status || "Awaiting Payment",
    });
  });

  incoming.forEach((s) => {
    if (!s?.serviceId) return;
    const key = String(s.serviceId).trim();

    if (!merged.has(key)) {
      merged.set(key, {
        serviceId: key,
        serviceName: s.serviceName || "",
        tier: s.tier || "",
        domainChoice: s.domainChoice || "",
        status: "Awaiting Payment",
      });
    }
  });

  return Array.from(merged.values());
}

app.post("/api/addons/invoice/create", requireAuth, rejectMailPlans("services"), async (req, res) => {
  try {
    const webAccountName = req.session?.webAccount || req.session?.user?.id;
    if (!webAccountName) return res.status(401).json({ error: "Not authenticated." });

    const { services } = req.body || {};
    const client = frappeClient();

    // Pricing/eligibility/capacity gates + invoice create-or-merge live in
    // addonInvoiceService so prepare-payment (ordersRoutes) can reuse the
    // exact same logic. See services/addonInvoiceService.js.
    // Also applies the post-purchase bundle saving (14-day window) and never
    // merges into a bundle order's checkout invoice; both are no-ops, with no
    // I/O, when BUNDLES_ENABLED is off.
    const result = await createAddonPurchaseInvoice({
      client,
      webAccountName,
      services,
      deps: {
        fetchWebAccount, hasPaidSubscriptionForPlan, normalizeSelectedServices,
        findOpenInvoice, normalizeInvoiceServiceRow, buildInvoiceServiceRows,
        PORTAL_INVOICE_SERVICES_FIELD,
      },
      nowMs: Date.now(),
    });
    const createdInvoiceId = result.invoiceDocName;

    // Attach the newly purchased add-on service(s) to the Web Account
    // (status "Selected", pending until payment) — same as before extraction.
    try {
      const norm = normalizeSelectedServices(services);
      const accRes2 = await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`);
      const account2 = accRes2.data?.data || {};
      const existingRows2 = asArray(account2?.[WEB_ACCOUNT_SERVICES_FIELD]).map(normalizeChildRow);

      const existingIds2 = new Set(
        existingRows2
          .map((r) => String(r?.[CHILD_SERVICE_ID_FIELD] || "").trim())
          .filter(Boolean)
      );

      const addonRows = norm
        .filter((s) => !!s.serviceId)
        .filter((s) => !existingIds2.has(String(s.serviceId).trim()))
        .map((s) =>
          normalizeChildRow({
            service_id: s.serviceId,
            service_name: s.serviceName || "",
            tier: s.tier || "",
            domain_choice: s.domainChoice || "",
            status: "Selected", // pending in Web Account doctype
          })
        );

      if (addonRows.length > 0) {
        const merged2 = [...existingRows2, ...addonRows];
        await updateWebAccountServices(client, webAccountName, merged2);
      }
    } catch (e) {
      console.warn("ADDON SERVICES ATTACH WARN:", e?.response?.data || e?.message || e);
    }

    // Refresh session payload
    const invoices = await fetchInvoicesForUser(client, webAccountName);
    const selectedServices = await fetchSelectedServicesForUser(client, webAccountName);
    const fresh = await fetchWebAccount(client, webAccountName);

    const userPayload = buildUserPayload({ record: fresh, invoices, selectedServices });
    req.session.user = userPayload;

    return res.json({ ok: true, user: userPayload, invoiceId: createdInvoiceId });
  } catch (err) {
    const status = err.statusCode || 500;
    const body = {
      error: status >= 500 ? "Failed to create add-on invoice." : (err.message || "Failed to create add-on invoice."),
    };
    if (err.code) body.code = err.code;
    if (status >= 500) console.error("ADDON INVOICE ERROR:", err.response?.data || err.message);
    return res.status(status).json(body);
  }
});

app.post("/api/services/addons/add", requireAuth, rejectMailPlans("services"), async (req, res) => {
  try {
    const webAccountName = req.session?.webAccount || req.session?.user?.id || req.session?.user?.name;
    if (!webAccountName) return res.status(401).json({ error: "Not authenticated." });

    const { services } = req.body || {};
    if (!Array.isArray(services) || services.length === 0) {
      return res.status(400).json({ error: "No services provided." });
    }

    const client = frappeClient();

    // Load account
    const accRes = await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`);
    const account = accRes.data?.data || {};
    const existingRows = asArray(account?.[WEB_ACCOUNT_SERVICES_FIELD]).map(normalizeChildRow);

    const existingIds = new Set(
      existingRows.map((r) => String(r?.[CHILD_SERVICE_ID_FIELD] || "").trim()).filter(Boolean)
    );

    // De-dupe incoming (addons are allowed even if plan slots full)
    const incoming = services
      .map((s) => ({
        serviceId: String(s.serviceId || s.service_id || "").trim(),
        serviceName: String(s.serviceName || s.service_name || "").trim(),
        tier: String(s.tier || "").trim(),
        domainChoice: String(s.domainChoice || s.domain_choice || "").trim(),
      }))
      .filter((s) => !!s.serviceId)
      .filter((s) => !existingIds.has(s.serviceId));

    if (incoming.length === 0) {
      // Return fresh payload anyway
      const invoices = await fetchInvoicesForUser(client, webAccountName);
      const selectedServices = await fetchSelectedServicesForUser(client, webAccountName);
      const rec = (await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`)).data?.data;
      const user = buildUserPayload({ record: rec, invoices, selectedServices });
      req.session.user = user;
      req.session.webAccount = webAccountName;
      return res.json({ ok: true, user, message: "No new add-on services to add." });
    }

const addonIds = incoming.map((s) => s.serviceId).filter(Boolean);

// Read existing addon ids from the SAME account record we already fetched
const currentAddonJson = String(account?.addon_service_ids || "[]");
let currentAddonIds = [];
try {
  currentAddonIds = JSON.parse(currentAddonJson);
} catch {
  currentAddonIds = [];
}

const mergedAddonIds = Array.from(
  new Set([...(Array.isArray(currentAddonIds) ? currentAddonIds : []), ...addonIds])
);

// ✅ persist on Web Account parent (requires a custom field addon_service_ids)
await client.put(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`, {
  addon_service_ids: JSON.stringify(mergedAddonIds),
});

    // Add with pending status for Web Account doctype
    const newRows = incoming.map((s) =>
      normalizeChildRow({
        service_id: s.serviceId,
        service_name: s.serviceName,
        tier: s.tier,
        domain_choice: s.domainChoice || undefined,
        status: "Selected", // ✅ pending for Web Account
      })
    );

    const merged = [...existingRows, ...newRows];

    await updateWebAccountServices(client, webAccountName, merged);

    // Refresh payload
    const invoices = await fetchInvoicesForUser(client, webAccountName);
    const selectedServices = await fetchSelectedServicesForUser(client, webAccountName);
    const rec = (await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`)).data?.data;

    const user = buildUserPayload({ record: rec, invoices, selectedServices });
    req.session.user = user;
    req.session.webAccount = webAccountName;

    return res.json({ ok: true, user });
  } catch (err) {
    console.error("ADD ADDON SERVICES ERROR:", err.response?.data || err.message);
    return res.status(500).json({ error: "Failed to add add-on services." });
  }
});

app.post("/api/services/add", requireAuth, rejectMailPlans("services"), async (req, res) => {
  try {
    const { services } = req.body || {};
    if (!Array.isArray(services) || services.length === 0) {
      return res.status(400).json({ error: "No services provided." });
    }

    const client = frappeClient();

  const webAccountName = req.session?.webAccount || req.session?.user?.id || req.session?.user?.name;
  if (!webAccountName) return res.status(401).json({ error: "Missing web account in session." });    

    const record = await fetchWebAccount(client, webAccountName);
    const planKey = record?.plan || "None";
    if (!planKey || planKey === "None") {
      return res.status(400).json({ error: "No plan selected. Please choose a plan first." });
    }

    const existingRows = asArray(record?.[WEB_ACCOUNT_SERVICES_FIELD]).map(normalizeChildRow);
    const existingIds = new Set(existingRows.map((r) => r?.[CHILD_SERVICE_ID_FIELD]).filter(Boolean));

    // De-dupe incoming
    const incoming = services
      .map((s) => ({
        serviceId: s.serviceId || s.service_id,
        serviceName: s.serviceName || s.service_name || "",
        tier: s.tier || "",
        domainChoice: s.domainChoice || s.domain_choice || "",
      }))
      .filter((s) => !!s.serviceId)
      .filter((s) => !existingIds.has(s.serviceId));

    if (incoming.length === 0) {
      return res.json({ ok: true, message: "No new services to add." });
    }

    const planPaid = await hasPaidSubscriptionForPlan(client, webAccountName, planKey);

    const newRows = incoming.map((s) =>
      normalizeChildRow({
        service_id: s.serviceId,
        service_name: s.serviceName,
        tier: s.tier,
        domain_choice: s.domainChoice || undefined,
        status: planPaid ? "Active" : "Selected",
      })
    );

    const merged = [...existingRows, ...newRows];

    await updateWebAccountServices(client, webAccountName, merged);

    // Return fresh payload
    const invoices = await fetchInvoicesForUser(client, webAccountName);
    const fresh = await fetchWebAccount(client, webAccountName);
    const selectedServices = await fetchSelectedServicesForUser(client, webAccountName);

    const user = buildUserPayload({ record: fresh, invoices, selectedServices });
    req.session.user = user;

    return res.json({ ok: true, user });
  } catch (err) {
    console.error("ADD SERVICES ERROR:", err.response?.data || err.message);
    return res.status(500).json({ error: "Failed to add services." });
  }
});

// ------------------------------------
// HELPERS: APPLY PLAN + BUILD USER DATA
// ------------------------------------

async function findExistingUnpaidSubscriptionInvoice(client, webAccountName, planKey) {
  const res = await client.get("/api/resource/Portal Invoice", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["type", "=", "Subscription"],
        ["plan", "=", planKey],
        ["status", "in", ["Unpaid", "Pending", "Draft"]], // ✅ broaden
        ["status", "!=", "Deleted"],
      ]),
      fields: JSON.stringify(["name", "invoice_no", "amount", "status", "invoice_date", "type", "plan"]),
      limit_page_length: 1,
      order_by: "modified desc",
    },
  });

  return res.data?.data?.[0] || null;
}

async function findLatestPaidSubscriptionInvoice(client, webAccountName, planKey) {
  const res = await client.get("/api/resource/Portal Invoice", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["type", "=", "Subscription"],
        ["plan", "=", planKey],
        ["status", "!=", "Deleted"],
      ]),
      fields: JSON.stringify(["name", "invoice_no", "status", "invoice_date", "amount", "type", "plan"]),
      limit_page_length: 1,
      order_by: "modified desc",
    },
  });

  return res.data?.data?.[0] || null;
}

async function applyPlanAndCreateInvoice(client, webAccountName, planKey, selectedServicesOrOpts = [], maybeOpts = {}) {
  // Support both call styles:
  // 1) applyPlanAndCreateInvoice(client, name, plan, selectedServicesArray)
  // 2) applyPlanAndCreateInvoice(client, name, plan, optsObject)
  // 3) applyPlanAndCreateInvoice(client, name, plan, selectedServicesArray, optsObject)
  const selectedServices = Array.isArray(selectedServicesOrOpts) ? selectedServicesOrOpts : [];
  const opts = Array.isArray(selectedServicesOrOpts) ? (maybeOpts || {}) : (selectedServicesOrOpts || {});
  const { force = false, creditKes = 0 } = opts;

  // Fetch current record to avoid blind overwrite
  const accRes = await client.get(`/api/resource/${WEB_ACCOUNT_DOCTYPE}/${encodeURIComponent(webAccountName)}`);
  const current = accRes.data?.data || {};
  const currentPlan = current.plan || "None";

  // If same plan and not forced → do nothing (still may want invoice sync, so don't early return if services exist)
  const samePlan = currentPlan === planKey;

  // Persist plan on Web Account (only if needed)
  if (!samePlan || force) {
    await client.put(`/api/resource/${WEB_ACCOUNT_DOCTYPE}/${encodeURIComponent(webAccountName)}`, {
      plan: planKey,
      account_status: "Active",
    });
  }

  // Create invoice only if amount > 0. Bill the sum of what was actually
  // selected (the catalog snapshot — same source the configurator totals
  // from), not a flat per-plan-tier price: a Starter customer with one
  // KES 1,200/mo service must be charged KES 1,200, not a flat plan rate.
  // One-time setup fees. The checkout page quotes the customer
  // monthlyKes + setupKes (services/checkout/orderStore.js's totalDueKes);
  // before this, only the monthly half was ever invoiced, so every setup fee
  // in the catalog — KES 5,000 on biz-erp-light, 12,000 on
  // biz-erp-configured — was displayed and silently never charged.
  //
  // Only rows that are NOT already Active are charged: /api/subscription/upgrade
  // calls this with the FULL post-upgrade row set (services the customer
  // already owns are stamped "Active"), and setup must not be re-billed on
  // those. Rows with no status are new purchases and do pay setup.
  //
  // Kept out of sumSelectedServicesMonthlyKes deliberately — renewalService.js
  // bills that sum every RENEWAL_CYCLE_DAYS and would re-charge setup monthly.
  const setupBearingRows = normalizeSelectedServices(selectedServices).filter(
    (s) => String(s?.status || "").toLowerCase() !== "active"
  );
  const setupKes = sumSelectedServicesSetupKes(setupBearingRows);

  let amount = sumSelectedServicesMonthlyKes(selectedServices) + setupKes;
  if (amount <= 0) return { ok: true, skipped: true, reason: "zero_amount" };

  // Apply credit if any (upgrade flow)
  if (creditKes > 0) amount = Math.max(0, amount - creditKes);

  const clientName = current.account_holder_name || "";
  const today = new Date().toISOString().slice(0, 10);

  // Build invoice child rows from selected services
  const invoiceRows = buildInvoiceServiceRows(
    normalizeSelectedServices(selectedServices).map((s) => ({ ...s, status: s.status || "Awaiting Payment" }))
  );

  // ✅ Update any OPEN (unpaid-like) subscription invoice
  const open = await findExistingUnpaidSubscriptionInvoice(client, webAccountName, planKey);
  if (open?.name) {
    await client.put(`/api/resource/Portal Invoice/${encodeURIComponent(open.name)}`, {
      plan: planKey,
      amount,
      status: open.status || "Unpaid",
      invoice_date: today,
      [PORTAL_INVOICE_SERVICES_FIELD]: invoiceRows,
    });
    return { ok: true, updated: true, invoice: { ...open, amount, plan: planKey } };
  }

  // A PAID Subscription invoice is a historical billing record — it must
  // NEVER be rewritten to reflect a later, un-paid-for selection. This used
  // to refresh a Paid invoice's own service rows here "to keep the snapshot
  // in sync"; nothing else in the codebase reads those rows for display
  // (checked: findLatestPaidSubscriptionInvoice's only other caller,
  // billingRoutes.js, only checks invoice existence/status, never its
  // rows), but the add-on eligibility gate's paid-invoice-line scan
  // (addonInvoiceService.js's accountHasPaidNonDomainInvoiceLine) DOES read
  // them — so silently swapping a paid domain invoice's lines for whatever
  // the customer most recently selected let a domain-only account
  // self-attest real paid infrastructure with nothing actually billed for
  // it (same class of bug as the attach-selection status fix above). If the
  // customer needs billing for a genuinely new selection under an
  // already-paid plan, fall through to create a fresh invoice for it —
  // never mutate the old one.

  // Otherwise create a new one
  const created = await client.post("/api/resource/Portal Invoice", {
    web_account: webAccountName,
    client_name: clientName,
    invoice_no: `INV-${Date.now()}`,
    type: "Subscription",
    plan: planKey,
    amount,
    status: "Unpaid",
    invoice_date: today,
    [PORTAL_INVOICE_SERVICES_FIELD]: invoiceRows,
  });

  return { ok: true, invoice: created.data?.data || null };
}

// Idempotently set up the KES-1 trial verification: seed a sandbox service
// (Awaiting Payment) and create a zero-amount "Trial Verification" Portal
// Invoice the user pays (card / M-Pesa) to START their 36h trial. effectiveChargeKes
// turns the 0 amount into the small verification charge at the payment rail.
// Returns the verification invoice docName (existing or new). Best-effort; never throws.
async function setupTrialVerification(client, webAccountName) {
  try {
    // Idempotent: reuse an existing unpaid Trial Verification invoice.
    const existing = await client.get("/api/resource/Portal Invoice", {
      params: {
        filters: JSON.stringify([
          ["web_account", "=", webAccountName],
          ["type", "=", "Trial Verification"],
          ["status", "in", ["Unpaid", "Awaiting Payment", "Pending", "Draft"]],
        ]),
        fields: JSON.stringify(["name"]),
        limit_page_length: 1,
        order_by: "creation desc",
      },
    });
    const already = existing.data?.data?.[0]?.name;
    if (already) return already;

    const meta = getServiceMeta(TRIAL_SANDBOX_SERVICE_ID);
    const sandboxName = meta?.name || "Trial Sandbox";

    // Seed the sandbox service row on the Web Account (Awaiting Payment) if absent.
    const accRes = await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`);
    const account = accRes.data?.data || {};
    const rows = asArray(account[WEB_ACCOUNT_SERVICES_FIELD]).map(normalizeChildRow);
    if (!rows.some((r) => String(r[CHILD_SERVICE_ID_FIELD] || "") === TRIAL_SANDBOX_SERVICE_ID)) {
      rows.push(normalizeChildRow({
        service_id: TRIAL_SANDBOX_SERVICE_ID,
        service_name: sandboxName,
        tier: meta?.tier || "Demo",
        status: "Awaiting Payment",
      }));
      await updateWebAccountServices(client, webAccountName, rows);
    }

    // Create the verification invoice (amount 0 -> KES 1 at the rail).
    const today = new Date().toISOString().slice(0, 10);
    const created = await client.post("/api/resource/Portal Invoice", {
      web_account: webAccountName,
      client_name: account.account_holder_name || "",
      invoice_no: `TRIAL-${Date.now()}`,
      type: "Trial Verification",
      plan: "Test",
      amount: 0,
      status: "Unpaid",
      invoice_date: today,
      [PORTAL_INVOICE_SERVICES_FIELD]: buildInvoiceServiceRows([
        { serviceId: TRIAL_SANDBOX_SERVICE_ID, serviceName: sandboxName, status: "Awaiting Payment" },
      ]),
    });
    return created.data?.data?.name || null;
  } catch (e) {
    console.warn("TRIAL VERIFICATION SETUP WARN:", e.response?.data || e.message);
    return null;
  }
}

// Expire active trials past their trial_end: mark the Test Plan Invoice "Expired"
// and suspend the trial sandbox service. Also nudges trials ENDING SOON (12h
// window, once per process — an occasional duplicate after a restart is fine).
// Best-effort; silent if Frappe is down.
const { sendTrialEndingSoonEmail, sendTrialExpiredEmail } = require("./utils/mailer");
const trialReminderSent = new Set();
async function expireStaleTrials() {
  try {
    const client = frappeClient();
    const nowSql = new Date().toISOString().slice(0, 19).replace("T", " ");

    // Ending-soon nudge: active trials whose end falls inside the next 12h.
    try {
      const soonSql = new Date(Date.now() + 12 * 3600 * 1000).toISOString().slice(0, 19).replace("T", " ");
      const soonRes = await client.get("/api/resource/Test Plan Invoice", {
        params: {
          filters: JSON.stringify([
            ["status", "=", "Active"],
            ["trial_end", ">", nowSql],
            ["trial_end", "<", soonSql],
          ]),
          fields: JSON.stringify(["name", "web_account_email", "contact_name", "trial_end"]),
          limit_page_length: 50,
        },
      });
      for (const t of soonRes.data?.data || []) {
        if (!t.web_account_email || trialReminderSent.has(t.name)) continue;
        trialReminderSent.add(t.name);
        sendTrialEndingSoonEmail({
          to: t.web_account_email,
          clientName: t.contact_name,
          endsAt: String(t.trial_end),
        }).catch((e) => console.warn("TRIAL REMINDER EMAIL WARN:", t.name, e.message));
      }
    } catch {
      /* reminder pass is best-effort */
    }

    const res = await client.get("/api/resource/Test Plan Invoice", {
      params: {
        filters: JSON.stringify([["status", "=", "Active"], ["trial_end", "<", nowSql]]),
        fields: JSON.stringify(["name", "web_account", "web_account_email", "contact_name"]),
        limit_page_length: 50,
      },
    });
    const expired = res.data?.data || [];
    for (const t of expired) {
      try {
        await client.put(`/api/resource/Test Plan Invoice/${encodeURIComponent(t.name)}`, { status: "Expired" });
        if (t.web_account_email) {
          sendTrialExpiredEmail({
            to: t.web_account_email,
            clientName: t.contact_name,
          }).catch((e) => console.warn("TRIAL EXPIRED EMAIL WARN:", t.name, e.message));
        }
        if (t.web_account) {
          const accRes = await client.get(`/api/resource/Web Account/${encodeURIComponent(t.web_account)}`);
          const rows = asArray(accRes.data?.data?.[WEB_ACCOUNT_SERVICES_FIELD]).map(normalizeChildRow);
          let changed = false;
          const updated = rows.map((r) => {
            if (String(r[CHILD_SERVICE_ID_FIELD] || "") === TRIAL_SANDBOX_SERVICE_ID && String(r[CHILD_STATUS_FIELD] || "") !== "Suspended") {
              changed = true;
              return { ...r, [CHILD_STATUS_FIELD]: "Suspended" };
            }
            return r;
          });
          if (changed) await updateWebAccountServices(client, t.web_account, updated);
        }
      } catch (e) {
        console.warn("TRIAL EXPIRE WARN:", t.name, e.message);
      }
    }
    if (expired.length) console.log(`[trial] expired ${expired.length} trial(s)`);
  } catch {
    /* Frappe down / not configured — stay quiet. */
  }
}

async function fetchInvoicesForUser(client, webAccountName) {
  try {
    // 1) Paid invoices
    const invoicesRes = await client.get("/api/resource/Portal Invoice", {
      params: {
        filters: JSON.stringify([
          ["web_account", "=", webAccountName],
          ["status", "!=", "Deleted"],
        ]),
        fields: JSON.stringify([
          "name",
          "invoice_no",
          "amount",
          "status",
          "invoice_date",
          "type",
          "plan",
          PORTAL_INVOICE_SERVICES_FIELD,
        ]),
        limit_page_length: 50,
        order_by: "creation desc",
      },
    });

    const rows = invoicesRes.data?.data || [];
    const mapped = rows.map((inv) => ({
      id: inv.invoice_no || inv.name,
      docName: inv.name,
      invoiceNo: inv.invoice_no || inv.name,
      date: inv.invoice_date,
      amount: Number(inv.amount || 0),
      status: inv.status,
      type: inv.type,
      plan: inv.plan,
      services: Array.isArray(inv?.[PORTAL_INVOICE_SERVICES_FIELD])
        ? inv[PORTAL_INVOICE_SERVICES_FIELD].map((s) => ({
            serviceId: s?.[CHILD_SERVICE_ID_FIELD],
            serviceName: s?.[CHILD_SERVICE_NAME_FIELD],
            tier: s?.[CHILD_TIER_FIELD],
            domainChoice: s?.[CHILD_DOMAIN_CHOICE_FIELD] || null,
            status: s?.[CHILD_STATUS_FIELD] || "Awaiting Payment",
          }))
        : [],      
    }));

    // 2) Trial "invoice" (Test Plan Invoice)
    const trialRes = await client.get("/api/resource/Test Plan Invoice", {
      params: {
        filters: JSON.stringify([
          ["web_account", "=", webAccountName],
          ["status", "in", ["New", "Trial Pending", "Active"]],
        ]),
        fields: JSON.stringify([
          "name",
          "status",
          "testing_goal",
          "trial_hours",
          "trial_start",
          "trial_end",
          "modified",
          "creation",
        ]),
        limit_page_length: 1,
        order_by: "modified desc",
      },
    });

    const trial = trialRes.data?.data?.[0];

    if (trial?.name) {
      mapped.unshift({
        id: `${trial.name}`,      // display id
        docName: trial.name,           // real doc id (but from Test Plan Invoice)
        invoiceNo: `${trial.name}`,
        date: trial.trial_start || trial.creation?.slice?.(0, 10) || null,
        amount: 0,
        status: trial.status,
        type: "Trial",
        plan: `Test Plan (${trial.trial_hours || 36}h)`,
        services: [],
        meta: {
          testingGoal: trial.testing_goal,
          trialStart: trial.trial_start,
          trialEnd: trial.trial_end,
        },
      });
    }

    return mapped;
  } catch (err) {
    console.warn("INVOICE FETCH WARN:", err.response?.data || err.message);
    return [];
  }
}

async function fetchSelectedServicesForUser(client, webAccountName) {
  const res = await client.get(`/api/resource/Web Account/${encodeURIComponent(webAccountName)}`);
  const rec = res.data?.data || {};
  const rows = Array.isArray(rec[WEB_ACCOUNT_SERVICES_FIELD]) ? rec[WEB_ACCOUNT_SERVICES_FIELD] : [];

  let addonIds = [];
  try {
    addonIds = JSON.parse(rec.addon_service_ids || "[]");
  } catch {
    addonIds = [];
  }

  const addonSet = new Set(
    (Array.isArray(addonIds) ? addonIds : []).map((id) => String(id || "").trim()).filter(Boolean)
  );

  return rows.map((r) => {
    const serviceId = String(r?.[CHILD_SERVICE_ID_FIELD] || "").trim();

    return {
      serviceId,
      serviceName: r?.[CHILD_SERVICE_NAME_FIELD],
      tier: r?.[CHILD_TIER_FIELD],
      domainChoice: r?.[CHILD_DOMAIN_CHOICE_FIELD] || null,
      status: r?.[CHILD_STATUS_FIELD] || "Awaiting Payment",
      isAddon: addonSet.has(serviceId),
    };
  });
}

app.post("/api/plan/attach-selection", requireAuth, rejectMailPlans("selectedServices"), async (req, res) => {
  try {
    const webAccountName = req.session?.webAccount || req.session?.user?.id;
    if (!webAccountName) {
      return res.status(401).json({ error: "Not authenticated." });
    }

    // An annual-term account's invoice must never be touched by this route's
    // eventual applyPlanAndCreateInvoice call (it has no billing-term
    // awareness) — refuse before any read/write happens. See
    // assertNotAnnualBeforePlanChange's docblock in checkoutBillingTerm.js.
    await assertNotAnnualBeforePlanChange(frappeClient(), webAccountName);

    const {
      planKey,
      selectedServices: incomingSelectedServices,
      upgradeIntent,
      upgradeMode,
    } = req.body;

    if (!planKey) return res.status(400).json({ error: "Missing planKey." });
    if (!Array.isArray(incomingSelectedServices)) {
      return res.status(400).json({ error: "selectedServices must be an array." });
    }

    // enforce membership of services in the chosen plan
    const wrong2 = incomingSelectedServices.find((s) => {
      const sid = String(s.serviceId || "").trim();
      const p = SERVICE_ID_TO_PLAN[sid];
      return p && p !== planKey;
    });
    if (wrong2) {
      return res.status(400).json({
        error: `Service "${wrong2.serviceId}" is not part of the ${planKey} plan.`,
      });
    }

    const client = frappeClient();

    // Load account
    const accRes = await client.get(
      `/api/resource/Web Account/${encodeURIComponent(webAccountName)}`
    );

    const currentPlan = String(accRes.data?.data?.plan || "None").trim();
    const existingRows = asArray(accRes.data?.data?.selected_services);

    const includedCountExisting = (existingRows || []).filter((r) => {
      const sid = String(r?.service_id || r?.[CHILD_SERVICE_ID_FIELD] || "").trim();
      return SERVICE_ID_TO_PLAN[sid] === planKey;
    }).length;


    const planIsPaid =
      planKey === "Test" || planKey === "Enterprise"
        ? false
        : await hasPaidSubscriptionForPlan(client, webAccountName, planKey);

    const isPlanChange =
      currentPlan && currentPlan !== "None" && currentPlan !== planKey;

    const serviceSummary = formatSelectedServices(incomingSelectedServices);
    const count = incomingSelectedServices.length;

    // FIX ROUND 3 (self-attestation bypass): `planIsPaid` is true whenever
    // hasPaidSubscriptionForPlan finds ANY paid Subscription invoice under
    // this plan — including one that was actually a domain registration
    // (see addonEligibility.js's module docblock). Blindly writing "Active"
    // whenever planIsPaid let a domain-only account POST an arbitrary
    // plan-included service here and self-attest it Active with nothing
    // ever paid for it, bypassing the add-on eligibility gate entirely.
    // Fix: an EXISTING row that's already in a paid status keeps that
    // status (a customer can't lose standing just by re-POSTing their
    // current selection); a genuinely NEW row always starts "Selected"
    // regardless of planIsPaid. This does not strand a real paying
    // customer — the Subscription invoice created below (for
    // Starter/Business) lists every row in `nextRows`, and paying it flips
    // matching Web Account rows to Active via
    // activateServicesForInvoiceLocked, exactly like any other purchase.
    const existingStatusByServiceId = new Map(
      existingRows.map((r) => [String(r?.service_id || "").trim(), String(r?.status || "").trim()])
    );
    // Convert incoming selection to child rows
    const incomingRows = incomingSelectedServices
      .map((s) => {
        const service_id = String(s.serviceId || "").trim();
        const existingStatus = existingStatusByServiceId.get(service_id);
        const status = PAID_SERVICE_STATUSES.has(existingStatus) ? existingStatus : "Selected";
        return {
          service_id,
          domain_choice: s.domainChoice || "",
          status,
          service_name: s.serviceName || "",
          category: s.category || "",
          tier: s.tier || "",
        };
      })
      .filter((r) => r.service_id);

    // If plan mismatch and not upgrade flow → block (same as today)
    if (isPlanChange && !upgradeIntent) {
      return res.status(400).json({
        error: `You already have an active plan (${currentPlan}). You cannot attach services from ${planKey}. Please change your plan or use Add-ons.`,
      });
    }

    // Upgrade flow: decide replace/retain based on whether current plan is paid
    let nextRows = null;

    if (isPlanChange && upgradeIntent) {
      const currentPlanPaid =
        currentPlan === "Test" || currentPlan === "Enterprise"
          ? false
          : await hasPaidSubscriptionForPlan(client, webAccountName, currentPlan);

      // Unpaid old plan → always replace
      if (!currentPlanPaid) {
        // unpaid old plan -> replace
        const oldUnpaid = await findExistingUnpaidSubscriptionInvoice(client, webAccountName, currentPlan);
        if (oldUnpaid?.name) {
          await client.put(`/api/resource/Portal Invoice/${encodeURIComponent(oldUnpaid.name)}`, {
            status: "Deleted",
          });
        }
        nextRows = incomingRows; // overwrite

        
      } else {
        // Paid old plan → obey retain/replace
        if (upgradeMode === "replace") {
          nextRows = incomingRows;

        } else if (upgradeMode === "retain") {
          // merge (your old behavior)
          const map = new Map();
          for (const row of existingRows) {
            if (row?.service_id) map.set(row.service_id, row);
          }
          for (const row of incomingRows) {
            map.set(row.service_id, { ...map.get(row.service_id), ...row });
          }
          nextRows = Array.from(map.values());

        } else {
          return res.status(409).json({
            error: "Your current plan is paid. Choose whether to retain services or replace them.",
          });
        }
      }
    } else {
      // Normal attach within same plan → merge (your old behavior)
      const map = new Map();
      for (const row of existingRows) {
        if (row?.service_id) map.set(row.service_id, row);
      }
      for (const row of incomingRows) {
        map.set(row.service_id, { ...map.get(row.service_id), ...row });
      }
      nextRows = Array.from(map.values());

    }

    // Update Web Account
    await client.put(
      `/api/resource/Web Account/${encodeURIComponent(webAccountName)}`,
      {
        plan: planKey,
        account_status: "Active",
        selected_services: nextRows,
      }
    );

    if (!isPlanChange) {
      await logPortalUpdate(client, webAccountName, {
        type: "milestone",
        engineer: "Murzak Tech",
        content: `${planKey} updated: selected ${count} service(s). ${serviceSummary}`,
      });
    }

    if (isPlanChange && upgradeIntent) {
      const modeLabel =
        upgradeMode === "retain" ? "retain services" :
        upgradeMode === "replace" ? "replace services" :
        "unspecified mode";

      await logPortalUpdate(client, webAccountName, {
        type: "milestone",
        engineer: "Murzak Tech",
        content: `Plan upgraded: ${currentPlan} → ${planKey} (${modeLabel}). Selected ${count} service(s). ${serviceSummary}`,
      });
    }

    const updates = await fetchUpdatesForUser(client, webAccountName);

    // Create base invoice for Starter/Business
    if (planKey !== "Test" && planKey !== "Enterprise") {
      await applyPlanAndCreateInvoice(client, webAccountName, planKey, nextRows.map(r => ({
        serviceId: r.service_id,
        serviceName: r.service_name,
        tier: r.tier,
        domainChoice: r.domain_choice,
        status: planIsPaid ? "Active" : "Awaiting Payment",
      })));
    }

    // Return refreshed payload
    const invoices = await fetchInvoicesForUser(client, webAccountName);
    const recordRes = await client.get(
      `/api/resource/Web Account/${encodeURIComponent(webAccountName)}`
    );
    const selectedServicesFresh = await fetchSelectedServicesForUser(client, webAccountName);

    const user = buildUserPayload({
      record: recordRes.data?.data,
      invoices,
      selectedServices: selectedServicesFresh,
      updates,
    });

    req.session.user = user;
    req.session.webAccount = webAccountName;

    return res.json({ ok: true, user, invoices });
  } catch (err) {
    const status = err.statusCode || 500;
    const body = { error: status >= 500 ? "Failed to attach selection." : err.message };
    if (err.code) body.code = err.code;
    if (status >= 500) console.error("ATTACH SELECTION ERROR:", err.response?.data || err.message);
    return res.status(status).json(body);
  }
});



function normalizeInvoiceServiceRow(r) {
  return {
    serviceId: String(r?.service_id || r?.serviceId || "").trim(),
    serviceName: String(r?.service_name || r?.serviceName || "").trim(),
    tier: String(r?.tier || "").trim(),
    domainChoice: String(r?.domain_choice || r?.domainChoice || "").trim(),
    status: String(r?.status || "Awaiting Payment").trim(),
  };
}

function normalizeInvoiceStatus(status) {
  return String(status || "").trim().toLowerCase();
}

function isInvoicePaidLike(status) {
  const s = normalizeInvoiceStatus(status);
  return s === "paid";
}

// Single canonical definition — checks for deleted/cancelled variants
function isInvoiceDeletedLike(status) {
  const s = normalizeInvoiceStatus(status);
  return s === "deleted" || s.includes("deleted") || s === "cancelled" || s.includes("cancelled") || s === "canceled";
}

function isInvoiceUnpaidLike(status) {
  const s = normalizeInvoiceStatus(status);
  return s === "unpaid" || s === "awaiting payment" || s === "pending";
}

function convertKesToPaypalAmount(amountKes) {
  const rate = Number(process.env.KES_TO_USD_RATE || 0);

  const kes = Number(amountKes || 0);
  if (!Number.isFinite(rate) || rate <= 0) {
    throw new Error("Invalid KES_TO_USD_RATE configuration.");
  }
  if (!Number.isFinite(kes) || kes <= 0) {
    return "0.00";
  }

  return (kes * rate).toFixed(2);
}

async function reconcileServiceDeletionAgainstInvoices(client, webAccountName, serviceId) {
  const invoices = await fetchInvoicesForUser(client, webAccountName);

  const targetInvoices = (Array.isArray(invoices) ? invoices : []).filter((inv) => {
    if (!inv?.id && !inv?.name) return false;

    const status = normalizeInvoiceStatus(inv?.status);

    if (isInvoiceDeletedLike(status)) return false;
    if (isInvoicePaidLike(status)) return false;

    return isInvoiceUnpaidLike(status);
  });

  for (const inv of targetInvoices) {
    let invoiceName = String(inv?.name || "").trim();

    if (!invoiceName) {
      const invoiceNo = String(inv?.id || inv?.invoiceNo || "").trim();

      if (invoiceNo) {
        const lookupRes = await client.get("/api/resource/Portal Invoice", {
          params: {
            fields: JSON.stringify(["name", "invoice_no", "status", "type"]),
            filters: JSON.stringify([
              ["web_account", "=", webAccountName],
              ["invoice_no", "=", invoiceNo],
            ]),
            limit_page_length: 1,
          },
        });

        const matched = Array.isArray(lookupRes.data?.data) ? lookupRes.data.data[0] : null;
        invoiceName = String(matched?.name || "").trim();
      }
    }

    if (!invoiceName) {
      console.warn("[RECONCILE] could not resolve invoice docname", inv);
      continue;
    }

    const invoiceRes = await client.get(`/api/resource/Portal Invoice/${encodeURIComponent(invoiceName)}`);
    const invoice = invoiceRes.data?.data || {};

    const existingRows = Array.isArray(invoice?.[PORTAL_INVOICE_SERVICES_FIELD])
      ? invoice[PORTAL_INVOICE_SERVICES_FIELD]
      : [];

    const existingServices = existingRows
      .map(normalizeInvoiceServiceRow)
      .filter((s) => !!s.serviceId);

    const filteredServices = existingServices.filter((s) => s.serviceId !== serviceId);

    // nothing to change for this invoice
    if (filteredServices.length === existingServices.length) {
      continue;
    }

    // if no rows remain, mark invoice deleted
    if (filteredServices.length === 0) {
      await client.put(`/api/resource/Portal Invoice/${encodeURIComponent(invoiceName)}`, {
        status: "Deleted",
      });
      continue;
    }

    // otherwise update rows + amount
    const invoiceType = String(invoice?.type || "");
    const isAddonInvoice = invoiceType.toLowerCase().includes("add-on") || invoiceType.toLowerCase().includes("addon");

    const updatedRows = buildInvoiceServiceRows(
      filteredServices.map((s) => ({
        ...s,
        status: s.status || "Awaiting Payment",
      }))
    );

    const payload = {
      [PORTAL_INVOICE_SERVICES_FIELD]: updatedRows,
    };

    if (isAddonInvoice) {
      const repricedKes = sumSelectedServicesMonthlyKes(filteredServices);
      // A bundle order's checkout invoice keeps the saving it recorded for
      // pairings whose primary and companion are both still on it (null =>
      // not a bundle checkout invoice, or bundles off: priced as before).
      // The saving is the recorded figure, never derived from the invoice.
      const keptSavingKes = await remainingCheckoutSavingKes({
        client,
        invoiceDocName: invoiceName,
        remainingServiceIds: filteredServices.map((s) => s.serviceId),
      });
      payload.amount = keptSavingKes > 0 && repricedKes - keptSavingKes >= 1 ? repricedKes - keptSavingKes : repricedKes;
    }

    await client.put(`/api/resource/Portal Invoice/${encodeURIComponent(invoiceName)}`, payload);
  }
}



// ----------------------------------------
// --- M-PESA STK PUSH (Safaricom Daraja) ---
// ----------------------------------------

/**
 * Returns a Daraja OAuth access token.
 * Cached for 55 minutes to avoid hammering the auth endpoint.
 */
let _mpesaTokenCache = null;
async function getMpesaAccessToken() {
  const now = Date.now();
  if (_mpesaTokenCache && _mpesaTokenCache.expiresAt > now) {
    return _mpesaTokenCache.token;
  }

  const env = (process.env.MPESA_ENV || "sandbox").toLowerCase();
  const baseUrl =
    env === "production"
      ? "https://api.safaricom.co.ke"
      : "https://sandbox.safaricom.co.ke";

  const credentials = Buffer.from(
    `${process.env.MPESA_CONSUMER_KEY}:${process.env.MPESA_CONSUMER_SECRET}`
  ).toString("base64");

  const resp = await axios.get(`${baseUrl}/oauth/v1/generate?grant_type=client_credentials`, {
    headers: { Authorization: `Basic ${credentials}` },
    // Bounded: this call sits directly in front of the STK push, so a stalled
    // token fetch blocks the payment request with no upper limit.
    timeout: DARAJA_TIMEOUT_MS,
  });

  const token = resp.data?.access_token;
  if (!token) throw new Error("Failed to obtain M-Pesa access token.");

  _mpesaTokenCache = { token, expiresAt: now + 55 * 60 * 1000 };
  return token;
}

/** Normalise a Kenyan phone number to the 2547xxxxxxxx format. */
function normalizeMpesaPhone(raw) {
  const digits = String(raw || "").replace(/\D/g, "");
  if (digits.startsWith("254") && digits.length === 12) return digits;
  if (digits.startsWith("0") && digits.length === 10) return "254" + digits.slice(1);
  if (digits.length === 9 && (digits.startsWith("7") || digits.startsWith("1")))
    return "254" + digits;
  return null;
}

// Initiate STK Push

// Extract a named value from the M-Pesa CallbackMetadata.Item array.
function mpesaMetaValue(body, name) {
  const items = body?.CallbackMetadata?.Item || [];
  const hit = items.find((i) => String(i?.Name).toLowerCase() === String(name).toLowerCase());
  return hit ? hit.Value : undefined;
}

// M-Pesa Daraja async callback (configure MPESA_CALLBACK_URL to point here publicly).
// Safaricom does not sign callbacks, so we defend the endpoint with an unguessable
// shared-secret token embedded in the callback URL (?token=...) and verify the
// amount paid against the invoice before activating anything.

// Poll payment status — frontend polls this after sending STK push

// ----------------------------------------
// --- PAYPAL WEBHOOK (out-of-band truth) ---
// ----------------------------------------
// Authoritative, browser-independent payment reconciliation. Reconciles a paid
// capture even if the buyer closed the tab before /capture-order returned, and
// reverses activation on refund/chargeback. Signature is verified server-side
// via PayPal's API; FAILS CLOSED (rejects unverified / unconfigured in prod).
const { verifyWebhookSignature, extractInvoiceName } = require("./services/paypalWebhook");

// Flip a Portal Invoice's services back to Suspended and the invoice to a
// non-paid status. Best-effort, only ever called from a verified webhook.
async function suspendServicesForInvoice(client, invoiceDocName, newInvoiceStatus) {
  const invRes = await client.get(
    `/api/resource/Portal Invoice/${encodeURIComponent(invoiceDocName)}`
  );
  const inv = invRes.data?.data;
  if (!inv?.name) return;

  // Only ever reverse an invoice that is actually PAID. This makes the handler
  // idempotent (a second refund/reversal event sees a non-paid status and skips)
  // and prevents a DENIED event on an already-unpaid invoice from doing writes.
  if (String(inv.status || "").toLowerCase() !== "paid") {
    console.warn(`[paypal webhook] skip reverse: invoice ${invoiceDocName} not Paid (status=${inv.status}).`);
    return;
  }

  // Don't suspend a live free trial just because its small verification charge
  // was refunded — a KES-1 verification refund must not kill a legitimate trial.
  if (isVerificationOnly(inv.amount)) {
    console.warn(`[paypal webhook] skip reverse: ${invoiceDocName} is a free-trial verification invoice.`);
    return;
  }

  await client.put(`/api/resource/Portal Invoice/${encodeURIComponent(inv.name)}`, {
    status: newInvoiceStatus,
  });

  const serviceIds = (Array.isArray(inv[PORTAL_INVOICE_SERVICES_FIELD]) ? inv[PORTAL_INVOICE_SERVICES_FIELD] : [])
    .map((s) => s?.[CHILD_SERVICE_ID_FIELD])
    .filter(Boolean);
  if (!serviceIds.length || !inv.web_account) return;

  const accRes = await client.get(
    `/api/resource/Web Account/${encodeURIComponent(inv.web_account)}`
  );
  const account = accRes.data?.data || {};
  const rows = Array.isArray(account[WEB_ACCOUNT_SERVICES_FIELD])
    ? account[WEB_ACCOUNT_SERVICES_FIELD]
    : [];
  const updatedRows = rows.map((r) =>
    serviceIds.includes(r[CHILD_SERVICE_ID_FIELD])
      ? { ...r, [CHILD_STATUS_FIELD]: "Suspended" }
      : r
  );
  await client.put(`/api/resource/Web Account/${encodeURIComponent(inv.web_account)}`, {
    [WEB_ACCOUNT_SERVICES_FIELD]: updatedRows,
  });
}

app.post("/api/paypal/webhook", async (req, res) => {
  try {
    const event = req.body || {};

    // 1) Verify the signature. FAIL CLOSED in production.
    let verified = false;
    let reason = "";
    try {
      const result = await verifyWebhookSignature({ headers: req.headers, event });
      verified = result.verified;
      reason = result.reason || "";
    } catch (e) {
      console.error("PAYPAL WEBHOOK: verification call failed:", e.response?.data || e.message);
      // Transient verification failure — let PayPal retry.
      return res.status(500).json({ ok: false });
    }

    if (!verified) {
      if (process.env.NODE_ENV === "production") {
        console.error("PAYPAL WEBHOOK: rejected — signature not verified:", reason);
        return res.status(401).json({ ok: false });
      }
      console.warn("PAYPAL WEBHOOK: signature not verified (allowed in non-prod):", reason);
    }

    const type = event.event_type;
    const resource = event.resource;
    const invoiceDocName = extractInvoiceName(resource);

    // Acknowledge events we don't act on so PayPal stops retrying them.
    if (!invoiceDocName) {
      console.warn("PAYPAL WEBHOOK: no invoice reference on", type);
      return res.status(200).json({ ok: true, ignored: true });
    }

    const client = frappeClient();

    if (type === "PAYMENT.CAPTURE.COMPLETED") {
      const invRes = await client.get(
        `/api/resource/Portal Invoice/${encodeURIComponent(invoiceDocName)}`
      );
      const inv = invRes.data?.data;
      if (!inv?.name) {
        console.warn("PAYPAL WEBHOOK: invoice not found:", invoiceDocName);
        return res.status(200).json({ ok: true, ignored: true });
      }

      // Idempotent: already reconciled (likely by the browser capture-order call).
      if (String(inv.status || "").toLowerCase() === "paid") {
        return res.status(200).json({ ok: true, alreadyPaid: true });
      }

      // Verify the captured amount matches what we billed (fail closed).
      // Shared with the capture flow via capturedAmountMatches so they can't drift.
      const capturedValue = Number(resource?.amount?.value);
      const capturedCurrency = resource?.amount?.currency_code;
      // expectedUsd: the amount snapshotted when the PayPal order was created,
      // i.e. what the buyer actually approved. Must match what the synchronous
      // capture path verifies against, or this rail rejects captures the other
      // one accepts (and vice versa) whenever the FX rate or the invoice moves.
      if (!capturedAmountMatches({
        invoiceAmountKes: inv.amount,
        capturedValue,
        capturedCurrency,
        expectedUsd: inv.paypal_expected_usd,
      })) {
        // This is money that has already left the customer's account. Record
        // it against the invoice and answer 200 so PayPal stops retrying a
        // decision that will never change — but never let it vanish silently,
        // which is what returning {ignored:true} alone used to do.
        await recordPaymentException({
          frappeClient: client,
          invoice: inv,
          jsonResponse: { id: resource?.supplementary_data?.related_ids?.order_id || null,
                          purchase_units: [{ amount: resource?.amount,
                                             payments: { captures: [{ id: resource?.id, amount: resource?.amount }] } }] },
          reason: `PayPal webhook amount mismatch. Captured ${capturedValue} ${capturedCurrency || "?"}.`,
          code: "AMOUNT_MISMATCH",
        });
        return res.status(200).json({ ok: true, ignored: true, recorded: true });
      }

      await activateServicesForInvoice({
        req: { session: { webAccount: inv.web_account, user: { id: inv.web_account } } },
        invoiceDocName: inv.name,
        paymentVerified: true,
        frappeClient,
        PORTAL_INVOICE_SERVICES_FIELD,
        CHILD_SERVICE_ID_FIELD,
        WEB_ACCOUNT_SERVICES_FIELD,
        CHILD_STATUS_FIELD,
        fetchInvoicesForUser,
        fetchSelectedServicesForUser,
        buildUserPayload,
      });
      console.log("PAYPAL WEBHOOK: reconciled capture for invoice:", inv.name);
      return res.status(200).json({ ok: true });
    }

    if (
      type === "PAYMENT.CAPTURE.REFUNDED" ||
      type === "PAYMENT.CAPTURE.REVERSED" ||
      type === "PAYMENT.CAPTURE.DENIED"
    ) {
      const newStatus = type === "PAYMENT.CAPTURE.DENIED" ? "Unpaid" : "Refunded";
      await suspendServicesForInvoice(client, invoiceDocName, newStatus);
      console.warn(`PAYPAL WEBHOOK: ${type} -> ${newStatus}, services suspended for`, invoiceDocName);
      return res.status(200).json({ ok: true, reversed: true });
    }

    // Unhandled but valid event — acknowledge.
    return res.status(200).json({ ok: true, ignored: true });
  } catch (err) {
    console.error("PAYPAL WEBHOOK ERROR:", err.response?.data || err.message);
    // Transient — let PayPal retry.
    return res.status(500).json({ ok: false });
  }
});

// -------------

// --- REGISTER ---
// -------------

app.post("/api/plan/select-with-services", rejectMailPlans("selectedServices"), async (req, res) => {
  try {
    const { planName, selectedServices } = req.body;

    const planKey = PLAN_NAME_TO_KEY?.[planName] || planName; // supports sending PlanKey directly
    if (!planKey) return res.status(400).json({ error: "Invalid planName" });

    const norm = normalizeSelectedServices(selectedServices);
    assertOrderWithinCapacity(norm);

    // Fleet gate at the storefront's first commitment point. Nothing is
    // billed here — the selection is only parked on the session — but this is
    // where the customer is told the configuration is available, and letting
    // them fill in the whole sign-up form before discovering the box is full
    // is both a bad experience and how oversold orders reached provisioning.
    // register re-checks (session state can go stale); this is the early,
    // honest answer.
    await assertFleetHasHeadroom({ client: frappeClient(), selectedServices: norm });

    req.session.pendingPlan = planKey;
    req.session.pendingServices = norm;

    return res.json({ ok: true, pendingPlan: planKey, pendingServicesCount: norm.length });
  } catch (err) {
    console.error("PLAN+SERVICES SELECT ERROR:", err.message);
    const body = { error: err.message || "Failed to store selection." };
    if (err.code) body.code = err.code;
    if (err.code === "CAPACITY") body.waitlistAvailable = true;
    return res.status(err.statusCode || 500).json(body);
  }
});

// ----------
// --- LOGIN ---
// ----------

// ----------
// --- GOOGLE SIGN-IN ---
// ----------
// The browser performs the Google popup (Firebase Auth) and sends us the signed
// ID token. We verify it server-side, then find-or-create the matching Frappe
// Web Account by verified email and establish the SAME Express session the
// password flow uses. Frappe + the session cookie remain the source of truth;
// Firebase is only the identity provider.

// ----------
// --- FORGOT PASSWORD ---
// ----------
// Always responds 200 with a generic message to avoid leaking which emails exist.

// ----------
// --- RESET PASSWORD ---
// ----------

// ----------
// --- CHANGE PASSWORD (logged in) ---
// ----------

// ----------
// --- VERIFY EMAIL ---
// ----------
// Best-effort: marks email_verified on the Web Account if the field exists in the
// doctype. Login is not blocked on verification to avoid locking out existing users.

// ------------------------
// INVOICE DELETE (SOFT)
// ------------------------
const { sendInvoiceDeletedEmail } = require("./utils/mailer");


// -----------------------------
// DOWNLOAD SINGLE INVOICE (PDF)
// -----------------------------

const archiver = require("archiver");

// ------------------------------------
// DOWNLOAD ALL INVOICES (ZIP OF PDFs)
// ------------------------------------

// --- CLIENT MESSAGES / REQUESTS --- 
app.post("/api/requests", publicFormLimiter, async (req, res) => {
  try {
    const {
      firstName,
      lastName,
      email,
      companyName,
      message,
      requestType, // "Sales Inquiry" | "Demo Request"
      pageUrl
    } = req.body;

    // basic validation
    if (!firstName || !lastName || !email || !companyName || !message || !requestType) {
      return res.status(400).json({ error: "Missing required fields." });
    }

    const client = frappeClient();

    const payload = {
      first_name: firstName,
      last_name: lastName,
      email: email,
      company_name: companyName,
      message: message,
      request_type: requestType,
      source: "Website",
      page_url: pageUrl || "",
      ip_address: clientIp(req),
      user_agent: req.headers["user-agent"] || "",
      status: "New",
    };

    const createResp = await client.post("/api/resource/Client Messages", payload);

    // Email will be sent by Frappe Notification automatically
    return res.json({ ok: true, id: createResp.data?.data?.name });
  } catch (err) {
    console.error("REQUEST CREATE ERROR:", err.response?.data || err.message);
    return res.status(500).json({ error: "Failed to submit request." });
  }
});

// --- PORTAL USER CHAT: create thread ---


// Unread chat badge for portal user

// --- PORTAL USER CHAT: get thread (with messages) ---

// --- PORTAL USER CHAT: append message (RELIABLE) ---





// Upload files

// Object-level authorization for a private Frappe file. We look the File doc up
// by its url and confirm it is attached to a record the session user owns.
// Fail closed: unknown files / unrecognised attachment types are denied.
async function userOwnsPrivateFile(client, fileUrl, session) {
  try {
    const email = String(session?.user?.email || "").trim().toLowerCase();
    const webAccount = session?.webAccount || session?.user?.id || null;

    const resp = await client.get("/api/resource/File", {
      params: {
        filters: JSON.stringify([["file_url", "=", fileUrl]]),
        fields: JSON.stringify(["name", "attached_to_doctype", "attached_to_name"]),
        limit_page_length: 1,
      },
    });
    const file = resp.data?.data?.[0];
    if (!file) return false;

    const dt = file.attached_to_doctype;
    const dn = file.attached_to_name;
    if (!dt || !dn) return false;

    if (dt === "Web Account") {
      return !!webAccount && dn === webAccount;
    }
    if (dt === "Portal Users Requests") {
      const thread = (await client.get(`/api/resource/Portal Users Requests/${encodeURIComponent(dn)}`)).data?.data;
      return !!thread && String(thread.email || "").trim().toLowerCase() === email && !!email;
    }
    if (dt === "Portal Invoice") {
      const invoice = (await client.get(`/api/resource/Portal Invoice/${encodeURIComponent(dn)}`)).data?.data;
      return !!invoice && !!webAccount && invoice.web_account === webAccount;
    }
    return false; // unrecognised attachment type -> deny
  } catch (e) {
    console.warn("FILE OWNERSHIP CHECK WARN:", e.response?.data || e.message);
    return false;
  }
}


// --- PORTAL UPDATES (notifications) ---
const PORTAL_UPDATE_DOCTYPE = "Portal Update";

async function logPortalUpdate(client, webAccountName, update) {
  try {
    if (!webAccountName) return;

    const type =
      update?.type === "technical" || update?.type === "alert" || update?.type === "milestone"
        ? update.type
        : "milestone";

    const payload = {
      doctype: PORTAL_UPDATE_DOCTYPE,
      web_account: webAccountName,
      type,
      engineer: String(update?.engineer || "Murzak Tech"),
      content: String(update?.content || "").trim(),
      acknowledged: update?.acknowledged ? 1 : 0,
      is_chat: update.is_chat ? 1 : 0,
      created_at: mysqlDatetimeUTC(),
    };

    // Never block the main action on notification failures
    if (!payload.content) return;

    await client.post(`/api/resource/${encodeURIComponent(PORTAL_UPDATE_DOCTYPE)}`, payload);
  } catch (e) {
    console.warn("PORTAL UPDATE LOG WARN:", e.response?.data || e.message);
  }
}

async function fetchUpdatesForUser(client, webAccountName) {
  const res = await client.get("/api/resource/Portal Update", {
    params: {
      filters: JSON.stringify([["web_account", "=", webAccountName]]),
      fields: JSON.stringify(["name", "type", "engineer", "content", "created_at", "acknowledged"]),
      order_by: "created_at desc",
      limit_page_length: 50,
    },
  });

  const rows = Array.isArray(res.data?.data) ? res.data.data : [];
  return rows.map((u) => ({
    id: u.name,
    type: u.type || "info",
    engineer: u.engineer || "Murzak Tech",
    content: u.content || "",
    timestamp: u.creation || u.created_at || mysqlDatetimeUTC(),
    acknowledged: !!u.acknowledged,
  }));
}

app.post("/api/updates/ack", requireAuth, async (req, res) => {
  try {
    const webAccountName = req.session?.webAccount || req.session?.user?.id;
    if (!webAccountName) return res.status(401).json({ error: "Not authenticated." });

    const { id } = req.body || {};
    if (!id) return res.status(400).json({ error: "Missing update id." });

    const client = frappeClient();

    // Optional safety: ensure update belongs to user
    const row = (await client.get(`/api/resource/${encodeURIComponent(PORTAL_UPDATE_DOCTYPE)}/${encodeURIComponent(id)}`)).data?.data;
    if (!row || row.web_account !== webAccountName) return res.status(403).json({ error: "Not allowed." });

    await client.put(`/api/resource/${encodeURIComponent(PORTAL_UPDATE_DOCTYPE)}/${encodeURIComponent(id)}`, {
      acknowledged: 1,
    });

    return res.json({ ok: true });
  } catch (err) {
    console.error("UPDATES ACK ERROR:", err.response?.data || err.message);
    return res.status(500).json({ error: "Failed to acknowledge update." });
  }
});





// --- WEBSITE HOSTING ---
const HOSTING_SERVICE_ID = "biz-web-hosting";

async function getActiveHostingServiceForUser(client, webAccountName) {
  const selected = await fetchSelectedServicesForUser(client, webAccountName);

  const svc = selected.find((s) => String(s.serviceId || "").trim() === HOSTING_SERVICE_ID);

  if (!svc) {
    const err = new Error("Website Hosting service not found on your account.");
    err.statusCode = 404;
    throw err;
  }

  if (String(svc.status || "").trim() !== "Active") {
    const err = new Error("Website Hosting is not active on your account.");
    err.statusCode = 403;
    throw err;
  }

  return svc;
}

// White-label guard: customer-facing payloads must never name the upstream
// vendor (registrar/host). Old rows may still carry it, so sanitize on read.
const UPSTREAM_VENDOR_NAMES = /hostinger|coolify/i;
function toCustomerProvider(provider) {
  const p = String(provider || "").trim();
  if (!p || UPSTREAM_VENDOR_NAMES.test(p)) return "Murzak Cloud";
  return p;
}

async function fetchHostingDomainPurchaseRequests(client, webAccountName) {
  const res = await client.get("/api/resource/Hosting Domain Purchase Request", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
      ]),
      fields: JSON.stringify([
        "name",
        "requested_name",
        "requested_tld",
        "full_domain",
        "status",
        "notes",
        "provider",
        "is_primary",
        "creation",
      ]),
      limit_page_length: 100,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    requestedName: row.requested_name,
    requestedTld: row.requested_tld,
    fullDomain: row.full_domain,
    status: row.status,
    notes: row.notes || "",
    provider: toCustomerProvider(row.provider),
    isPrimary: !!row.is_primary,
    createdAt: row.creation,
  }));
}

async function fetchHostingMurzakSubdomains(client, webAccountName) {
  const res = await client.get("/api/resource/Hosting Murzak Subdomain", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
      ]),
      fields: JSON.stringify([
        "name",
        "requested_label",
        "full_subdomain",
        "status",
        "target_type",
        "target_value",
        "notes",
        "is_primary",
        "creation",
      ]),
      limit_page_length: 100,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    requestedLabel: row.requested_label,
    fullSubdomain: row.full_subdomain,
    status: row.status,
    targetType: row.target_type,
    targetValue: row.target_value,
    notes: row.notes || "",
    isPrimary: !!row.is_primary,
    createdAt: row.creation,
  }));
}

async function fetchHostingExternalDomains(client, webAccountName) {
  const res = await client.get("/api/resource/Hosting External Domain Connection", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
      ]),
      fields: JSON.stringify([
        "name",
        "domain_name",
        "status",
        "registrar",
        "nameserver_1",
        "nameserver_2",
        "a_record",
        "verification_notes",
        "is_primary",
        "creation",
      ]),
      limit_page_length: 100,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    domainName: row.domain_name,
    status: row.status,
    registrar: row.registrar || "",
    nameserver1: row.nameserver_1 || "",
    nameserver2: row.nameserver_2 || "",
    aRecord: row.a_record || "",
    verificationNotes: row.verification_notes || "",
    isPrimary: !!row.is_primary,
    createdAt: row.creation,
  }));
}


async function fetchHostingSite(client, webAccountName) {
  const res = await client.get("/api/resource/Hosting Site", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
        ["status", "in", ["active", "pending", "suspended", "Active", "Pending", "Suspended"]],
      ]),
      fields: JSON.stringify([
        "name",
        "site_type",
        "primary_host",
        "customer_domain",
        "status",
        "plan_name",
        "tier",
        "storage_limit_mb",
        "storage_used_mb",
        "ssl_status",
        "document_root",
        "notes",
        "creation",
      ]),
      limit_page_length: 1,
      order_by: "modified desc",
    },
  });

  const row = res.data?.data?.[0];
  if (!row) return null;

  return {
    id: row.name,
    siteType: row.site_type,
    primaryHost: row.primary_host,
    customerDomainId: row.customer_domain || null,
    status: String(row.status || "").toLowerCase(),
    planName: row.plan_name || "",
    tier: row.tier || "",
    storageLimitMb: Number(row.storage_limit_mb || 0),
    storageUsedMb: Number(row.storage_used_mb || 0),
    sslStatus: String(row.ssl_status || "none").toLowerCase(),
    documentRoot: row.document_root || "",
    notes: row.notes || "",
    createdAt: row.creation,
  };
}

async function fetchHostingFiles(client, webAccountName, hostingSiteName) {
  if (!hostingSiteName) return [];

  const res = await client.get("/api/resource/Hosting File", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
        ["hosting_site", "=", hostingSiteName],
      ]),
      fields: JSON.stringify([
        "name",
        "file_name",
        "file_path",
        "file_size_mb",
        "file_type",
        "upload_category",
        "status",
        "is_active_build",
        "notes",
        "creation",
      ]),
      limit_page_length: 200,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    fileName: row.file_name,
    filePath: toDisplayHostingPath(row.file_path || ""),
    fileSizeMb: Number(row.file_size_mb || 0),
    fileType: row.file_type || "",
    uploadCategory: row.upload_category || "",
    status: row.status || "",
    isActiveBuild: !!row.is_active_build,
    notes: row.notes || "",
    createdAt: row.creation,
  }));
}

async function fetchHostingDeployments(client, webAccountName, hostingSiteName) {
  if (!hostingSiteName) return [];

  const res = await client.get("/api/resource/Hosting Deployment", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
        ["hosting_site", "=", hostingSiteName],
      ]),
      fields: JSON.stringify([
        "name",
        "source_file",
        "deployment_type",
        "status",
        "target_path",
        "notes",
        "creation",
      ]),
      limit_page_length: 100,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    sourceFile: row.source_file || "",
    deploymentType: row.deployment_type || "",
    status: row.status || "",
    targetPath: row.target_path || "",
    notes: row.notes || "",
    createdAt: row.creation,
  }));
}

async function fetchHostingActivity(client, webAccountName, hostingSiteName) {
  if (!hostingSiteName) return [];

  const res = await client.get("/api/resource/Hosting Activity Log", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
        ["hosting_site", "=", hostingSiteName],
      ]),
      fields: JSON.stringify([
        "name",
        "event_type",
        "title",
        "description",
        "creation",
      ]),
      limit_page_length: 100,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    eventType: row.event_type || "",
    title: row.title || "",
    description: row.description || "",
    createdAt: row.creation,
  }));
}

async function fetchHostingSubdomains(client, webAccountName, hostingSiteName) {
  if (!hostingSiteName) return [];

  const res = await client.get("/api/resource/Hosting Subdomain", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
        ["hosting_site", "=", hostingSiteName],
      ]),
      fields: JSON.stringify([
        "name",
        "parent_host",
        "subdomain_label",
        "full_subdomain",
        "target_type",
        "target_value",
        "status",
        "notes",
        "creation",
      ]),
      limit_page_length: 100,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    requestedLabel: row.subdomain_label || "",
    fullSubdomain: row.full_subdomain || "",
    status: row.status || "",
    targetType: row.target_type || "",
    targetValue: row.target_value || "",
    notes: row.notes || "",
    createdAt: row.creation,
  }));
}

async function fetchHostingSupportRequests(client, webAccountName) {
  const res = await client.get("/api/resource/Hosting Support Request", {
    params: {
      filters: JSON.stringify([
        ["web_account", "=", webAccountName],
        ["service_id", "=", HOSTING_SERVICE_ID],
      ]),
      fields: JSON.stringify([
        "name",
        "category",
        "title",
        "description",
        "status",
        "creation",
      ]),
      limit_page_length: 100,
      order_by: "creation desc",
    },
  });

  return (res.data?.data || []).map((row) => ({
    id: row.name,
    category: row.category,
    title: row.title,
    description: row.description,
    status: row.status,
    createdAt: row.creation,
  }));
}


async function recalculateHostingStorageUsage(client, hostingSiteName) {
  const filesRes = await client.get("/api/resource/Hosting File", {
    params: {
      filters: JSON.stringify([
        ["hosting_site", "=", hostingSiteName],
        ["status", "!=", "archived"],
      ]),
      fields: JSON.stringify(["name", "file_size_mb"]),
      limit_page_length: 500,
    },
  });

  const rows = filesRes.data?.data || [];
  const total = rows.reduce((sum, row) => sum + Number(row.file_size_mb || 0), 0);

  await client.put(`/api/resource/Hosting Site/${encodeURIComponent(hostingSiteName)}`, {
    storage_used_mb: total,
  });

  return total;
}

function getHostingStorageAllocationMb({ tier = "", planName = "" }) {
  const tierValue = String(tier || "").trim().toLowerCase();
  const planValue = String(planName || "").trim().toLowerCase();

  const combined = `${tierValue} ${planValue}`;

  if (combined.includes("trial")) return 0;
  if (combined.includes("starter")) return 25 * 1024;
  if (combined.includes("business")) return 50 * 1024;
  if (combined.includes("enterprise")) return 0;

  return 25 * 1024;
}


async function ensureUserOwnsHostingService(client, webAccountName) {
  const selected = await fetchSelectedServicesForUser(client, webAccountName);
  const svc = selected.find((s) => String(s.serviceId || "").trim() === HOSTING_SERVICE_ID);

  if (!svc) {
    const err = new Error("Website Hosting service not found on your account.");
    err.statusCode = 404;
    throw err;
  }

  if (String(svc.status || "").trim() !== "Active") {
    const err = new Error("Website Hosting is not active on your account.");
    err.statusCode = 403;
    throw err;
  }

  return svc;
}

// Thin bindings over services/hostingActivityLog.js: that module is pure
// (serviceId and the storage-allocation heuristic are passed in rather than
// closed over) so it's importable and unit-testable without booting Express.
// These wrappers restore the old call signature everywhere else in this file
// and in routes/hostingRoutes.js so nothing downstream had to change.
function createHostingActivityLog(client, opts) {
  return hostingActivityLogService.createHostingActivityLog(client, {
    ...opts,
    serviceId: HOSTING_SERVICE_ID,
  });
}

function findExistingHostingSiteByHost(client, webAccountName, primaryHost) {
  return hostingActivityLogService.findExistingHostingSiteByHost(client, {
    webAccountName,
    serviceId: HOSTING_SERVICE_ID,
    primaryHost,
  });
}

function ensurePendingHostingSiteForRequest(client, opts) {
  return hostingActivityLogService.ensurePendingHostingSiteForRequest(client, {
    ...opts,
    serviceId: HOSTING_SERVICE_ID,
    getStorageAllocationMb: getHostingStorageAllocationMb,
  });
}

function activateHostingSite(client, opts) {
  return hostingActivityLogService.activateHostingSite(client, {
    ...opts,
    serviceId: HOSTING_SERVICE_ID,
  });
}

async function finalizeMurzakSubdomainProvisioning(client, {
  webAccountName,
  subdomainDocName,
  hostingSiteName,
  fullSubdomain,
  documentRoot,
}) {
  await client.put(
    `/api/resource/Hosting Murzak Subdomain/${encodeURIComponent(subdomainDocName)}`,
    {
      status: "active",
      is_primary: 1,
    }
  );

  await activateHostingSite(client, {
    webAccountName,
    hostingSiteName,
    primaryHost: fullSubdomain,
    documentRoot,
    sslStatus: "pending",
    notes: "Provisioning completed and site activated.",
  });
}

async function ensureHostingSiteStorageAllocation(client, hostingSiteName, { tier = "", planName = "" }) {
  const storageLimitMb = getHostingStorageAllocationMb({ tier, planName });

  await client.put(`/api/resource/Hosting Site/${encodeURIComponent(hostingSiteName)}`, {
    storage_limit_mb: storageLimitMb,
  });

  return storageLimitMb;
}











function ensureSafeFileName(name = "") {
  return String(name || "").replace(/[^a-zA-Z0-9._-]/g, "_");
}

function buildHostingUploadDir(webAccountName, hostingSiteName) {
  return path.join(__dirname, "storage", "hosting", String(webAccountName), String(hostingSiteName), "uploads");
}

function buildHostingRelativePath(webAccountName, hostingSiteName, safeName) {
  return path.join(
    "hosting",
    String(webAccountName),
    String(hostingSiteName),
    "uploads",
    String(safeName)
  ).replace(/\\/g, "/");
}

function buildHostingAbsolutePath(relativePath) {
  return path.join(__dirname, "storage", relativePath);
}

function toDisplayHostingPath(relativePath = "") {
  const clean = String(relativePath || "").replace(/\\/g, "/");
  const marker = "/uploads/";
  const idx = clean.indexOf(marker);
  if (idx >= 0) return clean.slice(idx);
  return clean;
}




// --- LOGOUT ---

async function getWebAccountByEmail(client, email) {
  const resp = await client.get("/api/resource/Web Account", {
    params: {
      fields: JSON.stringify(["name", "work_email", "account_holder_name", "entity_name"]),
      filters: JSON.stringify([["work_email", "=", email]]),
      limit_page_length: 1,
    },
  });
  const rows = resp.data?.data || [];
  return rows.length ? rows[0] : null;
}

// --- HEALTH (unauthenticated liveness probe: CI, uptime monitors, LBs) ---
app.get("/api/health", (req, res) => {
  res.json({ ok: true });
});

// --- DEEP HEALTH (unauthenticated: can checkout actually work right now?) ---
// /api/health above stays green while Frappe is unreachable, which is when
// sign-in, checkout and payment activation are all failing. This one answers
// 503 in that case, so an uptime monitor pointed here notices. Cached and
// time-boxed, and it never says why a check failed. See services/deepHealth.js.
const deepHealth = require("./services/deepHealth").createDeepHealth({
  frappe: async () => {
    if (process.env.MOCK_FRAPPE === "true") return;
    await frappeClient().get("/api/method/ping", { timeout: 5000 });
  },
  // Only when a session store is configured: without REDIS_URL sessions live in
  // this process and there is nothing separate to be down.
  ...(redisClient ? { sessions: async () => { await redisClient.ping(); } } : {}),
});
app.get("/api/health/deep", async (req, res) => {
  const result = await deepHealth();
  res.set("Cache-Control", "no-store");
  res.status(result.ok ? 200 : 503).json(result);
});

// --- ME (session check) ---
app.get("/api/me", (req, res) => {
  if (!req.session?.user) {
    return res.status(401).json({ ok: false, user: null });
  }
  res.json({ ok: true, user: req.session.user });
});


// ---- Provisioning (admin) ----
// List provisioning jobs, optionally filtered by status.

// Trigger a single runner pass on demand (does nothing the loop wouldn't, but
// lets an admin push the queue without waiting for the interval).

// Re-queue a failed / needs_human job for another runner attempt.

// Capacity overview: targets + per-target reserved RAM + open scale-out requests.

// Go-live readiness checklist (what's configured after adding env vars).

// Dispatcher health: mode (poll/bullmq/off) and, in bullmq mode, queue counts.

// ---- Frontend Routes (SPA fallback) ----
// Important: This must be AFTER API routes.
// Any route not matched above will return the React app.

// ==========================================
// MOUNT EXTRACTED ROUTES
// ==========================================
const routeContext = {
  // Payment/billing critical: these four were missing after the route
  // extraction, leaving them undefined inside the routers (STK push 500,
  // M-Pesa callback crash post-payment, silent reset-email failure).
  activateServicesForInvoice,
  effectiveChargeKes,
  isVerificationOnly,
  sendInvoiceDeletedEmail,
  sendPasswordResetEmail,
  sendVerificationEmail,
  express,
  session,
  bcrypt,
  axios,
  bodyParser,
  path,
  FormData,
  multer,
  cors,
  helmet,
  rateLimit,
  crypto,
  firebaseAdmin,
  passwordResetTokens,
  emailVerifyTokens,
  hashToken,
  pruneTokenStore,
  appBaseUrl,
  ALLOWED_UPLOAD_EXT,
  upload,
  createPaypalRouter,
  TRIAL_SANDBOX_SERVICE_ID,
  provisioningRunner,
  provisioningQueue,
  provisioningTargets,
  fs,
  fsp,
  app,
  frontendDistPath,
  allowedOrigins,
  SESSION_SECRET,
  sessionStore,
  redisClient,
  loginThrottle,
  authLimiter,
  apiLimiter,
  publicFormLimiter,
  domainCheckLimiter,
  requireAuth,
  requireAdmin,
  isValidEmail,
  mysqlDatetimeUTC,
  FRAPPE_BASE_URL,
  FRAPPE_AUTH,
  frappeClient,
  buildUserPayload,
  SERVICE_ID_TO_PLAN,
  normalizeChildRow,
  computeProratedCreditKes,
  normalizeSelectedServices,
  buildWebAccountServiceRows,
  buildInvoiceServiceRows,
  fetchWebAccount,
  updateWebAccountServices,
  hasPaidSubscriptionForPlan,
  findOpenInvoice,
  computeInvoiceAmount,
  upsertPortalInvoice,
  formatSelectedServices,
  PLAN_PRICING,
  PLAN_NAME_TO_KEY,
  WEB_ACCOUNT_DOCTYPE,
  WEB_ACCOUNT_SERVICE_CHILD_DOCTYPE,
  WEB_ACCOUNT_SERVICES_FIELD,
  CHILD_SERVICE_ID_FIELD,
  CHILD_SERVICE_NAME_FIELD,
  CHILD_TIER_FIELD,
  CHILD_DOMAIN_CHOICE_FIELD,
  CHILD_STATUS_FIELD,
  SERVICE_STATUS_ACTIVE,
  SERVICE_STATUS_AWAITING,
  PORTAL_INVOICE_SERVICE_CHILD_DOCTYPE,
  PORTAL_INVOICE_SERVICES_FIELD,
  INVOICE_SERVICES_JSON_FIELD,
  INVOICE_SERVICES_COUNT_FIELD,
  asArray,
  DOMAIN_TLD_PRICES,
  normalizeDomainLabel,
  stableHash,
  hostingerAvailability,
  mergeServicesById,
  findExistingUnpaidSubscriptionInvoice,
  findLatestPaidSubscriptionInvoice,
  applyPlanAndCreateInvoice,
  assertNotAnnualBeforePlanChange,
  getCurrentBillingTerm,
  setupTrialVerification,
  expireStaleTrials,
  fetchInvoicesForUser,
  fetchSelectedServicesForUser,
  normalizeInvoiceServiceRow,
  normalizeInvoiceStatus,
  isInvoicePaidLike,
  isInvoiceDeletedLike,
  isInvoiceUnpaidLike,
  convertKesToPaypalAmount,
  reconcileServiceDeletionAgainstInvoices,
  assertOrderWithinCapacity,
  assertFleetHasHeadroom,
  _mpesaTokenCache,
  getMpesaAccessToken,
  normalizeMpesaPhone,
  mpesaMetaValue,
  suspendServicesForInvoice,
  archiver,
  userOwnsPrivateFile,
  PORTAL_UPDATE_DOCTYPE,
  logPortalUpdate,
  fetchUpdatesForUser,
  HOSTING_SERVICE_ID,
  getActiveHostingServiceForUser,
  fetchHostingDomainPurchaseRequests,
  fetchHostingMurzakSubdomains,
  fetchHostingExternalDomains,
  fetchHostingSite,
  fetchHostingFiles,
  fetchHostingDeployments,
  fetchHostingActivity,
  fetchHostingSubdomains,
  fetchHostingSupportRequests,
  recalculateHostingStorageUsage,
  getHostingStorageAllocationMb,
  ensureUserOwnsHostingService,
  createHostingActivityLog,
  findExistingHostingSiteByHost,
  ensurePendingHostingSiteForRequest,
  activateHostingSite,
  finalizeMurzakSubdomainProvisioning,
  ensureHostingSiteStorageAllocation,
  ensureSafeFileName,
  buildHostingUploadDir,
  buildHostingRelativePath,
  buildHostingAbsolutePath,
  toDisplayHostingPath,
  getWebAccountByEmail,
  PROVISIONING_JOB_DOCTYPE,
  CAPACITY_REQUEST_DOCTYPE,
  createAddonInvoice,
  getReservedRamMb,
  createOrder,
  getOrder,
  cancelOrder,
  linkInvoice,
  sumSelectedServicesMonthlyKes
};

app.use('/api/byoa', require('./routes/byoaRoutes')(routeContext));
app.use(require('./routes/authRoutes')(routeContext));
app.use(require('./routes/portalRoutes')(routeContext));
app.use(require('./routes/internalRoutes')(routeContext));
app.use(require('./routes/hostingRoutes')(routeContext));
app.use(require('./routes/billingRoutes')(routeContext));
app.use(require('./routes/ordersRoutes')(routeContext));
app.use(require('./routes/mailRoutes')(routeContext));
app.use("/api/apps/", appAddressLimiter);
app.use(require('./routes/appsRoutes')(routeContext));
app.use(require('./routes/marketplaceRoutes')(routeContext));
app.use(require('./routes/adminRoutes')(routeContext));
// Unsubscribe / feedback links in the lifecycle emails, and the staff summary.
app.use(require('./routes/lifecycleRoutes')(routeContext));

// Unmatched API routes get a JSON 404, not the SPA's index.html — a wrong URL
// in a client or webhook config should fail loudly, not parse HTML.
app.all("/api/*", (req, res) => {
  res.status(404).json({ error: "Not found." });
});

app.get("*", (req, res) => {
  res.sendFile(path.join(frontendDistPath, "index.html"));
});

// ---- Global error handler (must be last app.use) ----
// Catches anything routed via next(err) — CORS rejections, multer upload errors,
// and any handler that throws synchronously — instead of leaking a stack trace
// or defaulting to an unhandled 500. 5xx messages are kept generic.
app.use((err, req, res, next) => {
  if (res.headersSent) return next(err);
  const status = err.statusCode || err.status || 500;
  if (status >= 500) {
    console.error("UNHANDLED ROUTE ERROR:", err.stack || err.message);
  }
  res.status(status).json({
    error: status >= 500 ? "Something went wrong. Please try again." : err.message,
  });
});

// ---- Process-level safety nets ----
// An unhandled rejection is logged (often non-fatal); we keep serving.
process.on("unhandledRejection", (reason) => {
  console.error("UNHANDLED REJECTION:", reason instanceof Error ? reason.stack : reason);
});
// An uncaught exception leaves the process in an undefined state — Node's
// documented guidance is to restart. Stop accepting work and exit non-zero so
// the process manager (pm2/systemd) brings up a clean instance; force-exit if
// the graceful close hangs.
let shuttingDownFromCrash = false;
process.on("uncaughtException", (err) => {
  console.error("UNCAUGHT EXCEPTION — restarting to avoid corrupted state:", err?.stack || err);
  if (shuttingDownFromCrash) return;
  shuttingDownFromCrash = true;
  try {
    Promise.resolve(provisioningQueue.stop()).catch(() => {});
  } catch {}
  if (server) server.close(() => process.exit(1));
  setTimeout(() => process.exit(1), 5000).unref();
});

// ---- Start server ----
// Only bind the port (and start the background sweeps below, which live in
// this callback) when this file is the process entry point. Under
// `require("../server")` — which the money-path tests need in order to reach
// applyPlanAndCreateInvoice and friends — importing the module must not open
// a socket, start intervals, or connect to Redis. `node server.js` is
// unaffected: require.main === module is true there, so production boot is
// byte-for-byte the same path it was before.
const IS_ENTRYPOINT = require.main === module;
const server = IS_ENTRYPOINT
  ? app.listen(PORT, () => {
  console.log(`Server running on http://localhost:${PORT}`);
  // Provisioning dispatcher — poll | bullmq | off. No-op unless
  // PROVISIONING_RUNNER_ENABLED=true. Async start; never blocks boot.
  provisioningQueue.configure({ frappeClientFactory: frappeClient });
  provisioningQueue
    .start()
    .then((r) => {
      if (r.mode && r.mode !== "off") console.log(`[provisioning] dispatcher started: ${JSON.stringify(r)}`);
    })
    .catch((e) => console.error("[provisioning] failed to start dispatcher:", e.message));

  // Trial expiry sweep (36h). Off only if explicitly disabled. Silent when Frappe
  // isn't configured (the query just throws and is swallowed).
  if (process.env.TRIAL_EXPIRY_ENABLED !== "false") {
    const everyMs = Math.max(60000, Number(process.env.TRIAL_EXPIRY_INTERVAL_MS || 15 * 60 * 1000));
    setTimeout(() => { expireStaleTrials(); }, 30000).unref();
    setInterval(() => { expireStaleTrials(); }, everyMs).unref();
  }

  // Renewal billing sweep: creates the month-2+ subscription invoices (and,
  // opt-in, enforces the grace window). RENEWAL_ENABLED=false to disable.
  {
    const { sweepRenewals, renewalConfig } = require("./services/renewalService");
    const cfg = renewalConfig();
    if (cfg.enabled) {
      const renewalDeps = {
        frappeClient,
        PLAN_PRICING,
        PORTAL_INVOICE_SERVICES_FIELD,
        WEB_ACCOUNT_SERVICES_FIELD,
        CHILD_SERVICE_ID_FIELD,
        CHILD_SERVICE_NAME_FIELD,
        CHILD_TIER_FIELD,
        CHILD_DOMAIN_CHOICE_FIELD,
        CHILD_STATUS_FIELD,
        buildInvoiceServiceRows,
        logPortalUpdate,
      };
      const run = () => sweepRenewals(renewalDeps).catch((e) => console.warn("[renewal] sweep error:", e.message));
      setTimeout(run, 90000).unref();
      setInterval(run, cfg.intervalMs).unref();
      console.log(`[renewal] sweep scheduled every ${Math.round(cfg.intervalMs / 60000)}m (cycle ${cfg.cycleDays}d, grace ${cfg.graceDays}d, suspend=${cfg.suspendEnabled})`);
    }
  }

  // Terminal recording retention sweep (P5.4): purges off-box recordings and
  // marks Terminal Session rows purged once past their retention_tier's
  // expiry. Off by default until TERMINAL_ENABLED is on for real traffic;
  // still safe to run either way since it's a no-op with zero rows.
  if (process.env.TERMINAL_ENABLED === "true" && process.env.TERMINAL_RETENTION_SWEEP_ENABLED !== "false") {
    const { sweepExpiredRecordings } = require("./services/terminal/retentionSweep");
    const s3Client = require("./services/terminal/s3Client");
    const everyMs = Math.max(300000, Number(process.env.TERMINAL_RETENTION_SWEEP_INTERVAL_MS || 60 * 60 * 1000));
    const run = () =>
      sweepExpiredRecordings({ frappeClient, s3Client })
        .then((s) => {
          if (s.purged > 0 || s.errors > 0) {
            console.log(`[terminal-retention] sweep: checked=${s.checked} purged=${s.purged} errors=${s.errors}`);
          }
        })
        .catch((e) => console.warn("[terminal-retention] sweep error:", e.message));
    setTimeout(run, 120000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[terminal-retention] sweep scheduled every ${Math.round(everyMs / 60000)}m`);
  }

  // Abandoned checkout-order sweep: flips a Draft order to Paid if its
  // invoice was paid through a channel that never revisited the checkout
  // page (M-Pesa/PayPal webhook), and expires long-stale reservations that
  // never got an invoice at all — record hygiene, not a capacity concern
  // (reservedDraftRamMb already stops counting an expired reservation the
  // moment "now" passes it). Off only if explicitly disabled.
  if (process.env.CHECKOUT_ORDER_SWEEP_ENABLED !== "false") {
    const { reconcileDraftOrders } = require("./services/checkout/orderStore");
    const everyMs = Math.max(300000, Number(process.env.CHECKOUT_ORDER_SWEEP_INTERVAL_MS || 60 * 60 * 1000));
    const staleGraceMs = Math.max(0, Number(process.env.CHECKOUT_ORDER_STALE_GRACE_MS || 24 * 60 * 60 * 1000));
    const run = () =>
      reconcileDraftOrders({ client: frappeClient(), nowMs: Date.now(), staleGraceMs })
        .then((s) => {
          if (s.flippedPaid > 0 || s.expired > 0 || s.errors > 0) {
            console.log(`[checkout-sweep] checked=${s.checked} flippedPaid=${s.flippedPaid} expired=${s.expired} errors=${s.errors}`);
          }
        })
        .catch((e) => console.warn("[checkout-sweep] error:", e.message));
    setTimeout(run, 150000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[checkout-sweep] scheduled every ${Math.round(everyMs / 60000)}m (stale grace ${Math.round(staleGraceMs / 3600000)}h)`);
  }

  // Orphan reconciliation sweep (platform maintenance automation, Job 1):
  // surfaces live Coolify applications/services with no owning Provisioning
  // Job, writes a Platform Health Check row, and emails admins only when it
  // finds something. Read-only — never deletes. Default on: safe.
  if (process.env.ORPHAN_RECONCILE_SWEEP_ENABLED !== "false") {
    const { sweepOrphanReconciliation } = require("./services/provisioning/platformHealth");
    const everyMs = Math.max(300000, Number(process.env.ORPHAN_RECONCILE_SWEEP_INTERVAL_MS || 6 * 60 * 60 * 1000));
    const run = () =>
      sweepOrphanReconciliation(frappeClient())
        .then((r) => console.log(`[orphan-sweep] status=${r.status} ${r.summary}`))
        .catch((e) => console.warn("[orphan-sweep] error:", e.message));
    setTimeout(run, 180000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[orphan-sweep] scheduled every ${Math.round(everyMs / 3600000)}h`);
  }

  // Customer database backups: schedules the backup of any active Coolify
  // database whose job shows backup failed/skipped/pending, so a database that
  // was handed over without one (S3 not yet configured, Coolify briefly
  // unavailable) is covered without anyone remembering. Does nothing until
  // COOLIFY_DB_BACKUP_S3_UUID or _NAME is set. See provisioning/dbBackupSweep.js.
  if (process.env.COOLIFY_DB_BACKUP_SWEEP_ENABLED !== "false") {
    const { sweepDatabaseBackups } = require("./services/provisioning/dbBackupSweep");
    const everyMs = Math.max(300000, Number(process.env.COOLIFY_DB_BACKUP_SWEEP_INTERVAL_MS || 6 * 60 * 60 * 1000));
    const run = () =>
      sweepDatabaseBackups(frappeClient())
        .then((r) => {
          if (r.skippedAll) return;
          if (r.configured > 0 || r.failed > 0 || r.error) {
            console.log(`[db-backup-sweep] checked=${r.checked} scheduled=${r.configured} stillFailing=${r.failed}${r.error ? ` error=${r.error}` : ""}`);
          }
        })
        .catch((e) => console.warn("[db-backup-sweep] error:", e.message));
    setTimeout(run, 240000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[db-backup-sweep] scheduled every ${Math.round(everyMs / 3600000)}h`);
  }

  // Capacity snapshot sweep (platform maintenance automation, Job 2): writes
  // a Platform Health Check row every run so the dashboard has a trend, and
  // emails admins when reserved RAM crosses the same
  // PROVISIONING_RAM_THRESHOLD_PCT gate real orders are checked against.
  if (process.env.CAPACITY_SNAPSHOT_SWEEP_ENABLED !== "false") {
    const { sweepCapacitySnapshot } = require("./services/provisioning/platformHealth");
    const everyMs = Math.max(300000, Number(process.env.CAPACITY_SNAPSHOT_SWEEP_INTERVAL_MS || 60 * 60 * 1000));
    const run = () =>
      sweepCapacitySnapshot(frappeClient())
        .then((r) => console.log(`[capacity-sweep] status=${r.status} ${r.summary}`))
        .catch((e) => console.warn("[capacity-sweep] error:", e.message));
    setTimeout(run, 210000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[capacity-sweep] scheduled every ${Math.round(everyMs / 60000)}m`);
  }

  // Mail go-live sweep (Stalwart business mail): a provisioned mail setup goes
  // live once its DNS verifies and its webmail answers, then the hand-over email
  // goes out exactly once. MAIL_LIVE_SWEEP_MS=0 disables. See services/email/mailLiveSweep.js.
  {
    const rawMs = process.env.MAIL_LIVE_SWEEP_MS;
    const parsedMs = rawMs === undefined || rawMs === "" ? 120000 : Number(rawMs);
    if (Number.isFinite(parsedMs) && parsedMs > 0) {
      const { runMailLiveSweep } = require("./services/email/mailLiveSweep");
      const { sendMailReadyEmail } = require("./utils/mailer");
      const everyMs = Math.max(30000, parsedMs);
      let running = false;
      const run = () => {
        if (running) return;
        running = true;
        runMailLiveSweep(frappeClient(), { sendMailReadyEmail })
          .then((r) => {
            if (r.wentLive || r.errored) console.log(`[mail-live] checked=${r.checked} wentLive=${r.wentLive} stillWaiting=${r.stillWaiting} errored=${r.errored}`);
          })
          .catch((e) => console.warn("[mail-live] error:", e.message))
          .finally(() => { running = false; });
      };
      setTimeout(run, 150000).unref();
      setInterval(run, everyMs).unref();
      console.log(`[mail-live] sweep scheduled every ${Math.round(everyMs / 1000)}s`);
    }
  }

  // Welcome email for new app shops (Murzak POS). The VPS runner finishes a
  // shop by writing the job straight into Frappe, so this backend finds
  // finished shops by looking, and emails each owner once (dedupe marker lives
  // on the Checkout Order). The email never contains a password. Off only if
  // explicitly disabled. See services/apps/welcomeEmail.js.
  if (process.env.WELCOME_EMAIL_SWEEP_ENABLED !== "false") {
    const { sweepWelcomeEmails } = require("./services/apps/welcomeEmail");
    const { sendMail } = require("./utils/mailer");
    const everyMs = Math.max(60000, Number(process.env.WELCOME_EMAIL_SWEEP_INTERVAL_MS || 2 * 60 * 1000));
    const lookbackMs = Math.max(3600000, Number(process.env.WELCOME_EMAIL_LOOKBACK_HOURS || 12) * 3600000);
    const run = () =>
      sweepWelcomeEmails(frappeClient(), { sendMail, lookbackMs })
        .then((r) => {
          if (r.sent > 0 || r.failed > 0 || r.error) {
            console.log(`[welcome-email] checked=${r.checked} sent=${r.sent} failed=${r.failed} skipped=${r.skipped}${r.error ? ` error=${r.error}` : ""}`);
          }
        })
        .catch((e) => console.warn("[welcome-email] error:", e.message));
    setTimeout(run, 120000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[welcome-email] scheduled every ${Math.round(everyMs / 60000)}m (looks back ${Math.round(lookbackMs / 3600000)}h)`);
  }

  // Customer lifecycle emails. Both are OFF unless switched on, because they
  // email real people: set LIFECYCLE_NUDGE_SWEEP_ENABLED=true and/or
  // LIFECYCLE_CHECKIN_SWEEP_ENABLED=true. Set LIFECYCLE_DRY_RUN=true first to
  // log who WOULD be emailed without sending anything. Each person is emailed
  // at most once; every email has an unsubscribe link. See
  // services/lifecycle/lifecycleEmail.js and docs/runbooks/lifecycle-emails.md.
  {
    const lifecycleDry = String(process.env.LIFECYCLE_DRY_RUN || "").toLowerCase() === "true";
    const lifecycleJobs = [
      { name: "nudge", flag: "LIFECYCLE_NUDGE_SWEEP_ENABLED", fn: "sweepNudges",
        opts: () => ({
          minAgeMs: Math.max(1, Number(process.env.LIFECYCLE_NUDGE_AFTER_DAYS || 3)) * 86400000,
          maxAgeMs: Math.max(1, Number(process.env.LIFECYCLE_NUDGE_MAX_DAYS || 14)) * 86400000,
        }) },
      { name: "checkin", flag: "LIFECYCLE_CHECKIN_SWEEP_ENABLED", fn: "sweepCheckins",
        opts: () => ({
          minAgeMs: Math.max(1, Number(process.env.LIFECYCLE_CHECKIN_AFTER_DAYS || 7)) * 86400000,
          maxAgeMs: Math.max(1, Number(process.env.LIFECYCLE_CHECKIN_MAX_DAYS || 30)) * 86400000,
        }) },
    ];
    lifecycleJobs.forEach((job, i) => {
      if (String(process.env[job.flag] || "").toLowerCase() !== "true") return;
      const lifecycle = require("./services/lifecycle/lifecycleEmail");
      const { sendMail } = require("./utils/mailer");
      const everyMs = Math.max(600000, Number(process.env.LIFECYCLE_SWEEP_INTERVAL_MS || 60 * 60 * 1000));
      const announced = new Set();
      const run = () =>
        lifecycle[job.fn](frappeClient(), { sendMail, dryRun: lifecycleDry, ...job.opts() })
          .then((r) => {
            for (const w of r.would || []) {
              if (!announced.has(w)) { announced.add(w); console.log(`[lifecycle-${job.name}] DRY RUN would email: ${w}`); }
            }
            if (r.sent > 0 || r.failed > 0 || r.error) {
              console.log(`[lifecycle-${job.name}] checked=${r.checked} sent=${r.sent} failed=${r.failed} skipped=${r.skipped}${r.error ? ` error=${r.error}` : ""}`);
            }
          })
          .catch((e) => console.warn(`[lifecycle-${job.name}] error:`, e.message));
      setTimeout(run, 200000 + i * 30000).unref();
      setInterval(run, everyMs).unref();
      console.log(`[lifecycle-${job.name}] sweep scheduled every ${Math.round(everyMs / 60000)}m${lifecycleDry ? " (DRY RUN: nothing will be sent)" : ""}`);
    });
  }

  // Orders paid BY HAND in Frappe (bank transfer, cash, a staff correction): the
  // payment rails run "activate services" and so create the build job, but
  // setting an invoice to Paid in the desk does not. This finds paid app orders
  // with no job and runs the same activation, so the shop actually gets built.
  // It cannot mark anything paid. See services/apps/paidOrderReconciler.js.
  if (process.env.PAID_ORDER_RECONCILE_ENABLED !== "false") {
    const { sweepPaidAppOrders } = require("./services/apps/paidOrderReconciler");
    const everyMs = Math.max(60000, Number(process.env.PAID_ORDER_RECONCILE_INTERVAL_MS || 2 * 60 * 1000));
    const activate = ({ webAccount, invoiceDocName }) =>
      activateServicesForInvoice({
        // There is no browser session here: activation only needs the account name.
        req: { session: { webAccount } },
        invoiceDocName,
        paymentVerified: false, // may resync an already-Paid invoice, never mark one Paid
        frappeClient,
        PORTAL_INVOICE_SERVICES_FIELD,
        CHILD_SERVICE_ID_FIELD,
        WEB_ACCOUNT_SERVICES_FIELD,
        CHILD_STATUS_FIELD,
        fetchInvoicesForUser,
        fetchSelectedServicesForUser,
        buildUserPayload,
      });
    // Dry run (PAID_ORDER_RECONCILE_DRY_RUN=true) only logs what it would start.
    // Roll out with it on first and read the list: an old paid order whose job
    // was deleted in a clean-up would otherwise be rebuilt.
    const dryRun = String(process.env.PAID_ORDER_RECONCILE_DRY_RUN || "").toLowerCase() === "true";
    const announced = new Set();
    const run = () =>
      sweepPaidAppOrders(frappeClient(), { activate, dryRun })
        .then((r) => {
          for (const w of r.wouldStart) {
            if (!announced.has(w)) { announced.add(w); console.log(`[paid-order] DRY RUN would start: ${w}`); }
          }
          if (r.reconciled > 0 || r.failed > 0 || r.error) {
            console.log(`[paid-order] checked=${r.checked} started=${r.reconciled} failed=${r.failed} skipped=${r.skipped}${r.error ? ` error=${r.error}` : ""}`);
          }
        })
        .catch((e) => console.warn("[paid-order] error:", e.message));
    setTimeout(run, 150000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[paid-order] scheduled every ${Math.round(everyMs / 60000)}m${dryRun ? " (DRY RUN: nothing will be started)" : ""}`);
  }

  // M-Pesa payments the callback never applied. The callback answers Safaricom
  // before it does its work and Safaricom does not retry, so a callback that
  // failed (Frappe unreachable, activation threw) or never arrived left a paid
  // invoice Unpaid for good. This asks Daraja directly what became of recent
  // prompts and settles the ones it reports paid. See services/mpesaPendingSweep.js.
  if (
    process.env.MPESA_RECONCILE_ENABLED !== "false" &&
    process.env.MPESA_CONSUMER_KEY && process.env.MPESA_CONSUMER_SECRET &&
    process.env.MPESA_SHORTCODE && process.env.MPESA_PASSKEY
  ) {
    const { sweepPendingMpesa } = require("./services/mpesaPendingSweep");
    const { queryStkStatus } = require("./services/mpesaService");
    const everyMs = Math.max(60000, Number(process.env.MPESA_RECONCILE_INTERVAL_MS || 3 * 60 * 1000));
    const dryRun = String(process.env.MPESA_RECONCILE_DRY_RUN || "").toLowerCase() === "true";
    const activate = ({ webAccount, invoiceDocName }) =>
      activateServicesForInvoice({
        req: { session: { webAccount, user: { id: webAccount } } },
        invoiceDocName,
        // Trusted rail: Daraja itself confirmed the prompt was paid, and the
        // sweep checked the amount that prompt charged against the invoice.
        paymentVerified: true,
        frappeClient,
        PORTAL_INVOICE_SERVICES_FIELD,
        CHILD_SERVICE_ID_FIELD,
        WEB_ACCOUNT_SERVICES_FIELD,
        CHILD_STATUS_FIELD,
        fetchInvoicesForUser,
        fetchSelectedServicesForUser,
        buildUserPayload,
      });
    const announced = new Set();
    const run = () =>
      sweepPendingMpesa(frappeClient(), {
        queryStatus: (checkoutRequestID) =>
          queryStkStatus({ checkoutRequestID, getAccessToken: getMpesaAccessToken }),
        activate,
        expectedKes: (amount) => Math.ceil(effectiveChargeKes(amount)),
        dryRun,
      })
        .then((r) => {
          for (const w of r.wouldSettle) {
            if (!announced.has(w)) { announced.add(w); console.log(`[mpesa-sweep] DRY RUN would settle: ${w}`); }
          }
          if (r.settled > 0 || r.exceptions > 0 || r.failed > 0 || r.error) {
            console.log(`[mpesa-sweep] invoices=${r.checked} asked=${r.queried} settled=${r.settled} exceptions=${r.exceptions} failed=${r.failed}${r.error ? ` error=${r.error}` : ""}`);
          }
        })
        .catch((e) => console.warn("[mpesa-sweep] error:", e.message));
    setTimeout(run, 100000).unref();
    setInterval(run, everyMs).unref();
    console.log(`[mpesa-sweep] scheduled every ${Math.round(everyMs / 60000)}m${dryRun ? " (DRY RUN: nothing will be settled)" : ""}`);
  }
    })
  : null;

// ---- Developer access terminal: WS upgrade (Phase 5.2 auth + P5.3 bridge) ----
// Express middleware (incl. session parsing) does NOT run on the raw
// 'upgrade' event, so this handler manually: (1) verifies the single-use
// wsTicket minted by POST .../terminal/session, (2) manually unsigns the
// session cookie and loads the session from the SAME store express-session
// uses, (3) re-checks session.webAccount === ticket.webAccount — a stolen
// ticket alone is not sufficient without also holding the live session
// cookie. Once authenticated, this backend is a dumb byte pipe between the
// browser and the broker's /exec — it never touches Docker itself (see
// broker/README.md's capability chain). The broker independently re-verifies
// the brokerToken and re-resolves container ownership; this handler's own
// auth chain and the broker's are two separate checks, not one shared trust.
{
  const { WebSocketServer, WebSocket: BrokerWsClient } = require("ws");
  const cookieLib = require("cookie");
  const cookieSignature = require("cookie-signature");
  const { consumeWsTicket } = require("./utils/wsTicket");

  const TERMINAL_WS_PATH = "/api/portal/terminal/ws";
  const wss = new WebSocketServer({ noServer: true });

  function rejectUpgrade(socket, statusLine) {
    socket.write(`HTTP/1.1 ${statusLine}\r\nConnection: close\r\n\r\n`);
    socket.destroy();
  }

  // No bound server when this module is imported rather than executed — the
  // terminal WS upgrade has nothing to attach to.
  if (server) server.on("upgrade", (req, socket, head) => {
    let reqUrl;
    try {
      reqUrl = new URL(req.url, "http://localhost");
    } catch {
      return rejectUpgrade(socket, "400 Bad Request");
    }
    if (reqUrl.pathname !== TERMINAL_WS_PATH) return; // not ours — leave for any other upgrade handler

    if (String(process.env.TERMINAL_ENABLED || "false").toLowerCase() !== "true") {
      return rejectUpgrade(socket, "503 Service Unavailable");
    }
    if (!SESSION_SECRET) {
      console.error("TERMINAL WS ERROR: SESSION_SECRET not set.");
      return rejectUpgrade(socket, "503 Service Unavailable");
    }

    const ticket = reqUrl.searchParams.get("ticket");
    let ticketPayload;
    try {
      ticketPayload = consumeWsTicket(ticket, SESSION_SECRET);
    } catch (e) {
      console.warn("TERMINAL WS ticket rejected:", e.code || e.message);
      return rejectUpgrade(socket, "401 Unauthorized");
    }

    // Manually unsign the session cookie (mirrors what express-session's own
    // middleware does internally) and load the session from the same store.
    const cookieHeader = req.headers.cookie || "";
    const cookieName = "connect.sid"; // express-session default; not overridden in this app (see session() config).
    const raw = cookieLib.parse(cookieHeader)[cookieName];
    const sid = raw && raw.startsWith("s:") ? cookieSignature.unsign(raw.slice(2), SESSION_SECRET) : false;
    if (!sid) {
      console.warn("TERMINAL WS: no valid session cookie on upgrade request.");
      return rejectUpgrade(socket, "401 Unauthorized");
    }

    const store = sessionStore; // the SAME store express-session was configured with (Redis or MemoryStore)
    const loadSession = (cb) => {
      if (store && typeof store.get === "function") return store.get(sid, cb);
      return cb(new Error("No session store configured."));
    };

    loadSession((err, sessionData) => {
      if (err || !sessionData) {
        console.warn("TERMINAL WS: session not found or store error.", err?.message);
        return rejectUpgrade(socket, "401 Unauthorized");
      }
      const sessionWebAccount = sessionData.webAccount || sessionData.user?.id;
      if (!sessionWebAccount || sessionWebAccount !== ticketPayload.webAccount) {
        console.warn("TERMINAL WS: session/ticket web_account mismatch — refusing.");
        return rejectUpgrade(socket, "403 Forbidden");
      }

      wss.handleUpgrade(req, socket, head, (ws) => {
        // Auth chain proven end-to-end. Bridge to the broker, which holds
        // the actual Docker access — this process never does.
        const brokerBase = process.env.BROKER_URL || "";
        const brokerApiKey = process.env.BROKER_API_KEY || "";
        if (!brokerBase || !brokerApiKey || !ticketPayload.brokerToken) {
          console.error("TERMINAL WS ERROR: broker not configured (BROKER_URL/BROKER_API_KEY unset, or ticket missing brokerToken).");
          try { ws.send(JSON.stringify({ type: "error", message: "Developer access terminal isn't configured yet — contact support." })); } catch {}
          return ws.close(1011, "broker_not_configured");
        }

        // BROKER_URL is documented as an http(s) address (matches the docker-
        // compose service address style); the ws client needs ws(s)://.
        const brokerWsBase = brokerBase.replace(/\/+$/, "").replace(/^http/i, "ws");
        const brokerUrl = `${brokerWsBase}/exec?token=${encodeURIComponent(ticketPayload.brokerToken)}`;
        const brokerWs = new BrokerWsClient(brokerUrl, {
          headers: { "x-broker-key": brokerApiKey },
          handshakeTimeout: 10000,
        });

        // Bridge is only "live" once the broker side has actually opened —
        // browser messages arriving before that are dropped rather than
        // queued, since the broker's own exec-open failure (a real Docker
        // rejection) must reach the browser as an explicit error, never a
        // silently swallowed keystroke.
        let bridgeOpen = false;

        brokerWs.on("open", () => { bridgeOpen = true; });

        brokerWs.on("message", (data, isBinary) => {
          if (ws.readyState === ws.OPEN) ws.send(data, { binary: isBinary });
        });
        brokerWs.on("close", (code, reason) => {
          if (ws.readyState === ws.OPEN) ws.close(1000, reason?.toString().slice(0, 120) || "broker_closed");
        });
        brokerWs.on("error", (e) => {
          console.warn("TERMINAL WS: broker connection error:", e.message);
          if (!bridgeOpen) {
            try { ws.send(JSON.stringify({ type: "error", message: "Could not reach the developer access service. Contact support." })); } catch {}
          }
          try { ws.close(1011, "broker_error"); } catch {}
        });

        ws.on("message", (data, isBinary) => {
          if (bridgeOpen && brokerWs.readyState === brokerWs.OPEN) {
            brokerWs.send(data, { binary: isBinary });
          }
        });
        ws.on("close", () => { try { brokerWs.close(); } catch {} });
        ws.on("error", () => { try { brokerWs.close(); } catch {} });
      });
    });
  });
}

// ---- Graceful shutdown ----
function shutdown(signal) {
  console.log(`${signal} received: closing server...`);
  // Close the provisioning dispatcher (worker/queue/redis) first.
  Promise.resolve(provisioningQueue.stop()).catch(() => {});
  if (!server) return process.exit(0);
  server.close(() => {
    console.log("HTTP server closed. Exiting.");
    process.exit(0);
  });
  // Force-exit if connections linger.
  setTimeout(() => process.exit(1), 10000).unref();
}
process.on("SIGTERM", () => shutdown("SIGTERM"));
process.on("SIGINT", () => shutdown("SIGINT"));

// ---- Test surface ----
// server.js historically exported nothing, so ~3.6k lines of money logic
// (applyPlanAndCreateInvoice and the invoice helpers it composes) could not
// be reached from a test at all. Combined with the require.main guard on
// app.listen above, this makes those paths unit-testable without booting a
// listener. Route handlers still receive these through routeContext exactly
// as before — this block only re-exposes existing functions, it changes no
// behaviour.
module.exports = {
  app,
  applyPlanAndCreateInvoice,
  isSafeFrappeDocname,
  requireAdmin,
  skipInE2E,
  sumSelectedServicesMonthlyKes,
  normalizeSelectedServices,
  mergeServicesById,
  findExistingUnpaidSubscriptionInvoice,
  buildInvoiceServiceRows,
  reconcileServiceDeletionAgainstInvoices,
};
