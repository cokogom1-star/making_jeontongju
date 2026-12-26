# Saved channel notices ready for an internal retry (2026-12-26)

The administrator's private channel inbox now has a read-only “현재 재시도 대상”
filter. It includes saved Cafe24/Coupang notices with no recorded successful
delivery, a due `next_attempt_at`, and no active lease. This is the same
eligibility predicate used by the channel notice worker, but the page never
claims a notice, sends Slack, or contacts a provider. The view is independent
of the existing “no delivery success recorded” filter and can be combined
with channel and saved-status-change filters. Results remain 25 per page.

The first page captures a database time used on later cursor pages so a retry
deadline passing during navigation alone does not add rows to the later page.
Worker updates can still change saved eligibility between requests. A cursor
cannot be reused under different filters. Invalid parameters return 400; a
database failure offers a private 503 retry link retaining filters. Empty
results and the limits of stored delivery evidence are explained on the page.

The disposable PostgreSQL verifier checks due, deferred, leased, expired
lease, and delivered records, pagination, cursor binding, errors, and unchanged
notice rows. It runs with synthetic external adapters and cannot prove actual
Slack receipt. Exact-head CI and independent QA are required before merge.

Reference: [Slack rate limits](https://docs.slack.dev/apis/web-api/rate-limits/)
documents a `Retry-After` interval for HTTP 429 responses, including incoming
webhooks. Our view reads the existing scheduled timestamp derived from internal
retry handling; it does not imitate Slack's interface or claim a guaranteed
delivery time.
