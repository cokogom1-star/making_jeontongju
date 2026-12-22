# Saved channel notices without recorded delivery (2026-12-21)

The private channel inbox now offers `?pending=1` to show saved Cafe24/Coupang
notices whose `delivered_at` is null. This means there is no recorded successful
Slack notice delivery; it does not prove the notice was not received or say
anything about payment, fulfillment, or the provider's current order state.
The view reads the existing notice table only. It never retries delivery or
contacts Slack or an order provider.

The delivery-record filter can be combined with `source` and the saved status
change filter. The bounded SQL page applies all filters before selecting rows.
Page cursors bind all selected filters, including pending, and older cursors
remain valid in their original unfiltered views. Invalid/repeated parameters
and mixing an exact saved-order lookup with filters return 400. Empty results
and database recovery preserve the selected scope.

Official public reference: Shopify's [Filtering orders](https://help.shopify.com/en/manual/fulfillment/managing-orders/viewing-orders/filtering-orders)
documents combining filters in an admin order list. This implementation uses
Ourisul's persisted internal notice-delivery timestamp, not Shopify or channel
order statuses.

`verify_system.py` has a disposable-PostgreSQL integration case covering
delivery timestamps, combined filters, pagination, invalid addresses, and a
retryable database failure. Python compilation and `git diff --check` passed
locally. CI's disposable PostgreSQL verifier and independent browser/QA review
remain required before merge. No production database, provider, or real order
was used for this change.
