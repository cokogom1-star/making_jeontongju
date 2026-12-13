# Saved channel order lookup

The private `/admin/orders/channels` inbox now has an exact lookup for a saved
Cafe24 or Coupang order ID. An administrator chooses the channel and enters the
full ID. The result shows the stored first status, most recently observed
status, and up to three recent saved status changes using the same read-only
snapshot as the paginated inbox. This makes an older saved order accessible
without paging through every newer record. Identical IDs in different channels
remain separate; synthetic notices are excluded. A missing result means only
that this application's saved inbox has no matching row, not that the provider
has no such order.

The lookup accepts exactly one channel and one 1–80 character allowlisted ID.
It rejects cursors, duplicate fields, unknown fields, and malformed values on
lookup requests. SQL parameters carry both values. Authentication, no-store
and no-referrer headers, no provider calls, and database recovery remain as
for the existing inbox. The page does not reconcile provider state, fulfill an
order, or contact a customer.

`verify_system.py` adds disposable-PostgreSQL integration coverage for an old
saved order, channel identity collision, saved status history, no-match result,
authentication, malformed and duplicate requests, database recovery, and
unchanged notice rows after reads. Its global transport guard blocks outbound
HTTP. The code compiled, passed `git diff --check`, and a mocked Flask route
smoke checked successful lookup, invalid combination, and authentication.
The isolated PostgreSQL verifier could not run here without
`VERIFY_DATABASE_URL`; exact PR-head CI is required before promotion.

Follow-up: the route now calls `saved_orders(cursor)` for ordinary pagination,
preserving compatibility with the existing database-failure injection test,
and calls `saved_orders(exact=...)` only for a submitted lookup. The Chromium
verifier now exercises keyboard submission on a 320px viewport, older saved
orders, same-ID channel separation, history labels, no-match text, horizontal
table scrolling and database recovery. Local `py_compile` and `git diff
--check` passed. The local environment has neither `VERIFY_DATABASE_URL` nor
the Python application dependencies (`requests` was the first missing import),
so the PostgreSQL and Chromium checks still require CI on the final head.
The existing pagination keyboard checks now focus the scrollable region before
tabbing to the pagination link, because the new search form precedes that
region in document tab order.

The provider model keeps order ID as an explicit identity: Cafe24 documents
`GET /api/v2/admin/orders/{order_id}` and Coupang documents its single PO
query by `orderId`. This feature intentionally queries only saved local data:

- https://developers.cafe24.com/docs/en/api/admin/?version=2023-03-01
- https://developers.coupang.com/en/api/shipments/single-po-query-using-orderid
