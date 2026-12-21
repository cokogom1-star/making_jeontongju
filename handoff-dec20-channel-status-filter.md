# Saved channel status-change filter (2026-12-20)

The administrator inbox supports `?changed=1`, optionally combined with a saved
channel `source`. This lists orders with at least two distinct statuses in their
persisted event history. It does not query providers or claim their current
status. Pagination binds the chosen source and change filter to its cursor.
Empty results explain the saved-history scope; an unavailable event ledger
returns a retryable 503 instead of a misleading empty list.

The full-history predicate is applied before the bounded page is selected,
while each visible row still loads only its three newest events. Exact order
lookup remains separate. Older three-field cursors continue to work in the
unfiltered view; changed-mode cursors cannot be reused with other filters.

Reference: Shopify's official [Filtering orders](https://help.shopify.com/en/manual/fulfillment/managing-orders/viewing-orders/filtering-orders)
documents combining order-list filters. Our filter uses only saved status
observations, unlike Shopify's current order status filters; no wording or
design was copied.

Local checks: Python compilation, Jinja page rendering, cursor round-trip,
and `git diff --check` passed. The PostgreSQL integration and Chromium checks
require the disposable verification database/CI; no provider or live order was
contacted. Independent QA and exact-head CI are required before merge.
