import asyncio
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from nonfluence.mcp_server import make_server
from nonfluence.nira_hq import ReadOnlyNiraHQ
from nonfluence.rebuild_nira_references import rebuild
from nonfluence.references import classify, references
from nonfluence.store import Store
from nonfluence.web import create_app


BASE = "https://tracker.example.test/nira"


class TrackerFixture:
    def __init__(self):
        self.issue = dict(id=str(uuid4()), key="KRAKEN-12", title="Verify gateway failover",
                          type="epic", status="in_progress", url=f"{BASE}/browse/issue/KRAKEN-12")
        self.project = dict(id=str(uuid4()), key="KRAKEN", name="Gateway resilience",
                            status="active", url=f"{BASE}/browse/project/KRAKEN")
        self.hidden = dict(id=str(uuid4()), key="KRAKEN-13", title="Restricted gateway plan",
                           type="task", status="backlog")
        self.inaccessible = False
        self.summary_requests = []

    def open(self, request, *, timeout):
        if self.inaccessible:
            raise URLError("Fixture is offline")
        url = urlsplit(request.full_url)
        assert request.get_header("Authorization") == "Bearer nira_" + "x" * 24
        assert request.get_method() == "GET"
        path = url.path.removeprefix("/nira/api/")
        if path == "record-summaries":
            requested = parse_qs(url.query)
            self.summary_requests.append(requested)
            records = {
                "projects": [self.project],
                "issues": [self.issue, self.hidden],
            }
            result = {
                group: [
                    dict(id=record["id"], key=record["key"], title=record.get("name") or record["title"],
                         type=record.get("type", "project"))
                    for record in rows if record["id"] in requested.get(group.removesuffix("s"), [])
                ]
                for group, rows in records.items()
            }
        else:
            group, key = path.split("/")
            if group == "projects":
                matches = {self.project["id"]: self.project, "KRAKEN": self.project, "RUSTCLIENT": self.project}
            else:
                assert group == "issues"
                matches = {self.issue["id"]: self.issue, "KRAKEN-12": self.issue, "RUSTCLIENT-12": self.issue,
                           self.hidden["id"]: self.hidden, "KRAKEN-13": self.hidden, "RUSTCLIENT-13": self.hidden}
            result = matches.get(key)
            if result is None:
                raise HTTPError(request.full_url, 404, "Missing", {}, io.BytesIO())
        return io.BytesIO(json.dumps(result).encode())


class NiraPermalinkTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.fixture = TrackerFixture()
        secret = root / "fixture-token"
        secret.write_text("nira_" + "x" * 24)
        self.nira = ReadOnlyNiraHQ(secret, BASE)
        self.nira._opener = self.fixture
        self.store = Store(root / "wiki.db", "personal", write=True, nira_url=BASE)
        self.other = Store(self.store.path, "company", write=True, nira_url=BASE)
        self.issue_url = f"{BASE}/browse/issue/{self.fixture.issue['id']}"
        self.project_url = f"{BASE}/browse/project/{self.fixture.project['id']}"
        self.uuid_page = self.store.create("Legacy runbook", f"[Gateway issue]({self.issue_url})")
        self.key_page = self.store.create(
            "Gateway release checklist",
            f"[Former issue link]({BASE}/browse/rustclient-0012?view=board#activity)\n\n"
            f"[Readable issue link]({BASE}/browse/issue/kraken-12)\n\n"
            f"[Former project link]({BASE}/browse/project/rustclient)\n\n"
            f"[Short project link]({BASE}/browse/kraken)\n\n"
            f"[Unknown link]({BASE}/browse/KRAKEN-99)\n\n"
            "[Source](https://github.com/example/gateway)",
        )
        self.other.create(
            "Company private page", f"[Hidden record]({BASE}/browse/KRAKEN-13) [Shared record]({self.issue_url})",
        )
        self.client = create_app(self.store, None, nira_hq=self.nira).test_client()
        self.mcp = make_server(self.store, None, nira_hq=self.nira)

    def tool(self, name, **arguments):
        _, result = asyncio.run(self.mcp.call_tool(name, arguments))
        return result

    def search(self, query):
        result = self.client.get("/api/search", query_string={"q": query})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json, self.tool("search_pages", query=query))
        return result.json

    def backlinks(self, reference, limit=20):
        return [page["id"] for page in self.tool("find_backlinks", reference=reference, limit=limit)["pages"]]

    def test_issue_backlinks_follow_keys_aliases_short_urls_and_uuid(self):
        for reference in (
            "Kraken-12", "rustclient-12", self.fixture.issue["id"].upper(), self.issue_url,
            f"{BASE}/browse/issue/KRAKEN-12", f"{BASE}/browse/issue/rustclient-12",
            f"{BASE}/browse/kraken-12", f"{BASE}/browse/rustclient-12",
        ):
            with self.subTest(reference=reference):
                self.assertEqual(self.backlinks(reference), [self.key_page["id"], self.uuid_page["id"]])
                self.assertEqual(self.backlinks(reference, 1), [self.key_page["id"]])
        first = self.tool("find_backlinks", reference="rustclient-12", limit=1)
        self.assertTrue(first["has_more"])
        last = self.tool("find_backlinks", reference=self.issue_url, limit=1, offset=first["next_offset"])
        self.assertEqual([page["id"] for page in last["pages"]], [self.uuid_page["id"]])
        self.assertFalse(last["has_more"])
        self.store.update(self.key_page["id"], 1, self.key_page["title"], "Readable links removed.")
        self.assertEqual(self.backlinks("KRAKEN-12"), [self.uuid_page["id"]])

    def test_project_and_ticket_previews_include_equivalent_source_pages(self):
        for ref in ("rustclient", "kraken", self.project_url, f"{BASE}/browse/rustclient"):
            project = self.tool("read_nira_project", project=ref)
            self.assertEqual(project["key"], "KRAKEN")
            self.assertEqual(self.backlinks(ref), [self.key_page["id"]])
            self.assertEqual([page["id"] for page in project["documentation"]], [self.key_page["id"]])
        ticket = self.tool("read_nira_ticket", ticket=f"{BASE}/browse/rustclient-12")
        self.assertEqual(ticket["key"], "KRAKEN-12")
        self.assertEqual([page["id"] for page in ticket["documentation"]], self.backlinks(self.issue_url))
        page = self.client.get(f"/api/pages/{self.key_page['id']}").json
        refs = self.tool("read_page", id=self.key_page["id"])["references"]
        self.assertEqual(page["references"], refs)
        self.assertEqual(refs[0]["stable_id"], self.fixture.issue["id"])
        self.assertEqual(refs[0]["display_key"], "KRAKEN-12")
        self.assertEqual(refs[0]["status"], "In progress")
        self.assertEqual(refs[0]["url"], self.fixture.issue["url"])
        self.assertIn('href="' + self.fixture.issue["url"] + '?view=board#activity"', page["html"])
        self.assertIn('href="' + self.issue_url + '"', self.client.get(f"/api/pages/{self.uuid_page['id']}").json["html"])
        broken = next(ref for ref in refs if ref["target_id"] == "KRAKEN-99")
        self.assertEqual(broken["state"], "broken")
        self.assertNotIn("url", broken)

    def test_search_resolves_records_and_stays_in_workspace(self):
        for query in ("kraken-12", "rustclient-12", self.fixture.issue["id"], self.issue_url,
                      f"{BASE}/browse/issue/kraken-12", f"{BASE}/browse/rustclient-12", '"verify gateway"'):
            with self.subTest(query=query):
                self.assertEqual([record["id"] for record in self.search(query)["records"]], [self.fixture.issue["id"]])
        for query in ("rustclient", self.project_url, f"{BASE}/browse/rustclient", f"{BASE}/browse/project/kraken",
                      '"gateway resilience"'):
            self.assertEqual(self.search(query)["records"][0]["id"], self.fixture.project["id"])
        for query in ("KRAKEN-13", f"{BASE}/browse/rustclient-13", '"restricted gateway"', f"{BASE}/browse/KRAKEN-99"):
            self.assertNotIn("records", self.search(query))
        self.assertTrue(self.fixture.summary_requests)
        self.assertTrue(all(self.fixture.hidden["id"] not in request.get("issue", [])
                            for request in self.fixture.summary_requests))
        self.assertTrue(all(request.get("project") == [self.fixture.project["id"]]
                            for request in self.fixture.summary_requests))

    def test_backfill_is_scoped_and_repeatable_without_new_revisions(self):
        rebuild(self.store, uuid_only=True)
        self.assertEqual(self.backlinks(self.issue_url), [self.uuid_page["id"]])
        self.assertEqual(self.search(self.project_url), {"pages": []})
        self.assertEqual(rebuild(self.store), rebuild(self.store))
        self.assertEqual(self.backlinks(self.issue_url), [self.key_page["id"], self.uuid_page["id"]])
        self.assertEqual(len(self.store.history(self.key_page["id"])), 1)
        self.assertCountEqual(self.other.linked_nira_targets(), [
            ("nira_hq_issue", self.fixture.issue["id"]),
            ("nira_hq_issue", "KRAKEN-13"),
        ])
        _, rows = self.store.read(self.key_page["id"])
        self.assertIn("github_repo", {ref["kind"] for ref in rows})

    def test_backfill_rolls_back_if_it_cannot_process_every_page(self):
        before = self.store.linked_nira_targets()
        page, _ = self.store.read(self.uuid_page["id"])
        with patch("nonfluence.rebuild_nira_references.references",
                   side_effect=[references(page["markdown"], BASE), RuntimeError("fixture failure")]):
            with self.assertRaisesRegex(RuntimeError, "fixture failure"):
                rebuild(self.store, uuid_only=True)
        self.assertEqual(self.store.linked_nira_targets(), before)

    def test_outage_keeps_literal_backlinks_and_page_search(self):
        self.fixture.inaccessible = True
        self.assertEqual(self.backlinks(self.issue_url), [self.uuid_page["id"]])
        self.assertEqual(self.backlinks("rustclient-12"), [self.key_page["id"]])
        self.assertNotIn("records", self.search("gateway release"))
        page = self.client.get(f"/api/pages/{self.key_page['id']}").json
        self.assertEqual(page["references"][0]["state"], "unavailable")
        self.assertEqual(self.search("gateway release")["pages"][0]["id"], self.key_page["id"])

    def test_permalink_parser_requires_configured_origin_mount_and_record_kind(self):
        self.assertEqual(classify("https://TRACKER.example.test/nira/browse/rustclient-12", BASE).target_id, "RUSTCLIENT-12")
        self.assertEqual(classify(f"{BASE}/browse/issue/{self.fixture.issue['id'].upper()}", BASE).target_id,
                         self.fixture.issue["id"])
        for link in (
            "https://tracker.example.test/browse/KRAKEN-12", "https://tracker.example.test/nira-other/browse/KRAKEN-12",
            "https://tracker.example.test.evil/nira/browse/KRAKEN",
            "https://tracker.example.test@another.example.test/nira/browse/KRAKEN",
            f"{BASE}/browse/project/KRAKEN-12", f"{BASE}/browse/issue/KRAKEN",
            f"{BASE}/browse/issue/KRAKEN-12/extra", f"{BASE}/browse/login.js",
        ):
            self.assertIsNone(classify(link, BASE), link)
