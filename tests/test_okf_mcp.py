"""Tests for the stdio MCP server and its JSON-RPC boundary."""
from __future__ import annotations

import json
import tempfile
import unittest
from io import StringIO
from pathlib import Path

from okf_kb_agent.wiki.mcp_server import (
    PROTOCOL_VERSION,
    handle_message,
    serve,
)


def write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def node(meta: str, body: str = "# Note\n") -> str:
    return f"---\n{meta}---\n{body}"


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wiki = self.root / "wiki"
        write(self.wiki, "index.md", "# Index\n")
        write(self.wiki, "a.md", node(
            "type: Note\ntitle: Amorphous alloy\n",
            "# Amorphous alloy\nA metallic glass.\n"))

    def request(self, method: str, params=None, request_id=1):
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        return handle_message(message, root=self.root)

    def test_initialize(self):
        response = self.request("initialize")
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], 1)
        result = response["result"]
        self.assertEqual(result["protocolVersion"], PROTOCOL_VERSION)
        self.assertEqual(result["serverInfo"]["name"], "okf-mcp")
        self.assertIn("tools", result["capabilities"])
        self.assertIn("okf_context", result["instructions"])

    def test_tools_list_and_call(self):
        listed = self.request("tools/list")
        tools = listed["result"]["tools"]
        self.assertEqual(len(tools), 16)
        self.assertEqual({tool["name"] for tool in tools}, {
            "okf_search", "okf_context", "okf_traverse", "okf_neighbors",
            "okf_validate", "okf_candidate_check", "okf_links", "okf_claims",
            "okf_stats", "okf_index", "okf_ingest_epo",
            "okf_maint_report", "okf_suppress_list", "okf_suppress_add",
            "okf_suppress_remove", "okf_correct",
        })
        called = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous"},
        })
        self.assertFalse(called["result"]["isError"])
        hits = json.loads(called["result"]["content"][0]["text"])
        self.assertEqual(hits[0]["node"], "a.md")

    def test_tool_error_is_returned_as_content(self):
        called = self.request("tools/call", {
            "name": "okf_traverse",
            "arguments": {"wiki": "wiki", "seed": "missing"},
        })
        self.assertTrue(called["result"]["isError"])
        self.assertIn("seed not found",
                      called["result"]["content"][0]["text"])
        escaped = self.request("tools/call", {
            "name": "okf_stats",
            "arguments": {"wiki": "../outside"},
        })
        self.assertTrue(escaped["result"]["isError"])
        self.assertIn("escapes", escaped["result"]["content"][0]["text"])

        db_escaped = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous",
                          "db_path": "../escape.db"},
        })
        self.assertTrue(db_escaped["result"]["isError"])
        self.assertIn("db_path escapes the allowed root",
                      db_escaped["result"]["content"][0]["text"])

    def test_protocol_errors_and_notifications(self):
        self.assertIsNone(handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            root=self.root))
        self.assertIsNone(handle_message(
            {"jsonrpc": "2.0", "method": "initialize"}, root=self.root))
        bad_version = handle_message(
            {"jsonrpc": "1.0", "id": 9, "method": "ping"}, root=self.root)
        self.assertEqual(bad_version["error"]["code"], -32600)
        unknown = self.request("unknown/method")
        self.assertEqual(unknown["error"]["code"], -32601)
        bad_call = self.request("tools/call", {"arguments": {}})
        self.assertEqual(bad_call["error"]["code"], -32602)
        bad_params = self.request("tools/call", [])
        self.assertEqual(bad_params["error"]["code"], -32602)
        invalid = handle_message("not an object", root=self.root)
        self.assertEqual(invalid["error"]["code"], -32600)

    def test_ping(self):
        self.assertEqual(self.request("ping")["result"], {})

    def test_serve_handles_lines_and_parse_errors(self):
        source = StringIO(
            '{"jsonrpc":"2.0","id":"a","method":"ping"}\n'
            '\n'
            'not json\n'
            '{"jsonrpc":"2.0","id":"b","method":"tools/list"}\n')
        sink = StringIO()
        serve(self.root, instream=source, outstream=sink)
        responses = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual(responses[0]["id"], "a")
        self.assertEqual(responses[0]["result"], {})
        self.assertEqual(responses[1]["error"]["code"], -32700)
        self.assertEqual(len(responses[2]["result"]["tools"]), 16)

    def test_search_schema_declares_filter_params(self):
        listed = self.request("tools/list")
        tools = listed["result"]["tools"]
        search_tool = next(t for t in tools if t["name"] == "okf_search")
        props = search_tool["inputSchema"]["properties"]
        for param in ("type", "scope", "expand", "include_admin"):
            self.assertIn(param, props)
        self.assertEqual(props["expand"]["type"], "boolean")
        self.assertEqual(props["include_admin"]["type"], "boolean")
        self.assertEqual(props["type"]["type"], "string")
        self.assertEqual(props["scope"]["type"], "string")

    def test_search_type_filter(self):
        write(self.wiki, "patents/EP1.md", node(
            "type: Patent\ntitle: Amorphous ribbon\n",
            "# Amorphous ribbon\nRibbon of amorphous metal.\n"))
        resp = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous"},
        })
        self.assertFalse(resp["result"]["isError"])
        hits = json.loads(resp["result"]["content"][0]["text"])
        nodes = {h["node"] for h in hits}
        self.assertIn("a.md", nodes)
        self.assertIn("patents/EP1.md", nodes)

        resp_patent = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous", "type": "patent"},
        })
        hits_patent = json.loads(resp_patent["result"]["content"][0]["text"])
        self.assertEqual([h["node"] for h in hits_patent], ["patents/EP1.md"])

        resp_both = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous", "type": "note,patent"},
        })
        hits_both = json.loads(resp_both["result"]["content"][0]["text"])
        self.assertEqual({h["node"] for h in hits_both}, {"a.md", "patents/EP1.md"})

    def test_search_scope_filter(self):
        write(self.wiki, "tax.md", node(
            "type: Note\nscope: taxonomy\ntitle: Quench Taxonomy\n",
            "# Quench Taxonomy\nRapid quenching methods.\n"))
        write(self.wiki, "gotcha.md", node(
            "type: Note\nscope: gotchas\ntitle: Quench Gotcha\n",
            "# Quench Gotcha\nThermal stress during rapid quench.\n"))

        resp = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "quench", "scope": "gotchas"},
        })
        self.assertFalse(resp["result"]["isError"])
        hits = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual([h["node"] for h in hits], ["gotcha.md"])

    def test_search_include_admin(self):
        write(self.wiki, "BUILDLOG.md", node(
            "type: Note\ntitle: Buildlog\n",
            "# Buildlog\nContains amorphous experiments.\n"))
        resp_no_admin = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous"},
        })
        hits_no_admin = json.loads(resp_no_admin["result"]["content"][0]["text"])
        nodes_no_admin = {h["node"] for h in hits_no_admin}
        self.assertNotIn("BUILDLOG.md", nodes_no_admin)

        resp_admin = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous", "include_admin": True},
        })
        hits_admin = json.loads(resp_admin["result"]["content"][0]["text"])
        nodes_admin = {h["node"] for h in hits_admin}
        self.assertIn("BUILDLOG.md", nodes_admin)

    def test_search_expand_inline(self):
        write(self.wiki, "synonyms.json", json.dumps({"groups": [["vitreous", "glassy"]]}))
        write(self.wiki, "glassy.md", node(
            "type: Note\ntitle: Glassy state\n",
            "# Glassy state\nA disordered solid phase.\n"))

        resp_no_expand = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "vitreous"},
        })
        hits_no_expand = json.loads(resp_no_expand["result"]["content"][0]["text"])
        self.assertEqual(hits_no_expand, [])

        resp_expand = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "vitreous", "expand": True},
        })
        self.assertFalse(resp_expand["result"]["isError"])
        hits_expand = json.loads(resp_expand["result"]["content"][0]["text"])
        self.assertEqual([h["node"] for h in hits_expand], ["glassy.md"])

        # The retired expand_synonyms alias is not special-cased: it is an
        # unknown argument now and must not trigger expansion.
        resp_legacy = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "vitreous", "expand_synonyms": True},
        })
        self.assertFalse(resp_legacy["result"]["isError"])
        hits_legacy = json.loads(resp_legacy["result"]["content"][0]["text"])
        self.assertEqual(hits_legacy, [])

        listed = self.request("tools/list")
        schemas = {tool["name"]: tool["inputSchema"]["properties"]
                   for tool in listed["result"]["tools"]}
        for tool_name in ("okf_search", "okf_context"):
            self.assertIn("expand", schemas[tool_name])
            self.assertNotIn("expand_synonyms", schemas[tool_name])

    def test_search_hits_include_breakdown(self):
        resp = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "amorphous"},
        })
        self.assertFalse(resp["result"]["isError"])
        hits = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(len(hits) > 0)
        hit = hits[0]
        self.assertIn("breakdown", hit)
        bd = hit["breakdown"]
        self.assertEqual(bd["total"], hit["score"])
        self.assertIn("gate", bd)
        self.assertIn("rule", bd["gate"])

    def test_search_combined_type_scope_expand_and_errors(self):
        write(self.wiki, "synonyms.json", json.dumps({"groups": [["vitreous", "glassy"]]}))
        write(self.wiki, "concepts/g1.md", node(
            "type: Concept\nscope: gotchas\ntitle: Glassy Trap\n",
            "# Glassy Trap\nGlassy brittleness.\n"))
        write(self.wiki, "patents/p1.md", node(
            "type: Patent\nscope: gotchas\ntitle: Glassy Patent\n",
            "# Glassy Patent\nGlassy material.\n"))
        resp = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {
                "wiki": "wiki",
                "query": "vitreous",
                "type": "concept",
                "scope": "gotchas",
                "expand": True,
            },
        })
        self.assertFalse(resp["result"]["isError"])
        hits = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual([h["node"] for h in hits], ["concepts/g1.md"])

        bad_scope = self.request("tools/call", {
            "name": "okf_search",
            "arguments": {"wiki": "wiki", "query": "vitreous", "scope": "bogus"},
        })
        self.assertTrue(bad_scope["result"]["isError"])
        self.assertIn("unknown scope", bad_scope["result"]["content"][0]["text"])

    def test_candidate_check_mcp_call_and_errors(self):
        write(self.wiki, "concepts/interposer.md", node(
            "type: Concept\ntitle: Interposer\ntags: [interposer, tsv]\n",
            "# Interposer\nThrough-silicon via carrier.\n"))
        write(self.wiki, "synonyms.json", json.dumps({"groups": [], "manual_groups": [], "generated_groups": []}))
        write(self.wiki, "proposal.md", (
            "1. **`tsv`** — TSV [`established`]\n"
            '   - **(b) Primary-Source Emergence**: "Through-silicon via" in concepts/interposer.md\n'
        ))
        resp = self.request("tools/call", {
            "name": "okf_candidate_check",
            "arguments": {"wiki": "wiki", "candidates": ["interposer", "tsv"]},
        })
        self.assertFalse(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["summary"]["name_occupied_count"], 1)
        self.assertEqual(payload["summary"]["tag_relation_count"], 2)

        prop_resp = self.request("tools/call", {
            "name": "okf_candidate_check",
            "arguments": {"wiki": "wiki", "proposal": "wiki/proposal.md"},
        })
        self.assertFalse(prop_resp["result"]["isError"])
        prop_payload = json.loads(prop_resp["result"]["content"][0]["text"])
        self.assertTrue(prop_payload["candidates"][0]["verbatim_check"]["verbatim_found"])

        err_resp = self.request("tools/call", {
            "name": "okf_candidate_check",
            "arguments": {"wiki": "wiki", "proposal": "../outside.md"},
        })
        self.assertTrue(err_resp["result"]["isError"])
        self.assertIn("escapes", err_resp["result"]["content"][0]["text"])

    def test_links_mcp_call_and_errors(self):
        write(self.wiki, "concepts/hub.md", node(
            "type: Concept\ntitle: Hub\n", "# Hub\n[leaf](leaf.md)\n"))
        write(self.wiki, "concepts/leaf.md", node(
            "type: Concept\ntitle: Leaf\n", "# Leaf\n"))
        write(self.wiki, "BUILDLOG.md", node(
            "type: Note\ntitle: Log\n", "# Log\n[a](../a.md)\n"))

        resp = self.request("tools/call", {
            "name": "okf_links",
            "arguments": {"wiki": "wiki", "from": ["hub"], "direction": "out"},
        })
        self.assertFalse(resp["result"]["isError"])
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(data["node_count"], 3)  # a.md, hub.md, leaf.md (BUILDLOG excluded)
        self.assertEqual(
            [x["rel"] for x in data["seed_reachability"]["reachable"]],
            ["concepts/hub.md", "concepts/leaf.md"],
        )

        err_resp = self.request("tools/call", {
            "name": "okf_links",
            "arguments": {"wiki": "wiki", "from": ["missing-seed"]},
        })
        self.assertTrue(err_resp["result"]["isError"])
        self.assertIn("seed concept not found", err_resp["result"]["content"][0]["text"])

    def test_validate_extended_mcp_call_and_errors(self):
        import hashlib
        from okf_kb_agent.wiki.verify import snapshot_key_for_url

        url = "https://example.com/spec.html"
        write(self.wiki, "concepts/ext.md", node(
            "type: Concept\ntitle: Ext\nbasis: external\n"
            f"sources: ['web:{url} retrieved=2026-11-19']\n"
            "verified_at: '2026-11-19'\n",
            "# Ext\n",
        ))
        key = snapshot_key_for_url(url)
        snaps = self.wiki / "evidence" / "snapshots"
        snaps.mkdir(parents=True)
        body = b"ok"
        (snaps / f"{key}.html").write_bytes(body)
        (snaps / f"{key}.meta.json").write_text(
            json.dumps({"url": url, "sha256": f"sha256:{hashlib.sha256(body).hexdigest()}"}),
            encoding="utf-8",
        )

        resp = self.request("tools/call", {
            "name": "okf_validate",
            "arguments": {
                "wiki": "wiki",
                "check_evidence": True,
                "strict_provenance": True,
            },
        })
        self.assertFalse(resp["result"]["isError"])
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(data["ok"])
        self.assertEqual(data["evidence"]["referenced_count"], 1)
        self.assertEqual(data["evidence"]["missing_count"], 0)

        err_resp = self.request("tools/call", {
            "name": "okf_validate",
            "arguments": {
                "wiki": "wiki",
                "check_evidence": True,
                "evidence_dir": "../outside",
            },
        })
        self.assertTrue(err_resp["result"]["isError"])
        self.assertIn("escapes", err_resp["result"]["content"][0]["text"])

    def test_claims_mcp_call_and_errors(self):
        write(self.wiki, "concepts/alpha.md", node(
            "type: Concept\ntitle: Alpha\n",
            "# Alpha\nYield is 42 MPa. Density is 7.8 g/cm3.\n",
        ))
        write(self.wiki, "concepts/beta.md", node(
            "type: Concept\ntitle: Beta\n",
            "# Beta\nThermal conductivity is 120 W/mK.\n",
        ))

        resp = self.request("tools/call", {
            "name": "okf_claims",
            "arguments": {"wiki": "wiki", "sample": 2, "seed": 7},
        })
        self.assertFalse(resp["result"]["isError"])
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(data["total_claims"], 3)
        self.assertEqual(data["returned"], 2)
        self.assertEqual(data["seed"], 7)

        filtered = self.request("tools/call", {
            "name": "okf_claims",
            "arguments": {"wiki": "wiki", "notes": ["beta"]},
        })
        self.assertFalse(filtered["result"]["isError"])
        fdata = json.loads(filtered["result"]["content"][0]["text"])
        self.assertEqual(fdata["total_claims"], 1)
        self.assertEqual(fdata["claims"][0]["note"], "concepts/beta.md")

        err_resp = self.request("tools/call", {
            "name": "okf_claims",
            "arguments": {"wiki": "wiki", "sample": -1},
        })
        self.assertTrue(err_resp["result"]["isError"])
        self.assertIn("non-negative", err_resp["result"]["content"][0]["text"])

    def test_neighbors_mcp_call_clamping_and_missing_anchor(self):
        write(self.wiki, "concepts/alpha.md", node(
            "type: Concept\ntitle: Alpha\n",
            "# Alpha\nLinks to [Beta](beta.md).\n",
        ))
        write(self.wiki, "concepts/beta.md", node(
            "type: Concept\ntitle: Beta\n",
            "# Beta\nBack to [Alpha](alpha.md).\n",
        ))

        resp = self.request("tools/call", {
            "name": "okf_neighbors",
            "arguments": {"wiki": "wiki", "anchor": "alpha", "hops": 9, "top_n": 99},
        })
        self.assertFalse(resp["result"]["isError"])
        data = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(data["found"])
        self.assertEqual(data["requested"], {"anchor": "alpha", "hops": 9, "direction": "both", "top_n": 99})
        self.assertEqual(data["effective"], {"hops": 3, "direction": "both", "top_n": 50})
        self.assertEqual(data["truncated_params"], {"hops": True, "top_n": True})
        self.assertEqual(data["neighbors"][0]["id"], "concepts/beta.md")
        self.assertEqual(data["neighbors"][0]["shortest_paths"], 2)

        missing = self.request("tools/call", {
            "name": "okf_neighbors",
            "arguments": {"wiki": "wiki", "anchor": "nonexistent"},
        })
        self.assertFalse(missing["result"]["isError"])
        mdata = json.loads(missing["result"]["content"][0]["text"])
        self.assertFalse(mdata["found"])
        self.assertIn("anchor concept not found", mdata["error"])
        self.assertEqual(mdata["neighbors"], [])

    def test_phase4_mcp_tools_and_safety(self):
        write(self.wiki, "a.md", node(
            "type: Note\ntitle: Amorphous alloy\n",
            "# Amorphous alloy\nA teh metallic glass.\n"))
        maint_db = self.wiki / ".okf" / "maintenance.sqlite3"
        self.assertFalse(maint_db.exists())

        # Read-only tools do not create maintenance.sqlite3
        r_list = self.request("tools/call", {
            "name": "okf_suppress_list",
            "arguments": {"wiki": "wiki"},
        })
        self.assertFalse(r_list["result"]["isError"])
        self.assertEqual(json.loads(r_list["result"]["content"][0]["text"]), [])
        self.assertFalse(maint_db.exists())

        r_rep = self.request("tools/call", {
            "name": "okf_maint_report",
            "arguments": {"wiki": "wiki"},
        })
        self.assertFalse(r_rep["result"]["isError"])
        self.assertIn("summary", json.loads(r_rep["result"]["content"][0]["text"]))
        self.assertFalse(maint_db.exists())

        # okf_correct defaults to apply=false and does not expose force_high_impact/commit
        listed = self.request("tools/list")
        correct_spec = next(
            t for t in listed["result"]["tools"] if t["name"] == "okf_correct"
        )
        props = correct_spec["inputSchema"]["properties"]
        self.assertFalse(props["apply"]["default"])
        self.assertNotIn("force_high_impact", props)
        self.assertNotIn("commit", props)

        r_corr = self.request("tools/call", {
            "name": "okf_correct",
            "arguments": {
                "wiki": "wiki",
                "note": "a.md",
                "old": "teh metallic",
                "new": "the metallic",
                "reason": "fix typo",
            },
        })
        self.assertFalse(r_corr["result"]["isError"])
        cdata = json.loads(r_corr["result"]["content"][0]["text"])
        self.assertEqual(cdata["status"], "dry_run_ok")
        self.assertFalse(cdata["applied"])
        self.assertIn("teh metallic", (self.wiki / "a.md").read_text(encoding="utf-8"))

        # Path escape rejected
        r_esc = self.request("tools/call", {
            "name": "okf_suppress_list",
            "arguments": {"wiki": "wiki", "maint_db": "../escape.sqlite3"},
        })
        self.assertTrue(r_esc["result"]["isError"])
        self.assertIn("escapes", r_esc["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
