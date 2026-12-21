"""Reading and checking a range of sitting days: what the store ends up holding."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date

from src.ask.claims import ClaimsUnavailable, ListedClaim
from src.infra.memory.mem_parliament_checks import InMemoryParliamentChecks
from src.parliament_checks.audit import Setup, sha256
from src.parliament_checks.pipeline import Outcome, Pipeline, placed
from src.parliament_checks.pacing import CHECK_REQUESTS
from src.parliament_checks.source import Speech


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def speech(speech_id, debate_id, day, text, **said):
    """A speech; `said` may name its text_en, person and language."""
    return Speech(speech_id=speech_id, debate_id=debate_id, date=day,
                  person_id=said.get("person", "1"), language=said.get("language", "en"),
                  text=text, text_en=said.get("text_en", ""),
                  report_url=f"https://www.europarl.europa.eu/doceo/{debate_id}.html",
                  speaker_names=said.get("names", ("Anna Example", "PPE")))


class Source:
    """Two sitting days: the 14th with one debate, the 15th with two."""

    def __init__(self):
        self.by_debate = {
            "D15-2": [speech("s1", "D15-2", "2026-12-15",
                             "On behalf of the PPE Group: Prices rose by 30%. Thanks.")],
            "D15-1": [speech("s2", "D15-1", "2026-12-15",
                             "Die Preise stiegen um 30 %.", text_en="Prices rose by 30%.",
                             person="2", language="de"),
                      speech("s3", "D15-1", "2026-12-15", "Thank you, Madam President.")],
            "D14-1": [speech("s4", "D14-1", "2026-12-14", "Unemployment is 6% in the EU."),
                      speech("s5", "D14-1", "2026-12-14", "   ")],
        }

    async def debates(self, since, until):
        days = {"2026-12-15": ["D15-2", "D15-1"], "2026-12-14": ["D14-1"]}
        return {d: ids for d, ids in days.items()
                if since.isoformat() <= d <= until.isoformat()}

    async def speeches(self, debate_id):
        return self.by_debate[debate_id]

    def title(self, debate_id):
        return f"Debate {debate_id}"


class Extractor:
    """The claims step, scripted per speech text."""

    def __init__(self, fail=()):
        self.read = []
        self.fail = set(fail)

    async def audit_setup(self, translated):
        return Setup(model="claims-model", model_id="", helper_model="claims-model",
                     provider="P", base_url="http://p", prices=(), code_version="v1",
                     texts={"claims_system": f"List the claims (translated: {translated})."})

    async def extract(self, text, _said_on="", _source="", translation=""):
        self.read.append((text, translation))
        if text in self.fail:
            raise ClaimsUnavailable("down")
        if text.startswith("On behalf"):
            return [ListedClaim("Prices rose by 30%.", "Prices rose by 30% in 2026.",
                                "How much did prices rise?", True)]
        if text.startswith("Die Preise"):
            return [ListedClaim("Die Preise stiegen um 30 %.", "German prices rose by 30%.",
                                "How much did German prices rise?", True,
                                quote_en="Prices rose by 30%.")]
        if text.startswith("Unemployment"):
            return [ListedClaim("Unemployment is 6% in the EU.", "EU unemployment is 6%.",
                                "What is EU unemployment?", True),
                    ListedClaim("6%", "Unemployment on Mars is 6%.", "Mars?", False)]
        return []


class Checker:
    """Every check supported, except the claims named to fail."""

    def __init__(self, fail=()):
        self.asked = []
        self.fail = set(fail)

    async def check(self, claim, said_in):
        self.asked.append((claim.claim, said_in.report_url))
        if claim.claim in self.fail:
            raise RuntimeError("the model went away")
        return Outcome(status="checked", verdict="supported", summary=f"{claim.claim}: yes",
                       answer_id=f"a-{claim.speech_id}", published=True)


def pipeline(store=None, extractor=None, checker=None, **kw):
    store = store or InMemoryParliamentChecks()
    return Pipeline(Source(), extractor or Extractor(), store,
                    Checker() if checker is None else checker, concurrency=2, **kw), store


DEC = (date(2026, 12, 1), date(2026, 12, 31))


def test_days_are_read_and_checked_newest_first():
    checker = Checker()
    p, _ = pipeline(checker=checker)
    report = run(p.run(*DEC))
    assert report.days == ["2026-12-15", "2026-12-14"]
    # The 15th's claims are all checked before the 14th's first.
    assert [c for c, _ in checker.asked][-1] == "EU unemployment is 6%."
    assert {c for c, _ in checker.asked[:2]} == {"Prices rose by 30% in 2026.",
                                                "German prices rose by 30%."}


def test_every_speech_with_words_is_read_and_kept_even_with_no_claims():
    extractor = Extractor()
    p, store = pipeline(extractor=extractor)
    report = run(p.run(*DEC))
    assert set(store.speeches) == {"s1", "s2", "s3", "s4"}     # s5 has no words
    assert store.speeches["s3"].claims == 0
    assert report.speeches_read == 4 and report.claims_listed == 4


def test_a_speech_waits_for_its_english_and_is_read_once_it_is_out():
    # How a report comes out: the words as said the day after, their English
    # three to six hours later (sittings of 14 to 17 December 2026).
    source, extractor, store = Source(), Extractor(), InMemoryParliamentChecks()
    english = source.by_debate["D15-1"][0]
    source.by_debate["D15-1"][0] = replace(english, text_en="")

    def next_run(today):
        p = Pipeline(source, extractor, store, Checker(), today=today)
        return run(p.run(*DEC))

    first = next_run(date(2026, 12, 16))
    assert first.speeches_waiting == 1 and "s2" not in store.speeches
    assert {"s1", "s3", "s4"} <= set(store.speeches)     # the others are not held up
    source.by_debate["D15-1"][0] = english
    second = next_run(date(2026, 12, 16))
    assert (second.speeches_waiting, second.speeches_read, second.checked) == (0, 1, 1)
    assert extractor.read[-1] == ("Die Preise stiegen um 30 %.", "Prices rose by 30%.")


def test_a_speech_whose_english_never_comes_is_read_without_it_after_a_week():
    source, store = Source(), InMemoryParliamentChecks()
    source.by_debate["D15-1"][0] = replace(source.by_debate["D15-1"][0], text_en="")
    for today, read in ((date(2026, 12, 21), False), (date(2026, 12, 22), True)):
        run(Pipeline(source, Extractor(), store, Checker(), today=today).run(*DEC))
        assert ("s2" in store.speeches) is read, today


def test_a_speech_in_another_language_is_read_with_its_english():
    extractor = Extractor()
    p, store = pipeline(extractor=extractor)
    run(p.run(*DEC))
    assert ("Die Preise stiegen um 30 %.", "Prices rose by 30%.") in extractor.read
    assert ("On behalf of the PPE Group: Prices rose by 30%. Thanks.", "") in extractor.read
    german = next(c for c in store.claims.values() if c.speech_id == "s2")
    english = next(c for c in store.claims.values() if c.speech_id == "s1")
    assert (german.quote, german.quote_en) == ("Die Preise stiegen um 30 %.", "Prices rose by 30%.")
    # A speech made in English: its quote is its English quote.
    assert english.quote_en == english.quote == "Prices rose by 30%."


def test_claims_outside_the_data_are_kept_and_not_checked():
    checker = Checker()
    p, store = pipeline(checker=checker)
    report = run(p.run(*DEC))
    mars = next(c for c in store.claims.values() if c.claim.startswith("Unemployment on Mars"))
    assert mars.status == "out_of_scope" and mars.verdict is None
    assert "Unemployment on Mars is 6%." not in [c for c, _ in checker.asked]
    assert report.out_of_scope == 1 and report.checked == 3


def test_a_check_keeps_its_verdict_its_page_and_the_report_it_was_asked_from():
    checker = Checker()
    p, store = pipeline(checker=checker)
    run(p.run(*DEC))
    claim = next(c for c in store.claims.values() if c.speech_id == "s1")
    assert (claim.status, claim.verdict, claim.answer_id, claim.published) == \
        ("checked", "supported", "a-s1", True)
    assert ("Prices rose by 30% in 2026.",
            "https://www.europarl.europa.eu/doceo/D15-2.html") in checker.asked


def test_a_second_run_reads_and_checks_nothing_twice():
    store = InMemoryParliamentChecks()
    run(pipeline(store=store)[0].run(*DEC))
    extractor, checker = Extractor(), Checker()
    report = run(pipeline(store=store, extractor=extractor, checker=checker)[0].run(*DEC))
    assert not extractor.read and not checker.asked
    assert report.speeches_read == 0 and report.checked == 0


def test_a_failed_check_is_kept_as_failed_and_the_others_go_on():
    checker = Checker(fail={"German prices rose by 30%."})
    p, store = pipeline(checker=checker)
    report = run(p.run(*DEC))
    german = next(c for c in store.claims.values() if c.speech_id == "s2")
    assert german.status == "failed" and "the model went away" in german.error
    assert report.failed == 1 and report.checked == 2


def test_a_speech_whose_claims_could_not_be_listed_is_read_next_time():
    store = InMemoryParliamentChecks()
    run(pipeline(store=store, extractor=Extractor(fail={"Unemployment is 6% in the EU."}))[0]
        .run(*DEC))
    assert "s4" not in store.speeches
    report = run(pipeline(store=store)[0].run(*DEC))
    assert "s4" in store.speeches and report.speeches_read == 1


def test_max_checks_bounds_a_run_and_the_rest_waits_for_the_next():
    store = InMemoryParliamentChecks()
    report = run(pipeline(store=store, max_checks=2)[0].run(*DEC))
    assert report.checked == 2 and report.days == ["2026-12-15"]
    report = run(pipeline(store=store)[0].run(*DEC))
    assert report.checked == 1


def test_claims_only_lists_them_and_checks_none():
    store = InMemoryParliamentChecks()
    p = Pipeline(Source(), Extractor(), store, None)
    report = run(p.run(*DEC))
    assert report.claims_listed == 4 and report.checked == 0
    assert {c.status for c in store.claims.values()} == {"listed", "out_of_scope"}


def test_checks_a_stopped_run_left_half_done_are_taken_up_again():
    store = InMemoryParliamentChecks()
    run(Pipeline(Source(), Extractor(), store, None).run(*DEC))
    stuck = next(c for c in store.claims.values() if c.speech_id == "s1")
    stuck.status = "checking"
    checker = Checker()
    run(pipeline(store=store, checker=checker)[0].run(*DEC))
    assert stuck.status == "checked"


def test_only_the_days_asked_for_are_read():
    extractor = Extractor()
    p, _ = pipeline(extractor=extractor)
    report = run(p.run(date(2026, 12, 14), date(2026, 12, 14)))
    assert report.days == ["2026-12-14"]
    assert [t for t, _ in extractor.read] == ["Unemployment is 6% in the EU."]


def test_a_quote_is_placed_whatever_its_spacing_quotes_or_case():
    assert placed("prices ROSE  by 30%", "Food Prices rose by 30% in 2026.")
    assert placed("it’s 6%", "It's 6% now")
    assert not placed("prices fell", "Prices rose.")
    assert not placed("", "anything")


class CountingPacer:
    """Records the requests each step asked the pacer for."""

    def __init__(self):
        self.taken = []

    async def take(self, n=1):
        self.taken.append(n)


def test_every_claims_step_and_every_check_waits_its_turn():
    pacer = CountingPacer()
    p, _ = pipeline(pacer=pacer)
    report = run(p.run(*DEC))
    # Four speeches read (one request each), three claims checked (a check's each).
    assert sorted(pacer.taken) == [1, 1, 1, 1] + [CHECK_REQUESTS] * 3
    assert report.checked == 3


def test_failed_checks_are_checked_again_only_when_asked():
    store = InMemoryParliamentChecks()
    run(pipeline(store=store, checker=Checker(fail={"German prices rose by 30%."}))[0].run(*DEC))
    checker = Checker()
    run(pipeline(store=store, checker=checker)[0].run(*DEC))
    assert not checker.asked
    run(pipeline(store=store, checker=checker, retry_failed=True)[0].run(*DEC))
    assert [c for c, _ in checker.asked] == ["German prices rose by 30%."]
    german = next(c for c in store.claims.values() if c.speech_id == "s2")
    assert german.status == "checked" and german.error == ""


def test_each_claim_keeps_its_passage_without_who_said_it_and_its_debates_subject():
    p, store = pipeline()
    run(p.run(*DEC))
    english = next(c for c in store.claims.values() if c.speech_id == "s1")
    assert english.context == "On behalf of the [\u2026] Group: Prices rose by 30%. Thanks."
    german = next(c for c in store.claims.values() if c.speech_id == "s2")
    assert german.context == "Prices rose by 30%."
    assert store.speeches["s1"].debate_title == "Debate D15-2"


def test_claims_listed_before_checks_were_blind_are_given_their_passage():
    store = InMemoryParliamentChecks()
    run(Pipeline(Source(), Extractor(), store, None).run(*DEC))
    for claim in store.claims.values():
        claim.context = ""
    for read in store.speeches.values():
        read.debate_title = ""
    given = run(Pipeline(Source(), Extractor(), store, None).refresh_context(*DEC))
    assert given == 4
    assert all(c.context for c in store.claims.values())
    assert store.speeches["s4"].debate_title == "Debate D14-1"


def setup(model="model-a", prompt="Check the claim."):
    """What the checks run with: changing the model or the prompt makes another setup."""
    return Setup(model=model, model_id="ours", helper_model=model, provider="P",
                 base_url="http://p", prices=(0.2, 0.02, 0.6), code_version="v1",
                 texts={"fact_check_system": prompt})


class RecordingChecker(Checker):
    """Checks that say what they were given and recorded, as AskChecker does."""

    def __init__(self, verdict="not_supported", fail=()):
        super().__init__(fail)
        self.verdict = verdict

    async def check(self, claim, said_in):
        self.asked.append((claim.claim, said_in.report_url))
        if claim.claim in self.fail:
            return Outcome(status="failed", error="HTTP 402: no credit left",
                           request=f"<<<{claim.claim}>>>")
        return Outcome(status="checked", verdict=self.verdict, summary="the data says no",
                       answer_id=f"b-{claim.speech_id}", published=True,
                       request=f"<<<{claim.claim}>>>",
                       records=({"args": {"claims": [{"verdict": self.verdict}]},
                                 "result": '{"recorded": 1}'},))


def test_every_check_and_claims_step_is_in_the_audit_log_with_what_ran():
    p, store = pipeline(checker=RecordingChecker(), setup=setup())
    run(p.run(*DEC))
    checks = [r for r in store.logged if r["step"] == "check"]
    assert len(checks) == 3
    row = next(r for r in checks if r["request"] == "<<<EU unemployment is 6%.>>>")
    assert (row["model"], row["provider"], row["verdict"]) == ("model-a", "P", "not_supported")
    assert row["prompts"] == {"fact_check_system": sha256("Check the claim.")}
    assert row["setup"] == setup().key and row["code_version"] == "v1"
    assert row["result"][0]["args"]["claims"][0]["verdict"] == "not_supported"
    # The claims steps too, with their model and the prompt they sent.
    steps = [r for r in store.logged if r["step"] == "claims"]
    assert {r["speech_id"] for r in steps} == {"s1", "s2", "s3", "s4"}
    assert all(r["model"] == "claims-model" for r in steps)
    # Every prompt named is kept, by its hash.
    named = {sha for r in store.logged for sha in r["prompts"].values()}
    assert named <= set(store.prompts)


def test_a_failed_claims_step_is_in_the_audit_log():
    p, store = pipeline(extractor=Extractor(fail={"Unemployment is 6% in the EU."}),
                        setup=setup())
    run(p.run(*DEC))
    failed = [r for r in store.logged if r["step"] == "claims" and r["status"] == "failed"]
    assert [r["speech_id"] for r in failed] == ["s4"]


def test_a_recheck_checks_again_what_another_setup_checked_and_says_which():
    store = InMemoryParliamentChecks()
    run(pipeline(store=store, setup=setup("model-a"))[0].run(*DEC))
    assert {c.checked_with for c in store.claims.values() if c.status == "checked"} == {
        setup("model-a").key}

    checker = RecordingChecker(verdict="not_supported")
    p, _ = pipeline(store=store, checker=checker, setup=setup("model-b"), recheck=True)
    report = run(p.run(*DEC))
    assert report.checked == report.rechecked == 3
    checked = [c for c in store.claims.values() if c.status == "checked"]
    assert {c.verdict for c in checked} == {"not_supported"}
    assert {c.checked_with for c in checked} == {setup("model-b").key}
    # Both verdicts of each claim stay in the log.
    claim_id = checked[0].id
    assert [r["model"] for r in store.logged if r.get("claim_id") == claim_id] == [
        "model-a", "model-b"]


def test_without_recheck_and_with_the_same_setup_nothing_is_checked_twice():
    store = InMemoryParliamentChecks()
    run(pipeline(store=store, setup=setup())[0].run(*DEC))
    again = RecordingChecker()
    run(pipeline(store=store, checker=again, setup=setup("model-b"))[0].run(*DEC))
    same = RecordingChecker()
    run(pipeline(store=store, checker=same, setup=setup(), recheck=True)[0].run(*DEC))
    assert not again.asked and not same.asked


def test_a_recheck_of_one_setup_checks_again_only_the_claims_that_setup_checked():
    """The checks made before the audit log are done again; another setup's stay."""
    store = InMemoryParliamentChecks()
    run(pipeline(store=store, max_checks=1)[0].run(*DEC))
    run(pipeline(store=store, setup=setup("model-a"))[0].run(*DEC))
    before = {c.claim for c in store.claims.values() if c.checked_with == ""}
    assert len(before) == 1

    checker = RecordingChecker(verdict="not_supported")
    p, _ = pipeline(store=store, checker=checker, setup=setup("model-b"), recheck_setup="")
    report = run(p.run(*DEC))
    assert {claim for claim, _ in checker.asked} == before
    assert report.checked == report.rechecked == 1
    keys = sorted(c.checked_with for c in store.claims.values() if c.status == "checked")
    assert keys == sorted([setup("model-a").key] * 2 + [setup("model-b").key])


def test_a_recheck_that_fails_keeps_the_earlier_verdict_shown():
    store = InMemoryParliamentChecks()
    run(pipeline(store=store, setup=setup("model-a"))[0].run(*DEC))
    failing = RecordingChecker(fail={"EU unemployment is 6%."})
    run(pipeline(store=store, checker=failing, setup=setup("model-b"), recheck=True)[0]
        .run(*DEC))
    claim = next(c for c in store.claims.values() if c.claim == "EU unemployment is 6%.")
    assert (claim.status, claim.verdict) == ("checked", "supported")
    assert claim.checked_with == setup("model-a").key
    assert [r["status"] for r in store.logged if r.get("claim_id") == claim.id] == [
        "checked", "failed"]


def test_a_run_stops_when_checks_keep_failing():
    """Out of credit, every check fails: the run stops instead of trying the archive."""
    failing = RecordingChecker(fail={"Prices rose by 30% in 2026.", "German prices rose by 30%.",
                                     "EU unemployment is 6%."})
    p, _ = pipeline(checker=failing, setup=setup(), stop_after=2)
    report = run(p.run(*DEC))
    assert report.failed == 2 and report.days == ["2026-12-15"]
