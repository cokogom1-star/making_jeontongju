# Downloadable taste note — December 30

Scope: A visitor who has completed all seven taste questions can download a UTF-8 text note containing their four-letter code, seven selected editorial sense labels, and the styles displayed for the same answers. The note includes the full leading tie group and says that tied display order is not a quality ranking. The result link contains only the seven validated answer tokens, even when a side-by-side comparison is open. An incomplete, repeated, unknown, or extra query returns a 400 page linking back to the questionnaire; no file is downloaded.

The implementation uses existing question options and ranking profiles. It adds no customer identity, product tags, product matching, scores/percentages, database reads or writes, provider requests, sends, purchase activation, or redirects. The download has a fixed ASCII filename and `no-store` cache policy. The link is a native anchor for keyboard and mobile use.

Official public reference: https://www.wsetglobal.com/news-insights/insight-opinion/how-to-train-your-palate/ — WSET describes systematic sensory vocabulary and keeping a flavour memory. Ourisul applies only the general idea of recording a visitor's own seven chosen labels in a plain-text file. The wording, axes, editorial style data, and ranking remain Ourisul's own; no WSET text or product claim is copied.

Local verification: `../catalog_review_venv/bin/python -m unittest -v test_taste_note test_taste_comparison test_taste_style_detail test_taste_library test_taste_sense_guide` passed 21 tests. The exact-head Chromium and disposable-PostgreSQL verifier runs require CI evidence. Independent QA must review the published head before merge. Main at development start: `bf5e68ce57eef97cf215a0dd1bf70bb0fb65fe6e`; issue #68 applies.

State: implementation pending draft PR, independent review, exact-head CI, merge, post-merge checks, and deployment verification. No live activation is requested.
