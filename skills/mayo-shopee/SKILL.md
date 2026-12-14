---
name: mayo-shopee
description: "WHEN the user asks Mayo to find, compare, or pick products on Shopee, or to make a Shopee Affiliate link (custom link) — load this skill FIRST. It covers the affiliator flow end-to-end (shopee.co.id search -> pick the best by many criteria -> affiliate.shopee.co.id custom link, or the offers page directly), the multi-criteria product pick, and the hard rules (read + make affiliate links allowed; checkout/buy, spam, and false claims forbidden). Safe-scrape via browser_safe_collect / the scraper extension, DOM already rendered only."
hint: "Load this skill first (skill_view mayo-shopee) when the user asks about Shopee products or Shopee Affiliate links; browse via mayo-browser tools; never checkout or buy without the user's explicit order."
version: 0.1.1
author: "Mayo"
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [Shopee, Affiliate, Shopping, Browser, Mining]
    related_skills: [mayo-browser, mayo-mining]
---

# mayo-shopee — Shopee affiliate flow

## What this skill is

Shopee Affiliate, general flow — not a rigid script per product.
Two entry points, same outcome (an affiliate link that carries
the user's affiliate ID, so a purchase through it is recorded as theirs):

- **Path A — search first, then a custom link.** Search for the
  product on `shopee.co.id` → pick the BEST by many criteria (§2) →
  copy the product link → `affiliate.shopee.co.id` → menu
  **"Link Khusus (Custom Link)"** / "Tautan Khusus" → paste the link
  → fill in the Tag → **"Buat Link"** / "Dapatkan Tautan" → copy the
  resulting affiliate link.
- **Path B — straight from the affiliate dashboard.**
  `affiliate.shopee.co.id` → menu **"Penawaran"** / "Rekomendasi
  Produk" → pick a product from the offers list → **"Bagikan &
  Dapatkan Komisi"** → copy its link.

(The quoted menu labels are the Indonesian UI text as shown on the
dashboard — match them verbatim, do not translate them when
searching the page.)

Sources (researched 2026-12-03, before any live test):
`accesstrade.co.id/blogs/social-media/cara-share-link-shopee-affiliate-di-whatsapp`
(dashboard custom-link steps + Tag/Sub-ID rules + spam note),
`mojokbisnis.com/cara-daftar-shopee-affiliates-program/`
(registration + custom-link steps),
`ginee.com/id/insights/share-link-shopee/` (dashboard + custom link),
`wigatos.com/12078-cara-custom-link-shopee-affiliate/` (custom-link steps).
The live dashboard is the authority when a label differs — read the
page first, never guess a menu name from this skill.

## 1. Before you start — login check (read first, never log in)

- Open `affiliate.shopee.co.id` and read what it shows. If the
  dashboard loads (account name / menu visible), the user is logged in.
- If it shows a login form / redirects to a login wall: STOP and
  report "Shopee Affiliate needs the user's login" (⏸️). NEVER type a
  password, NEVER try credentials, NEVER work around it. The same
  applies to `shopee.co.id` if search itself demands login.
- `shopee.co.id` search/product pages normally read fine logged-out;
  only the affiliate dashboard needs the logged-in affiliate account.

## 2. Picking the BEST product — many criteria, never one

A pick must weigh ALL of these, and the answer must name the
numbers it actually read (not "looks good"):

1. **Terjual** (sold count) — how many units sold; higher = proven demand.
2. **Rating** — stars AND number of reviews (a 5.0 from 3 reviews
   is weaker than a 4.8 from 2,000).
3. **Kualitas konten/gambar** — clear product photos, complete
   description, real photos in reviews vs stock-only images.
4. **Variasi** — variants (colour/size/model) the buyer actually wants.
5. **Harga** — vs similar products on the same search page; cheapest
   is not best, overpriced is not best.
6. **Toko** — prefer Shopee Mall / Star+ / Star Seller; a brand-new
   shop with no reviews is a warning sign, not a pick.
7. **Label Komisi XTRA** — extra commission from the shop; a plus,
   never the only reason.

Compare at least 3 candidates on the same search page before
picking. If the search page shows no sold/rating data (e.g. a
logged-out or bot-limited view), say so — do not invent numbers,
do not pick on looks alone.

## 3. Making the custom link (Path A, dashboard)

1. Copy the product URL from `shopee.co.id` (canonical product
   link, `shopee.co.id/product/<shop>/<item>` form or the short
   `shp.ee` / `id.shp.ee` link the page offers — use what the page
   shows, do not rewrite it by hand).
2. Open `affiliate.shopee.co.id` → menu **"Link Khusus (Custom
   Link)"**. (Live tab in the user's Chrome, 2026-12-03: the menu URL is
   `/offer/custom_link` — read the menu, do not hardcode the path.)
3. Paste the product link into the link field.
4. Fill **Tag ke 1** (Sub ID) as a tracker, e.g. the product or the
   channel it will be shared on. Tag rules: letters + numbers only,
   no spaces, no underscore.
5. Click **"Buat Link"** / "Dapatkan Tautan". Copy the affiliate
   link that appears.
6. **Verify the link was made:** the dashboard shows the generated
   link (and usually lists it in the link history). Report the full
   generated link + the product URL it came from + the Tag used.
   A turn that ends with "link created" but no link text shown is
   NOT done.

## 4. The offers page (Path B)

Dashboard → **"Penawaran"** / "Rekomendasi Produk" → browse the
offer list (it shows commission per product) → pick with the same
§2 criteria (the list shows less detail than a product page — open
the product page to check rating/sold before committing) →
**"Bagikan & Dapatkan Komisi"** → copy the link. Report the product,
its commission as shown, and the link.

## 5. Hard rules (violation = failed task)

| Allowed | FORBIDDEN |
|---|---|
| Read/search/compare products on `shopee.co.id` | Checkout / buy anything without the user's explicit order per case |
| Make a custom affiliate link (Path A) or an offer link (Path B) | Pay, enter payment details, use a saved address/card |
| Share a made affiliate link where the user asked (one place, named) | Spam: mass-sharing links (>30 shares/day in social/groups is flagged as spam per Shopee guidance quoted by ACCESSTRADE) or posting the same link repeatedly |
| Save a made link + product choice as a mining batch / memory claim (read action) | False claims: commission %, price, discount, or "best seller" numbers not shown on the page |
| Safe-scrape product cards already rendered (see §6) | Log in as the user, type any password, or bypass a login wall |

Before any write action (making a link counts as one): say which
rule allows it. Making a link is allowed; buying is not — the two
are different actions and must never be blurred.

## 6. Safe-scrape Shopee (collect, don't fetch)

- Product cards: collect ONLY from the DOM already rendered in the
  managed tab — `browser_safe_collect` (MCP v1.3.4+, Shopee harvest)
  or the scraper extension V2.16.0+ (`parseShopeeDom`). No direct
  HTTP fetch of Shopee pages, no synthetic JS, no navigate-to-extract.
- Wait selector after `browser_open` on a Shopee search page:
  a product link, `a[href*="/product/"]` (provisional until the
  a live DOM probe confirms it; if it matches 0,
  re-read the page and report the real card markup instead of guessing).
- Each collected item carries: product name, price (Rp, as shown),
  sold count, rating + review count, shop name (+ Mall/Star badge
  when shown), product URL, image URL, `provenance: "live-dom"`,
  page URL, collected_at.
- Mining: `mining_collect` platform `shopee`, action `read` for
  collected cards; action `create_link` for a made affiliate link
  (allowed); `checkout` / `buy` are DENIED deterministically in
  `platform_rules.py` — the pipeline refuses them before writing
  anything. Shopee is a `BROWSER_PLATFORMS` member: a batch with
  0 live-dom items carries a `collection_warning`.

## 7. Browsing Shopee (via mayo-browser)

- Load `mayo-browser` first; browse ONLY via the ambient MCP tools
  on the ONE managed tab (CDP 127.0.0.1:9222). Same ladder, same
  budgets (max 3 identical attempts, max 10 scrolls/page without new
  evidence), same tab hygiene (`browser_done()` at the end).
- Shopee search is a heavy React page: `browser_open` → `browser_wait`
  (product-link selector above) → `browser_read` / `browser_safe_collect`.
  Scroll to load more cards; prices/sold counts render per card.
- Shopee may show a captcha / "unusual traffic" wall: try one
  physical-input rung, then STOP at rung 6 and report it. Never
  solve a captcha, never loop.
- **Live finding (verified 4×):** CDP navigation (`browser_open`) to
  `shopee.co.id` or `affiliate.shopee.co.id` is ALWAYS redirected to
  `shopee.co.id/verify/captcha` (`scene=crawler_item`) — in old and new
  tabs alike. The user's own dashboard tab is logged in and captcha-free,
  but that tab belongs to the user and must never be used by the agent.
  So when this wall appears: report it, do not loop, do not solve the
  captcha. Fallback
  honestly: compare from search-index snippets (name the source +
  "re-verify on the product page"), and record the canonical product
  URL when you find it — without a product URL, a custom link cannot
  be made even if the dashboard is reachable.
- Language: Shopee Indonesia is Bahasa Indonesia; match menu text
  as shown, not as translated.

## On/off per module

- Disable this skill and Mayo falls back to plain browsing + mining
  behaviour (the mining `platform_rules` for `shopee` still enforce
  the checkout/buy ban deterministically — that ban is not
  skill-dependent).
- `browser_safe_collect` Shopee harvest is MCP server version 1.3.4;
  the extension parser is V2.16.0. On older versions Shopee
  safe-collect returns 0 items honestly (generic harvest finds no
  post links) — report that, do not fake items.
