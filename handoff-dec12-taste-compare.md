# Taste explorer two-style comparison

After answering the existing seven questions, a visitor can choose any two distinct editorial styles from the 28 existing archetypes and submit a GET form. The result places the visitor's selected label beside each style's representative label for all seven senses. Exact label equality is marked “내 답과 같음”; it is not a score or product claim. The initial page remains question-first, and a completed questionnaire offers the two leading ranked styles as select defaults without automatically running the comparison. Ranking and tie presentation do not change.

The comparison accepts `style_a` and `style_b` only with one valid answer for every question. It rejects missing, repeated, unknown, or identical style choices. A valid set of answers is retained in the recovery link for style-choice errors, so a visitor can correct the comparison without answering again. The form uses native labeled selects and button; the result is a captioned table with row and column headers inside a keyboard-focusable horizontal scroll region at 320 px. No JavaScript, DB, provider call, profile storage, or purchase action is added.

`python -m unittest -v test_taste_comparison` covers question-first behavior, explicit comparison, all seven label mappings, exact matches, validation, answer-preserving recovery, no catalog access, and response caching. CI runs this dedicated module. `verify_admin_browser.py` additionally checks the 320 px questionnaire, comparison submission, seven table rows, internal horizontal keyboard scroll, and absence of document overflow before the existing synthetic browser rehearsal. It still requires disposable PostgreSQL for the remainder of that verifier. No disposable PostgreSQL URL or Chromium run was available locally; CI must pass on the exact PR head. No live product or shop evidence is inferred from the editorial archetypes.

A public reference for selecting flavor directions is the [Johnnie Walker UK flavor page](https://www.johnniewalker.com/en-gb/whisky-cocktails/profile-flavour). It offers selection of up to two flavors; this is only interaction context. It is not affiliated with this repository and supplies no product facts here.

The first PR CI run (49043218692) exposed an existing integration-test extraction
boundary: `test_taste_explorer_unified_editorial_ranking_without_provider_access`
cut the taste result at the first `</section>`. The new comparison is a nested
section, so that substring no longer included the original product disclaimer
and empty-product text. The assertion now scopes from the result landmark to
`</main>`, retaining every original assertion while covering the complete
rendered result. This corrects the test extraction only; no app behavior was
changed. The next PR CI run (49043706074) passed the full PostgreSQL verifier
but stopped in Chromium at the taste table's immediate `scrollLeft > 0`
assertion after an ArrowRight key. The browser check now waits up to five
seconds for native keyboard scroll to occur without writing scroll position by
script. It also exercises same-style 400 recovery, retained answers, and a
corrected comparison at 320 px. Exact-head CI must rerun before promotion.
