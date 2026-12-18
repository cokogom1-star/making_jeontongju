# Channel inbox row history links

Scope: In the private channel inbox, link each saved order ID directly to the existing observation-history page for that row's source and order ID. This applies to the full list, source-filtered pages, and exact lookup. Orders without observations still open the history empty state.

Acceptance: Same order IDs in Cafe24 and Coupang lead to separate histories. Links remain keyboard reachable and visible at 320px. History access stays protected and read-only; no provider request is introduced. Existing recovery, pagination, and bounded history remain intact.

Verification: Template-render smoke check for both sources, Python compilation, and `git diff --check` passed locally. The disposable PostgreSQL and Chromium suites run in GitHub CI; no local verification database is configured. Independent QA review of the implementation commit b71044e passed, with CI execution still pending. The [Shopify Help Center order-details guide](https://help.shopify.com/en/manual/fulfillment/managing-orders/managing-order-details) describes opening an order from its list to view details and timeline; this is a navigation precedent only. This feature uses Ourisul's persisted observation route and no product-provider API.
