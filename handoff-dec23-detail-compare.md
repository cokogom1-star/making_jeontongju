# Style-detail comparison handoff — 2026-12-23

Branch: `feature/taste-detail-compare-dec23`, based on main-equivalent tree `29310be6685d36804b7e19a80e29391e6d62bbdd`.

On each editorial style detail, visitors can choose another existing style and compare all seven representative sense labels. The current style is fixed as the first selection; it is omitted from the second selector. Submission uses the existing comparison route and its invalid/same-style 400 recovery. The detail's existing answer/result return link remains intact. The form stores nothing, calls no provider, and makes no product taste or personal-fit claim.

File ownership: `app.py` style detail route and `test_taste_style_detail.py` only, plus this handoff. The test module was already enumerated in CI. Development A owns channel and system-verifier files.

Official public reference: [Whisky.com flavour classification](https://www.whisky.com/flavour/classification-of-the-flavour.html) separates aroma, flavour and finish terms to help visitors describe and compare whiskies. We apply only the broad idea of comparison from a style already being read, using Ourisul's existing seven-sense editorial vocabulary; we do not copy text or attribute those labels to products.

Local focused verification: `../catalog_review_venv/bin/python -m unittest -q test_taste_style_detail test_taste_comparison test_taste_library test_taste_sense_guide` (14 passed), and `git diff --check`. Independent QA should verify the detail form with keyboard and at 320px, comparison result, same-style/error recovery, and return to an existing questionnaire result. Exact-head CI, independent review, merge, main verification, deployment, and public activation remain separate gates. No production credentials, real provider calls, orders, or sales were used.
