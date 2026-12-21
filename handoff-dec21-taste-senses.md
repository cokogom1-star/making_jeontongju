# Taste sense guide handoff — 2026-12-21

Branch: `feature/taste-sense-guide-dec21`, based on the latest local main-equivalent tree `a5fc8770c6aaaaa37920f89ea0ed66ab2bb129ae`.

Adds `/taste-senses` as a standalone, question-adjacent way to learn the seven senses and their 21 choices. It renders the existing `TASTE_QUESTIONS` labels and explanations without a second source of taste facts. Each sense links to its corresponding questionnaire fieldset; visitors can also start from the first question. The explorer remains question-first. The guide has no scoring, style recommendation, product attribute, purchase action, provider call, or persistence. Its language makes clear that the choices do not describe actual product flavor or measured fit.

Official public interaction reference: Johnnie Walker's [Find Your Flavour](https://www.johnniewalker.com/en-us/whisky-cocktails/profile-flavour) asks visitors to select flavor interests and permits skipping. We used only the idea of optional vocabulary exploration before selection. We did not copy its flow, text, imagery, or product claims.

Focused verification: `../catalog_review_venv/bin/python -m unittest -q test_taste_sense_guide test_taste_library test_taste_style_detail test_taste_comparison` (13 tests passed), plus `git diff --check`. CI explicitly includes the new test module. The full `verify_system.py` and browser verifier require the disposable PostgreSQL URL/Chromium environment and must pass on the exact PR revision. Independent QA should check the guide at desktop and 320px, keyboard links to all seven questions, and the questionnaire's unchanged first view. This is implementation only until independent review, current CI, merge, and deployment are separately complete.
