# Optional drink-category filter in the editorial style library

Visitors can now choose whisky, beer, wine, or traditional liquor in `/taste-styles`, alone or together with the existing sense filter. The default remains all 28 styles and the questionnaire at `/taste-explorer` remains question-first. An unmatched combination has a recovery message and the existing reset link. Unknown, repeated, or unrelated query parameters return 400. The filter reads the existing editorial style profiles only; it does not create product taste tags, fit scores, orders, or provider requests.

Reference: https://www.totalwine.com/spirits/c/c0030 — the official public catalogue exposes a category facet and a clear-all action. Ourisul applies that browsing pattern to a small editorial style library with a single optional drink-category select alongside its existing sense select, without copying commerce copy or implying availability.

Focused provider-free tests cover defaults, each category, combined sense filters, empty results, invalid parameters, and unchanged question-first diagnosis. Local `python -m unittest -q test_taste_library.py test_taste_style_detail.py test_taste_comparison.py` passed (12 tests). Independent browser/QA review and exact-head CI with disposable PostgreSQL remain required before merge. No real order, sale, or external provider request was made.
