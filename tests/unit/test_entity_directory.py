"""Asking fontem-api whether an entity exists, and what it is called."""
from __future__ import annotations

# pylint: disable=missing-function-docstring

import httpx
import pytest

from src.services.entity_directory import EntityDirectory
from src.services.exceptions import StoreUnavailable


def _directory(handler) -> EntityDirectory:
    return EntityDirectory(base_url="http://graph.invalid", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("entity_type, path, body, label", [
    ("company", "/companies/g1", {"company_name": "Siemens AG"}, "Siemens AG"),
    ("authority", "/authorities/g1", {"authority_name": "Commune de Migennes"},
     "Commune de Migennes"),
    ("lobbyist", "/lobbyists/g1", {"name": "ASPERTIC"}, "ASPERTIC"),
    ("contract", "/contracts/g1", {"title": "Aménagement du port"}, "Aménagement du port"),
    ("grant", "/cohesion-grants/g1", {"title": "Air quality"}, "Air quality"),
])
async def test_each_kind_is_read_where_it_lives(entity_type, path, body, label):
    asked = []

    def handler(request):
        asked.append(request.url.path)
        return httpx.Response(200, json=body)

    assert await _directory(handler).label(entity_type, "g1") == label
    assert asked == [path]


async def test_an_id_is_escaped_into_the_path():
    asked = []

    def handler(request):
        asked.append(request.url.raw_path)
        return httpx.Response(200, json={"title": "x"})

    await _directory(handler).label("contract", "../admin?x=1")
    assert asked == [b"/contracts/..%2Fadmin%3Fx%3D1"]


async def test_an_unknown_company_answers_200_with_no_name():
    # fontem-api's /companies/{id} answers every id; a missing name is the
    # only sign the graph has no such company.
    directory = _directory(lambda r: httpx.Response(200, json={"company_name": None}))
    assert await directory.label("company", "nobody") is None


async def test_a_404_is_no_such_entity():
    directory = _directory(lambda r: httpx.Response(404, json={"detail": "not found"}))
    assert await directory.label("contract", "x") is None


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(502, text="bad gateway"),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused", request=r)),
])
async def test_a_graph_that_cannot_answer_is_unavailable_not_missing(handler):
    with pytest.raises(StoreUnavailable):
        await _directory(handler).label("company", "g1")
