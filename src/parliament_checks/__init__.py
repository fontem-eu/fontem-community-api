"""What is said in the European Parliament, fact-checked (owner, 2026-12-17).

A sitting's speeches come from fontem-api, newest day first. Each speech goes
through the two steps of checking a text (src/ask/claims.py): its claims are
listed, quoted as said and in the Parliament's English, and each claim within
Dargle's data is asked as a fact check, by the same service and model as one
asked from the search bar. The answer is kept as an answer page, published
through the same question check, and the claim keeps its verdict, so a debate
page can mark the words checked and a politician's page can count them.

The checks are Dargle's own: they run under one account of their own
(`FACT_CHECKER_ID`), not under any person's, and its answers stay out of the
public answers list (they are found from the debates).

- `source`: the speeches, from fontem-api's public endpoints.
- `store`: what was read and what each claim got (Postgres; in memory for tests).
- `verdicts`: one verdict per claim, and the three colours a page shows.
- `pipeline`: reading and checking, a day at a time, newest first.
- `checker`: one claim, checked by the ask service.

Run as a job: python -m src.jobs.check_parliament (templates/parliament-checks-cronjob.yaml).
"""

#: The account the checks are kept under. Made by migration 048 with no
#: password and an address that cannot receive mail, so nobody signs in as it.
FACT_CHECKER_ID = "6f1e2a4c-9b7d-4e21-8c3a-fac7c4ec0001"
FACT_CHECKER_EMAIL = "fact-checker@dargle.invalid"
FACT_CHECKER_NAME = "Dargle fact checker"
