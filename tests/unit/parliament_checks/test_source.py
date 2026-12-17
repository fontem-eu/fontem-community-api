"""The speeches to check, read from fontem-api's Parliament endpoints."""
# pylint: disable=missing-function-docstring
from __future__ import annotations

import asyncio
from datetime import date

import httpx

from src.parliament_checks.source import PAGE, Speech, SpeechSource


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def debate(n, day):
    return {"debate_id": f"D{n}", "date": day, "title": f"debate {n}", "speeches": 3}


#: fontem-api's /debates, newest first, more than a page of them.
DEBATES = ([debate(i, "2026-12-15") for i in range(30)]
           + [debate(100 + i, "2026-12-14") for i in range(30)]
           + [debate(200 + i, "2026-11-26") for i in range(30)])


def api(requests):
    def reply(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params["limit"])
        assert limit <= PAGE
        if request.url.path == "/debates":
            return httpx.Response(200, json={"total": len(DEBATES),
                                             "results": DEBATES[offset:offset + limit]})
        speeches = [{"speech_id": f"S{i}", "date": "2026-12-15", "language": "de",
                     "text": f"Rede {i}", "text_en": f"Speech {i}", "report_url": "https://r",
                     "speaker": {"person_id": str(i), "name": "N", "group": "PPE",
                                 "party": None}} for i in range(60)]
        speeches.append({"speech_id": "S-anon", "date": "2026-12-15", "language": "en",
                         "text": "words", "text_en": None, "speaker": None})
        page = speeches[offset:offset + limit]
        return httpx.Response(200, json={"has_more": offset + limit < len(speeches),
                                         "results": page})
    return reply


def test_the_debates_of_the_days_asked_for_come_by_day_newest_first():
    seen = []
    with_client = httpx.AsyncClient(transport=httpx.MockTransport(api(seen)))
    days = run(SpeechSource("http://fontem-api/", with_client).debates(
        date(2026, 12, 1), date(2026, 12, 31)))
    assert list(days) == ["2026-12-15", "2026-12-14"]
    assert days["2026-12-15"][0] == "D0" and len(days["2026-12-14"]) == 30
    # It stops paging once it has passed the first day asked for.
    assert [u.params["offset"] for u in seen] == ["0", "50"]


def test_a_debates_speeches_are_read_to_the_end_with_speaker_and_english():
    seen = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(api(seen)))
    speeches = run(SpeechSource("http://fontem-api", client).speeches("D0"))
    assert len(speeches) == 61 and seen[0].path == "/debates/D0/speeches"
    first, last = speeches[0], speeches[-1]
    assert (first.person_id, first.text, first.text_en, first.debate_id) == \
        ("0", "Rede 0", "Speech 0", "D0")
    assert first.speaker_names == ("N", "PPE")
    named = Speech.from_api("D0", {"speech_id": "x", "speaker": {"person_id": "1", "name": "Anna Example"}})
    assert named.speaker_names == ("Anna Example", "Example")
    assert (last.person_id, last.text_en, last.report_url) == (None, "", "")


def test_a_debates_title_is_kept_from_the_list():
    client = httpx.AsyncClient(transport=httpx.MockTransport(api([])))
    source = SpeechSource("http://fontem-api/", client)
    run(source.debates(date(2026, 12, 14), date(2026, 12, 15)))
    assert source.title("D101") == "debate 101" and source.title("nope") == ""
