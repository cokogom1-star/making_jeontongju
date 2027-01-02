# Style-name search handoff — 2027-01-02

Branch: `feature/taste-style-name-search-jan2`, based on main `9b9d362efa18d260a3ab7d5699f40594283f4539`.

Scope before implementation: `/taste-styles` will let visitors search existing editorial style names and combine that query with the existing sense, second-sense, and drink-category filters. `app.py` taste library and library-to-detail return context, `test_taste_library.py`, and the taste-library block of `verify_admin_browser.py` are owned by development B. Development A owns order/admin-browser sections; independent QA owns final review.

Acceptance: blank search keeps all styles; Korean substring and Latin case-insensitive searches find known names only; selected filters survive a detail/return round trip; no match shows a reset path; repeated, unknown, or overlong query parameters recover with a 400/reset page; the native form works by keyboard at 320px. The comparison form remains independent. No product tags, recommendation scores, provider calls, database changes, orders, sends, or activation.

Implementation: `q` searches existing editorial names only, with trimming and case-insensitive Latin matching. It composes with the existing filters and is carried into detail/return links. Input is bounded to 80 characters and escaped in HTML; invalid parameters have a 400/reset path. The comparison form stays separate.

Official public reference: [BJCP 2021 Beer Style Guidelines](https://styles.bjcp.org/bjcp-2021-beer) presents a named-style directory with a search field. We applied the discoverability idea to our own small, cross-category editorial list using a server-rendered name search. We did not copy its taxonomy, descriptions, wording, design, or scoring.

Local checks: 25 focused taste tests, Python compilation, and `git diff --check` passed. The 320px Chromium scenario was added to `verify_admin_browser.py` for CI. Independent QA and exact-head CI are required before merge. No production credential or provider was used. Merge, main verification, deployment, and public activation are separate gates.
