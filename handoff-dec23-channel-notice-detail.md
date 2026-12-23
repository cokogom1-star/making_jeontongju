# Saved channel notification detail (2026-12-23)

An admin can open a saved Cafe24/Coupang order's notification detail from the
channel inbox or an exact-order lookup. The private, read-only page shows the
recorded success timestamp, bounded stored attempt count, and (while no success
is recorded) the saved next-attempt and internal lease timestamps. It does not
trigger a retry, contact Slack or a provider, or display provider payloads,
errors, credentials, or webhook details.

The values come from one exact `(source, order_id)` notice row. Missing rows
return 404, invalid or repeated parameters return 400, and database failures
return a safe 503 page with the exact retry link. A saved success timestamp
does not prove external receipt, and a missing one does not prove nonreceipt.
The timing fields describe internal scheduling rather than a guaranteed send.

The PostgreSQL verifier covers authorization, source isolation, links, both
delivery states, invalid/missing/error cases, and a read-only database snapshot.
The 320px browser verifier covers keyboard access and the page layout.
Local compilation and diff checks passed. Disposable PostgreSQL CI and
independent QA on the exact PR head remain separate merge gates.

No production database, provider request, Slack send, real order, payment,
or fulfillment action was used.
