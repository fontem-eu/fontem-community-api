"""The speeches to check, from fontem-api's public Parliament endpoints.

GET /debates lists the plenary's debates newest first, and
GET /debates/{id}/speeches what was said in one, in order, without the
chair's announcements; both page by 50 at most. A speech comes with the
words as said (`text`, in `language`) and, when that was not English, the
Parliament's English (`text_en`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import httpx

#: fontem-api's page size for these endpoints (parliament.py `Limit`).
PAGE = 50


@dataclass(frozen=True)
class Speech:  # pylint: disable=too-many-instance-attributes
    """One speech, as the checks need it."""

    speech_id: str
    debate_id: str
    date: str
    person_id: str | None
    language: str
    text: str
    text_en: str
    report_url: str

    @classmethod
    def from_api(cls, debate_id: str, row: dict) -> "Speech":
        speaker = row.get("speaker") or {}
        return cls(speech_id=str(row["speech_id"]), debate_id=debate_id,
                   date=str(row.get("date") or ""),
                   person_id=str(speaker["person_id"]) if speaker.get("person_id") else None,
                   language=str(row.get("language") or ""), text=str(row.get("text") or ""),
                   text_en=str(row.get("text_en") or ""),
                   report_url=str(row.get("report_url") or ""))


class SpeechSource:
    """Reads debates and speeches from fontem-api (its address without /api)."""

    def __init__(self, api_url: str, client: httpx.AsyncClient) -> None:
        self._api = api_url.rstrip("/")
        self._client = client

    async def _get(self, path: str, **params) -> dict:
        response = await self._client.get(f"{self._api}{path}", params=params)
        response.raise_for_status()
        return response.json()

    async def debates(self, since: date, until: date) -> dict[str, list[str]]:
        """The debates held from `since` to `until`, by day, the newest day
        first; within a day in the order the endpoint gives them."""
        days: dict[str, list[str]] = {}
        offset = 0
        while True:
            rows = (await self._get("/debates", limit=PAGE, offset=offset)).get("results") or []
            for row in rows:
                day = str(row.get("date") or "")
                if since.isoformat() <= day <= until.isoformat():
                    days.setdefault(day, []).append(str(row["debate_id"]))
            if len(rows) < PAGE or str(rows[-1].get("date") or "") < since.isoformat():
                break
            offset += PAGE
        return dict(sorted(days.items(), reverse=True))

    async def speeches(self, debate_id: str) -> list[Speech]:
        """Everything said in one debate, in order."""
        out: list[Speech] = []
        offset = 0
        while True:
            page = await self._get(f"/debates/{debate_id}/speeches", limit=PAGE, offset=offset)
            out += [Speech.from_api(debate_id, row) for row in page.get("results") or []]
            if not page.get("has_more"):
                return out
            offset += PAGE
