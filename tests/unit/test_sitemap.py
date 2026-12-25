"""Tests for /sitemap*.xml endpoints.

Pins the contract that crawlers rely on:
  * `/sitemap.xml` is a sitemapindex referencing the per-shard files.
  * `/sitemap-core.xml` lists the static public routes.
  * `/sitemap-stories.xml` lists every `public_*` data story.
  * All three return XML with the correct root element and the
    canonical URL from ``CANONICAL_URL`` baked into absolute `<loc>`s.
"""
# pylint: disable=unused-argument
# ── `services` and `monkeypatch` are pulled in for fixture side-effects
#    (test client wiring, env var scrubbing) but aren't read in the
#    test body.
from __future__ import annotations

import asyncio
import importlib
import os
import xml.etree.ElementTree as ET

from src.api.routers import sitemap as sitemap_mod
from tests.conftest import make_headers, seed_user


NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _seed(services, user_id="user-1"):
    _run(seed_user(services["user_repo"], user_id, trust_level="contributor"))


class TestSitemap:
    def test_sitemap_index_lists_shards(self, client, services):
        resp = client.get("/sitemap.xml")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/xml")
        root = ET.fromstring(resp.text)
        assert root.tag.endswith("sitemapindex")
        locs = [el.text for el in root.findall(".//sm:sitemap/sm:loc", NS)]
        assert any(u.endswith("/sitemap-core.xml") for u in locs)
        assert any(u.endswith("/sitemap-stories.xml") for u in locs)

    def test_sitemap_core_lists_static_routes(self, client, services):
        resp = client.get("/sitemap-core.xml")
        assert resp.status_code == 200
        root = ET.fromstring(resp.text)
        assert root.tag.endswith("urlset")
        locs = [el.text for el in root.findall(".//sm:url/sm:loc", NS)]
        # Spot-check a few required entries
        assert any(u.endswith("/") for u in locs)
        # /feed is a redirect to /; a sitemap lists final URLs only.
        assert not any(u.endswith("/feed") for u in locs)
        assert not any(u.endswith("/development") for u in locs)  # → /communications
        assert any(u.endswith("/communications") for u in locs)
        assert any(u.endswith("/catalogue") for u in locs)
        assert any(u.endswith("/search") for u in locs)
        assert any(u.endswith("/countries") for u in locs)
        # Reached through /countries, which links only those with data.
        assert not any("/country/" in u for u in locs)
        assert any(u.endswith("/privacy") for u in locs)
        assert any(u.endswith("/data-quality") for u in locs)
        # Login, admin, my-reports MUST NOT appear in the sitemap — those
        # are either per-user or unindexable by policy.
        assert not any(u.endswith("/login") for u in locs)
        assert not any(u.endswith("/admin") for u in locs)
        assert not any(u.endswith("/my-reports") for u in locs)

    def test_sitemap_stories_includes_only_public_stories(self, client, services):
        _seed(services)
        h = make_headers("user-1")

        # 1 private, 1 public_open, 1 public_auth — only the last two
        # should show up.
        private_resp = client.post("/data-stories", json={"title": "private"}, headers=h)
        assert private_resp.status_code == 201
        priv_id = private_resp.json()["id"]

        public_resp = client.post("/data-stories", json={"title": "public"}, headers=h)
        pub_id = public_resp.json()["id"]
        client.put(f"/data-stories/{pub_id}", json={"visibility": "public_open"}, headers=h)

        mixed_resp = client.post("/data-stories", json={"title": "authed"}, headers=h)
        mid = mixed_resp.json()["id"]
        client.put(f"/data-stories/{mid}", json={"visibility": "public_auth"}, headers=h)

        resp = client.get("/sitemap-stories.xml")
        assert resp.status_code == 200
        root = ET.fromstring(resp.text)
        locs = [el.text for el in root.findall(".//sm:url/sm:loc", NS)]

        # Anonymous sitemap view — public_open only. public_auth is
        # excluded because the contents are restricted to signed-in
        # users; indexing its URL publicly would leak metadata.
        # (This is the existing list_public behaviour we're reusing.)
        # Path emitted as /stories/<id> — the new frontend route.
        assert any(u.endswith(f"/stories/{pub_id}") for u in locs)
        assert not any(u.endswith(f"/stories/{priv_id}") for u in locs)

    def test_absolute_urls_use_canonical_origin(self, client, services, monkeypatch):
        # Override the canonical origin per request; the router reads
        # os.environ at import time, so we reload the module after
        # setting the env var.
        os.environ["CANONICAL_URL"] = "https://test.fontem.eu"
        importlib.reload(sitemap_mod)

        # Re-mount the router so the client sees the reloaded instance.
        # Simplest: just verify the rendered text starts with the
        # configured host.
        resp = client.get("/sitemap-core.xml")
        assert "https://test.fontem.eu/" in resp.text
        # Restore for downstream tests
        os.environ.pop("CANONICAL_URL", None)
        importlib.reload(sitemap_mod)

    def test_sitemaps_are_anonymously_accessible(self, client, services):
        # Crawlers hit these without auth; must not 401.
        for path in ("/sitemap.xml", "/sitemap-core.xml", "/sitemap-stories.xml"):
            resp = client.get(path)
            assert resp.status_code == 200, path

    # ── entity shards ────────────────────────────────────────────────
    #
    # One shard per country, not one global file. A global "top N"
    # buries the small member states: everything Maltese sits below the
    # German tail, so Malta would publish nothing at all.

    def test_index_lists_a_company_shard_for_every_country(self, client, services):
        resp = client.get("/sitemap.xml")
        locs = [el.text for el in ET.fromstring(resp.text).findall(".//sm:sitemap/sm:loc", NS)]
        for code in sitemap_mod.ENTITY_COUNTRIES:
            assert any(u.endswith(f"/sitemap-companies-{code}.xml") for u in locs), code

    def test_small_member_states_get_their_own_shard(self, client, services):
        """The point of sharding per country — none of these survive a
        global cut."""
        body = client.get("/sitemap.xml").text
        for code in ("MLT", "CYP", "LUX", "EST", "LIE"):
            assert f"/sitemap-companies-{code}.xml" in body, code

    def test_entity_country_codes_are_alpha_3(self, client, services):
        """Alpha-2 is the drift fixed at source in fontem-api #405; a
        two-letter code here would match nothing in the graph."""
        assert sitemap_mod.ENTITY_COUNTRIES
        assert all(len(c) == 3 and c.isupper() for c in sitemap_mod.ENTITY_COUNTRIES)

    def test_index_lists_an_authority_shard_for_every_country(self, client, services):
        """Held out until /authority/:authority_id rendered a real page —
        the SPA catch-all used to answer 200 with a not-found view, so
        these would have been ~16,000 soft-404s. The page exists now."""
        body = client.get("/sitemap.xml").text
        for code in sitemap_mod.ENTITY_COUNTRIES:
            assert f"/sitemap-authorities-{code}.xml" in body, code

    def test_both_entity_families_are_advertised_per_country(self, client, services):
        """Companies and authorities, each sharded per country so a small
        member state is not buried under a larger one's tail."""
        body = client.get("/sitemap.xml").text
        for code in ("MLT", "CYP", "LIE"):
            assert f"/sitemap-companies-{code}.xml" in body, code
            assert f"/sitemap-authorities-{code}.xml" in body, code

    def test_index_lists_grant_and_lobbyist_shards(self, client, services):
        """Served by fontem-api from its nightly lists; every one needs a
        page that renders server-side, which they all have since web #709."""
        body = client.get("/sitemap.xml").text
        for code in sitemap_mod.ENTITY_COUNTRIES:
            assert f"/sitemap-grants-{code}.xml" in body, code
        assert "/sitemap-lobbyists.xml" in body

    def test_thin_kinds_are_not_advertised(self, client, services):
        """2026-12-24: listed-fund (median 58 words) and venue (50) pages are
        `noindex, follow` in fontem-web while that thin, and a sitemap should
        not name pages that ask not to be indexed."""
        body = client.get("/sitemap.xml").text
        for shard in ("sitemap-funds-", "sitemap-venues"):
            assert shard not in body, shard

    def test_contract_shards_are_named_again(self, client, services):
        """2026-12-25: with what the record says around them, the listed
        contracts' pages clear 150 words (median 365), so the index names
        their shards again, one per country."""
        body = client.get("/sitemap.xml").text
        for code in sitemap_mod.ENTITY_COUNTRIES:
            assert f"/sitemap-contracts-{code}.xml" in body, code

    def test_core_pages_claim_no_modification_date(self, client, services):
        """A lastmod that is always the day the file was made is one a
        search engine learns to ignore."""
        assert "<lastmod>" not in client.get("/sitemap-core.xml").text

    def test_index_lists_the_new_entity_pages(self, client, services):
        """Legal acts and sanctioned entities have pages since fontem-web's
        one-page entities; fontem-api serves their shards."""
        body = client.get("/sitemap.xml").text
        for shard in ("legal-acts", "sanctions"):
            assert f"/sitemap-{shard}.xml" in body, shard

    def test_index_lists_the_politicians_and_core_the_debates(self, client, services):
        """Politician pages are open to search engines since 2026-12-14 (fontem-web
        renders them; fontem-api lists who is a politician). The debates page is
        public like the petitions page."""
        assert "/sitemap-politicians.xml" in client.get("/sitemap.xml").text
        assert "<loc>https://dargle.eu/debates</loc>" in client.get("/sitemap-core.xml").text
