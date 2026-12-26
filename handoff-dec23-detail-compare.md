# Style-detail comparison handoff — 2026-12-23

Branch: `feature/taste-detail-compare-dec23`, based on main-equivalent tree `29310be6685d36804b7e19a80e29391e6d62bbdd`.

On each editorial style detail, visitors can choose another existing style and compare all seven representative sense labels. The current style is fixed as the first selection; it is omitted from the second selector. Submission uses the existing comparison route and its invalid/same-style 400 recovery. The detail's existing answer/result return link remains intact. The form stores nothing, calls no provider, and makes no product taste or personal-fit claim.

File ownership: `app.py` style detail route, `test_taste_style_detail.py`, and the taste-detail section of `verify_admin_browser.py`, plus this handoff. The test module and browser verifier were already enumerated in CI. Development A owns channel and system-verifier files; its browser changes are in a separate later section.

Official public reference: [Whisky.com flavour classification](https://www.whisky.com/flavour/classification-of-the-flavour.html) separates aroma, flavour and finish terms to help visitors describe and compare whiskies. We apply only the broad idea of comparison from a style already being read, using Ourisul's existing seven-sense editorial vocabulary; we do not copy text or attribute those labels to products.

Local focused verification: `../catalog_review_venv/bin/python -m unittest -q test_taste_style_detail test_taste_comparison test_taste_library test_taste_sense_guide` (14 passed), `py_compile` for the browser verifier, and `git diff --check`. The CI browser script now checks the 320px detail selector with Tab and arrow keys, submission, seven-row result, page width, and return navigation. Local Playwright is unavailable, so rendered-browser verification depends on exact-head CI and independent QA. Merge, main verification, deployment, and public activation remain separate gates. No production credentials, real provider calls, orders, or sales were used.
