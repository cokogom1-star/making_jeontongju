# Answerless editorial style comparison

The taste library now lets a visitor select two distinct editorial styles and inspect their seven representative sense labels side by side before answering the questionnaire. The comparison reads existing style profiles only; it does not calculate fit, infer product taste, call a provider, or touch a database. Invalid, missing, duplicate, and same-style selections return a clear 400 recovery link to the library. The table has semantic headers and a keyboard-focusable horizontal scroll region for narrow screens.

Focused mock-only unit tests cover label mapping, no provider access, no answer-match claims, and invalid-query recovery. The 320 px Chromium verifier covers keyboard form submission, comparison, same-style recovery, and width. Local unit tests and syntax checks passed. Exact-head CI with disposable PostgreSQL and Chromium remains required before promotion. No live sale or provider send was exercised.
