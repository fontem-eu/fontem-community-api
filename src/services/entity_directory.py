"""Does this entity exist, and what is it called? Asked of fontem-api.

A discussion is started on an id the browser sends, so before one is stored
the id is checked against the graph: no thread can be opened on a company
that is not there. The name the graph gives is kept on the thread, so a list
of discussions from all over the site (the moderation queue, the home feed)
can say what each is about without asking the graph again.
"""
from __future__ import annotations

import os
from urllib.parse import quote

import httpx

from src.services.exceptions import StoreUnavailable
from src.services.query_executor import DEFAULT_BASE_URL

#: Where each kind of entity is read, and the field that names it. A company
#: or authority id the graph does not know still answers 200, with no name:
#: a missing name is the "not found" there.
ROUTES = {
    "company": ("/companies/{}", "company_name"),
    "authority": ("/authorities/{}", "authority_name"),
    "lobbyist": ("/lobbyists/{}", "name"),
    "contract": ("/contracts/{}", "title"),
    "grant": ("/cohesion-grants/{}", "title"),
}

TIMEOUT_S = 10.0


class EntityDirectory:
    def __init__(self, base_url: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._base = (base_url or os.environ.get("GMR_API_INTERNAL", DEFAULT_BASE_URL)).rstrip("/")
        self._transport = transport

    async def label(self, entity_type: str, entity_id: str) -> str | None:
        """The entity's name, or None when the graph has no such entity.

        Raises StoreUnavailable when the graph cannot be asked: refusing a
        real company's discussion because fontem-api restarted would tell
        the author their company does not exist.
        """
        path, field = ROUTES[entity_type]
        url = self._base + path.format(quote(entity_id, safe=""))
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                response = await client.get(url)
        except httpx.HTTPError as exc:
            raise StoreUnavailable("the data service could not be reached; try again") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise StoreUnavailable(f"the data service answered {response.status_code}; try again")
        try:
            name = response.json().get(field)
        except (ValueError, AttributeError):
            return None
        if not name:
            return None
        return str(name).strip() or None
