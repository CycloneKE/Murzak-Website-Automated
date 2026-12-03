// routes/lifecycleRoutes.js
//
// The links inside the lifecycle emails (services/lifecycle/lifecycleEmail.js):
//
//   GET  /api/lifecycle/unsubscribe   shows a confirm button (a link scanner that
//   POST /api/lifecycle/unsubscribe   opens the URL must not unsubscribe anyone)
//   GET  /api/lifecycle/feedback      shows the chosen rating and a comment box
//   POST /api/lifecycle/feedback      saves them
//   GET  /api/admin/lifecycle/feedback  staff summary of ratings and comments
//
// The public ones are authorised by a signed token in the link, not by a login.
// They answer with small self-contained HTML pages, so no frontend build is
// needed. Every value echoed into a page is escaped.

const express = require("express");
const lifecycle = require("../services/lifecycle/lifecycleEmail");

module.exports = function (ctx) {
  const {
    frappeClient,
    requireAdmin,
    requireAuth
  } = ctx;

  const router = express.Router();

  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function page(res, status, title, bodyHtml) {
    res.status(status);
    res.set("Cache-Control", "no-store");
    res.set("X-Robots-Tag", "noindex");
    res.type("html").send(`<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>${esc(title)}</title>
<style>body{font-family:Arial,Helvetica,sans-serif;background:#f4f6f9;color:#1b2430;margin:0;padding:24px}
.card{max-width:480px;margin:40px auto;background:#fff;border-radius:10px;padding:28px;box-shadow:0 1px 4px rgba(0,0,0,.08)}
h1{font-size:20px;margin:0 0 12px}p{line-height:1.55}
button{background:#0a66c2;color:#fff;border:0;border-radius:6px;padding:10px 18px;font-size:15px;cursor:pointer}
textarea{width:100%;box-sizing:border-box;min-height:110px;padding:10px;font:inherit;border:1px solid #c8d0db;border-radius:6px}
.muted{color:#5b6676;font-size:13px}</style></head><body><div class="card">${bodyHtml}</div></body></html>`);
  }

  const bad = (res) =>
    page(res, 400, "Link not valid", `<h1>This link is not valid</h1><p>It may be incomplete or out of date. If you need help, reply to the email we sent you.</p>`);

  // Values may arrive in the query (links, and the one-click POST that mail
  // clients send) or in a form body.
  const pick = (req, name) => String((req.query && req.query[name]) ?? (req.body && req.body[name]) ?? "");

  // ---------------------------------------------------------------- unsubscribe

  function unsubscribeParams(req) {
    const email = pick(req, "e").trim().toLowerCase().slice(0, 254);
    const token = pick(req, "t");
    if (!email || !lifecycle.verifyToken("unsub", email, token)) return null;
    return { email, token };
  }

  router.get("/api/lifecycle/unsubscribe", (req, res) => {
    const p = unsubscribeParams(req);
    if (!p) return bad(res);
    return page(res, 200, "Unsubscribe", `<h1>Unsubscribe</h1>
<p>Stop emails like this to <strong>${esc(p.email)}</strong>?</p>
<p class="muted">You will still get messages about your orders, invoices and account security.</p>
<form method="post" action="/api/lifecycle/unsubscribe">
<input type="hidden" name="e" value="${esc(p.email)}"><input type="hidden" name="t" value="${esc(p.token)}">
<button type="submit">Yes, unsubscribe me</button></form>`);
  });

  router.post("/api/lifecycle/unsubscribe", async (req, res) => {
    const p = unsubscribeParams(req);
    if (!p) return bad(res);
    try {
      await lifecycle.recordOptOut(frappeClient(), p.email);
      return page(res, 200, "Unsubscribed", `<h1>You are unsubscribed</h1>
<p><strong>${esc(p.email)}</strong> will not get these emails again.</p>
<p class="muted">You will still get messages about your orders, invoices and account security.</p>`);
    } catch (e) {
      console.error("LIFECYCLE UNSUBSCRIBE ERROR:", e.response?.data || e.message);
      return page(res, 500, "Try again", `<h1>Something went wrong</h1><p>We could not save that just now. Please try again in a few minutes, or reply to the email and we will do it for you.</p>`);
    }
  });

  // ------------------------------------------------------------------- feedback

  function feedbackParams(req) {
    const order = pick(req, "o").trim().slice(0, 140);
    const rating = Math.round(Number(pick(req, "r")));
    const token = pick(req, "t");
    if (!order || !(rating >= 1 && rating <= 5) || !lifecycle.verifyToken("fb", order, token)) return null;
    return { order, rating, token };
  }

  router.get("/api/lifecycle/feedback", (req, res) => {
    const p = feedbackParams(req);
    if (!p) return bad(res);
    return page(res, 200, "Your feedback", `<h1>Thank you. You chose ${p.rating} out of 5</h1>
<p>Anything you would like to add? What works, what slows you down, what is missing. This is optional.</p>
<form method="post" action="/api/lifecycle/feedback">
<input type="hidden" name="o" value="${esc(p.order)}"><input type="hidden" name="r" value="${p.rating}"><input type="hidden" name="t" value="${esc(p.token)}">
<textarea name="comment" maxlength="${lifecycle.MAX_COMMENT_CHARS}" placeholder="Your thoughts (optional)"></textarea>
<p><button type="submit">Send</button></p></form>`);
  });

  router.post("/api/lifecycle/feedback", async (req, res) => {
    const p = feedbackParams(req);
    if (!p) return bad(res);
    try {
      const r = await lifecycle.recordFeedback(frappeClient(), p.order, p.rating, req.body && req.body.comment);
      if (!r.ok) return bad(res);
      return page(res, 200, "Thank you", `<h1>Thank you</h1><p>We have your feedback and a real person will read it. It helps us decide what to improve next.</p>`);
    } catch (e) {
      console.error("LIFECYCLE FEEDBACK ERROR:", e.response?.data || e.message);
      return page(res, 500, "Try again", `<h1>Something went wrong</h1><p>We could not save that just now. Please try again in a few minutes, or simply reply to the email we sent.</p>`);
    }
  });

  // ---------------------------------------------------------------------- admin

  router.get("/api/admin/lifecycle/feedback", requireAuth, requireAdmin, async (req, res) => {
    try {
      const summary = await lifecycle.feedbackSummary(frappeClient());
      return res.json({ ok: true, data: summary });
    } catch (e) {
      console.error("LIFECYCLE SUMMARY ERROR:", e.response?.data || e.message);
      return res.status(500).json({ error: "Could not load lifecycle feedback." });
    }
  });

  return router;
};
