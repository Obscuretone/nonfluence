import os
import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from nonfluence.mcp_http import make_app
from nonfluence.mcp_tokens import change_token
from nonfluence.storage import open_store


class HostedMCPTests(unittest.TestCase):
    def test_token_permissions_and_live_revocation(self):
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "pages.sqlite3"
            credentials = Path(temp) / "credentials.json"
            write_store = open_store(database, None, "personal", write=True)
            read_store = open_store(database, None, "personal")
            read_token = change_token(credentials, "reader", "read", os.getgid())
            write_token = change_token(credentials, "writer", "write", os.getgid())
            app = make_app(read_store, write_store, credentials, "docs.example.test")
            with TestClient(app, base_url="https://docs.example.test") as client:
                def request(method, token=None, params=None, origin=None):
                    headers = {
                        "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": "2025-11-25",
                    }
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                    if origin:
                        headers["Origin"] = origin
                    return client.post(
                        "/mcp/", headers=headers,
                        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                    )

                denied = request("tools/list")
                self.assertEqual(denied.status_code, 401)
                self.assertTrue(denied.headers["WWW-Authenticate"].startswith("Bearer "))
                self.assertEqual(request("tools/list", "wrong").status_code, 401)
                self.assertEqual(request("tools/list", read_token, origin="https://other.example").status_code, 403)

                tools = request("tools/list", read_token).json()["result"]["tools"]
                self.assertIn("search_pages", {tool["name"] for tool in tools})
                self.assertNotIn("create_page", {tool["name"] for tool in tools})
                create = {"name": "create_page", "arguments": {"title": "Fixture", "markdown": "Fixture text"}}
                self.assertTrue(request("tools/call", read_token, create).json()["result"]["isError"])
                self.assertFalse(request("tools/call", write_token, create).json()["result"]["isError"])
                self.assertEqual(len(read_store.list_pages()), 1)

                change_token(credentials, "writer", None, os.getgid())
                self.assertEqual(request("tools/list", write_token).status_code, 401)
                self.assertEqual(request("tools/list", read_token).status_code, 200)
