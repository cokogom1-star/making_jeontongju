# Filtered style detail return — December 29

Scope: A visitor can open a style detail from a filtered `/taste-styles` list and return to the same `sense`, `sense2`, and `category` intersection. The three tokens are generated from validated editorial options and revalidated on detail. A malformed, repeated, same-axis, or mixed filter context returns a 400 recovery page linking to the whole style list; no caller-provided redirect URL is accepted. Existing questionnaire detail links and results remain unchanged. The default list uses explicit empty filter tokens in its detail link so its return goes to all 28 styles.

Implementation: only the taste-library link, detail context, focused tests, and the 320px browser verifier section changed. No product claims, catalogue fetches, provider calls, purchases, messages, or database writes were added.

Reference: https://www.whisky.com/flavour/classification-of-the-flavour.html — Whisky.com presents flavour as separable aroma, flavour, and finish dimensions. We retained Ourisul's own seven-axis editorial vocabulary and native filters, adding navigation continuity without copying wording or product scoring.

Local verification: `python -m unittest test_taste_library test_taste_style_detail -v` passed 13 methods; Python compilation and `git diff --check` passed. The local environment has no Playwright or `VERIFY_DATABASE_URL`; the modified Chromium verifier and full disposable-PostgreSQL system verifier need current-head CI evidence. Independent QA must review the published head before merge. Do not infer production readiness from focused tests. GitHub main at development start: `ff4308969d5d9c61d200e8dc71dc21ac25a67a3f` (PR #87 merged, includes #86). Issue #68 policy applies.

State: implementation pending draft PR, independent review, exact-head CI, merge, post-merge checks, and deployment verification. No live activation is requested.
