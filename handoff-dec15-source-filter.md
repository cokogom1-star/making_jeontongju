# December 15 source filter handoff

Branch: feat/channel-inbox-source-filter-dec15
Base: a81f562a6d3aaa6cc68fadbfd6edc91bb90739d2 (verified main snapshot)

The admin saved-channel inbox now offers All, Cafe24, and Coupang links. A
source-only request filters the stored notice query before its bounded page,
preserves the source in next-page and retry links, and rejects a cursor whose
last row belongs to a different source. Exact source + order ID lookup and
historical order detail retain their existing behavior. The view uses saved
records only and does not claim current provider status.

Review focus: query parameter combinations, stable pagination with tied
created_at timestamps, exact lookup regression, HTML escaping, and DB error
retry. Integration coverage was added in verify_system.py. Browser check
proposal was sent to the parent for verify_admin_browser.py.

Local checks: Python compile, git diff --check, and Jinja template rendering
passed. The full verifier requires VERIFY_DATABASE_URL pointing to a
disposable PostgreSQL database and could not run because no such DSN is
available locally. Independent QA and CI must run the full verifier on this
revision before promotion.

Product pattern reference: Shopify Help Center, Filtering orders:
https://help.shopify.com/en/manual/fulfillment/managing-orders/viewing-orders/filtering-orders
