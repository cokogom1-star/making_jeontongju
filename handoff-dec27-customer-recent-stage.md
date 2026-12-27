# Recent fictional order stages (2026-12-27)

The customer rehearsal now links to `/order-rehearsal/recent`. A browser can
review the saved current stage for up to eight session-owned synthetic order IDs
on one page, then open an individual receipt. The page preserves recent-first
order, explains that stages are fictional and read at page-open time, and offers
a refresh link. Empty history, a missing saved state, and a failed database read
have distinct guidance; failures retain a same-page retry link. A separate
browser session has no access to the IDs.

The new read uses one read-only, eight-row-limited query in the configured
rehearsal database. It neither creates tables nor contacts carriers, payment,
sales, providers, or Slack. The existing rehearsal and synthetic-test gates
still control access; `STORE_LIVE=true` disables this route.

[Shopify's official account guidance](https://help.shopify.com/en/manual/customers/customer-accounts/customize-customer-accounts)
describes an Orders list and a separate status page per order. We apply only
that list-to-detail navigation idea to session-owned fictional records, without
copying design or claiming a real account, purchase, shipment, or live tracking.

Verification: `verify_system.py` adds disposable PostgreSQL cases for empty,
ordered, missing, isolated, capped and error flows. `verify_admin_browser.py`
adds a 320px keyboard route through the overview and checks ledger rows are
unchanged. Exact-head CI and independent QA are required before promotion.
