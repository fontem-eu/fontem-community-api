"""Tests for the public data-story search endpoint (GET /data-stories/search)."""
import asyncio
from datetime import datetime, timezone

from src.domain.report import Report, ReportTranslation
from tests.conftest import _stable_uuid, make_headers, seed_user


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _dt(y, m, d):
    return datetime(y, m, d, tzinfo=timezone.utc)


def _seed(services):
    _run(seed_user(services["user_repo"], "u1"))
    rr = services["report_repo"]
    uid = _stable_uuid("u1")  # created_by uses the derived stable id
    reports = [
        Report(id="r-open", title="Apple orchard subsidies",
               abstract="EU money for fruit", visibility="public_open",
               created_by=uid, created_at=_dt(2023, 5, 1)),
        Report(id="r-auth", title="Apple deals for members",
               abstract="", visibility="public_auth",
               created_by=uid, created_at=_dt(2023, 5, 1)),
        Report(id="r-priv", title="Apple secret dossier",
               abstract="", visibility="private",
               created_by=uid, created_at=_dt(2023, 5, 1)),
        Report(id="r-banana", title="Banana harvest report",
               abstract="nothing here", visibility="public_open",
               created_by=uid, created_at=_dt(2023, 5, 1)),
        Report(id="r-abstract", title="Fruit market overview",
               abstract="deep dive into Apple pricing", visibility="public_open",
               created_by=uid, created_at=_dt(2020, 1, 1)),
    ]
    for r in reports:
        _run(rr.create(r))


def _titles(body):
    return {d["title"] for d in body}


class TestDataStorySearch:
    def test_anonymous_sees_only_public_open_matches(self, client, services):
        _seed(services)
        body = client.get("/data-stories/search?q=apple").json()
        t = _titles(body)
        assert "Apple orchard subsidies" in t
        assert "Fruit market overview" in t          # matched via abstract
        assert "Apple deals for members" not in t     # public_auth hidden from anon
        assert "Apple secret dossier" not in t        # private never
        assert "Banana harvest report" not in t       # non-match

    def test_authenticated_also_sees_public_auth(self, client, services):
        _seed(services)
        body = client.get("/data-stories/search?q=apple",
                          headers=make_headers("u1")).json()
        t = _titles(body)
        assert "Apple deals for members" in t
        assert "Apple orchard subsidies" in t
        assert "Apple secret dossier" not in t        # private still hidden

    def test_abstract_is_searched(self, client, services):
        _seed(services)
        body = client.get("/data-stories/search?q=pricing").json()
        assert _titles(body) == {"Fruit market overview"}

    def test_date_from_filters_by_created_at(self, client, services):
        _seed(services)
        # the abstract match is from 2020; a 2022 lower bound drops it
        body = client.get("/data-stories/search?q=apple&date_from=2022-01-01").json()
        t = _titles(body)
        assert "Apple orchard subsidies" in t
        assert "Fruit market overview" not in t

    def test_private_never_leaks_even_to_author_via_search(self, client, services):
        _seed(services)
        # the public search feed is not a personal listing — even the author
        # doesn't get their private story back from it
        body = client.get("/data-stories/search?q=secret",
                          headers=make_headers("u1")).json()
        assert _titles(body) == set()

    def test_like_wildcards_are_escaped(self, client, services):
        _seed(services)
        # a bare % must not match every story
        body = client.get("/data-stories/search?q=%25").json()  # %25 == '%'
        assert body == []

    def test_words_match_in_any_order_across_title_and_abstract(self, client, services):
        _seed(services)
        # "fruit" is in the abstract, "orchard" in the title, in the other order
        body = client.get("/data-stories/search?q=fruit%20orchard").json()
        assert _titles(body) == {"Apple orchard subsidies"}
        # every word has to be there somewhere
        assert client.get("/data-stories/search?q=apple%20banana").json() == []

    def test_stories_with_every_word_in_the_title_come_first(self, client, services):
        _seed(services)
        # Newer than "Apple orchard subsidies" (2023), but the words are only
        # in its abstract: it comes second.
        _run(services["report_repo"].create(Report(
            id="r-new", title="Weekly roundup", abstract="orchard subsidies and apple prices",
            visibility="public_open", created_by=_stable_uuid("u1"), created_at=_dt(2024, 1, 1),
            updated_at=_dt(2024, 1, 1))))
        body = client.get("/data-stories/search?q=apple%20orchard").json()
        assert [d["title"] for d in body] == ["Apple orchard subsidies", "Weekly roundup"]

    def test_a_blank_query_matches_nothing(self, client, services):
        _seed(services)
        assert client.get("/data-stories/search?q=%20%20").json() == []

    def test_empty_query_rejected(self, client, services):
        _seed(services)
        assert client.get("/data-stories/search?q=").status_code == 422

    def test_impossible_date_is_rejected_not_a_500(self, client, services):
        r"""A digit-shaped non-date must be a 422, never a server error.

        The query params were validated with r"^\d{4}-\d{2}-\d{2}$", which
        checks the shape and not the value, so "0000-00-00" passed, reached
        datetime.strptime in ReportService._day_start and raised ValueError
        — surfacing as 500 Internal Server Error. Found by the Schemathesis
        fuzz run against the DAST environment, on both /data-stories/search
        and /reports/search (one handler, two prefixes).
        """
        _seed(services)
        for param in ("date_from", "date_to"):
            for bad in ("0000-00-00", "2023-13-01", "2023-02-30", "9999-99-99"):
                r = client.get(f"/data-stories/search?q=apple&{param}={bad}")
                assert r.status_code == 422, (
                    f"{param}={bad} returned {r.status_code}, expected 422"
                )

    def test_real_dates_still_work(self, client, services):
        """The fix must not narrow what was already accepted."""
        _seed(services)
        for good in ("2022-01-01", "0001-01-01", "2024-02-29"):
            r = client.get(f"/data-stories/search?q=apple&date_from={good}")
            assert r.status_code == 200, f"date_from={good} -> {r.status_code}"


class TestStoriesInEveryLanguage:
    """A story is found in each language it is written in, and scored on the
    scale the graph API scores on."""

    @staticmethod
    def _crime(services):
        _seed(services)
        rr = services["report_repo"]
        _run(rr.create(Report(
            id="r-crime", title="Where rape is reported", abstract="Police records by region",
            visibility="public_open", created_by=_stable_uuid("u1"), language="en",
            created_at=_dt(2024, 1, 1))))
        _run(rr.upsert_translation(ReportTranslation(
            report_id="r-crime", lang="pt", title="Onde as violações são registadas",
            abstract="Registos policiais por região")))
        _run(rr.set_story_tags("r-crime", ["violent-crime"]))

    def test_a_translated_title_finds_the_story(self, client, services):
        self._crime(services)
        for query in ("violações", "violacao", "Violação"):
            body = client.get("/data-stories/search", params={"q": query, "lang": "pt"}).json()
            assert [d["id"] for d in body] == ["r-crime"]
            assert body[0]["title"] == "Onde as violações são registadas"

    def test_words_are_not_mixed_between_languages(self, client, services):
        self._crime(services)
        assert client.get("/data-stories/search?q=violações reported").json() == []

    def test_a_tag_finds_the_story(self, client, services):
        self._crime(services)
        body = client.get("/data-stories/search?q=violent crime").json()
        assert [(d["id"], d["tags"]) for d in body] == [("r-crime", ["violent-crime"])]

    def test_a_title_outscores_a_summary(self, client, services):
        self._crime(services)
        title = client.get("/data-stories/search?q=rape").json()[0]["score"]
        summary = client.get("/data-stories/search?q=police").json()[0]["score"]
        assert title > summary > 0
