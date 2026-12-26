#!/usr/bin/env python3
"""Builder surface tests: checklist schema, examples, embed, deep link.

Standard library only: python3 -m unittest discover tests
No network: upstream quotes are never touched here.
"""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
import server  # noqa: E402

SNAPSHOT = {
    "payoutUsd": 44.78, "amountInUsd": 44.90,
    "payoutAmount": "12.345678901234", "settlementSeconds": 60,
    "routeRarity": 55,
}
MODELS = {m: {"fixedUsd": 0.05, "proportional": 0.001}
          for m in server.MODES}


def validate_checklist(plan):
    """Reference validator for pairprint.checklist/1. Raises
    AssertionError on any contract violation."""
    assert plan["schema"] == "pairprint.checklist/1", plan.get("schema")
    assert plan["dryOnly"] is True
    assert plan["executes"] is False
    assert plan["requoteBeforeEachStep"] is True
    assert plan["mode"] in server.MODES
    steps = plan["steps"]
    assert len(steps) == plan["split"] >= 1
    assert abs(sum(s["chunkPayoutUsd"] for s in steps)
               - plan["totalPayoutUsd"]) <= 0.02 * len(steps)
    offsets = [s["scheduledOffsetMinutes"] for s in steps]
    assert offsets == sorted(offsets), offsets
    assert offsets[0] == plan["delayMinutes"]
    for i, step in enumerate(steps, start=1):
        assert step["step"] == i
        assert step["targetPayoutUsd"] == step["chunkPayoutUsd"] > 0
        assert step["mode"] == plan["mode"]
        assert step["waitBeforeMinutes"] >= 0
        assert "executes nothing" in step["manualAction"]
        requote = step["requote"]
        assert requote["endpoint"] == "POST /api/check"
        body = requote["body"]
        assert body["pair"] == plan["pairId"]
        assert body["amountUsd"] == step["chunkPayoutUsd"]
        assert body["mode"] == plan["mode"]
        assert body["addressReuse"] == plan["addressReuse"]
    assert any("Dry quotes only" in w for w in plan["warnings"])
    assert any("stay public" in w for w in plan["warnings"])
    return True


def preset_plan(name):
    recs = server.recommend(SNAPSHOT, MODELS)
    preset = next(p for p in recs["presets"] if p["name"] == name)
    plan = dict(preset, addressReuse="fresh", lambdaScale=1.0)
    return server.build_plan_export(
        SNAPSHOT, plan, pair_label="BNB (BSC) to wNEAR (NEAR)",
        origin_symbol="BNB", destination_symbol="wNEAR",
        pair_id="bnb-wnear")["plan"]


class ChecklistSchema(unittest.TestCase):
    def test_balanced_and_hardest_validate(self):
        for name in ("Balanced", "Hardest to pair"):
            self.assertTrue(validate_checklist(preset_plan(name)), name)

    def test_hardest_schedule_offsets(self):
        plan = preset_plan("Hardest to pair")
        offsets = [s["scheduledOffsetMinutes"] for s in plan["steps"]]
        self.assertGreater(len(offsets), 1)
        self.assertEqual(offsets[0], plan["delayMinutes"])
        gaps = [b - a for a, b in zip(offsets, offsets[1:])]
        self.assertTrue(all(abs(g - plan["spacingMinutes"]) < 0.11
                            for g in gaps))

    def test_validator_rejects_tampering(self):
        plan = preset_plan("Hardest to pair")
        for mutate in (
                lambda p: p.update(schema="other/9"),
                lambda p: p.update(executes=True),
                lambda p: p["steps"].pop(),
                lambda p: p["steps"][0].update(
                    scheduledOffsetMinutes=99999),
                lambda p: p["steps"][0]["requote"].update(
                    endpoint="POST /execute")):
            broken = json.loads(json.dumps(plan))
            mutate(broken)
            with self.assertRaises(AssertionError):
                validate_checklist(broken)

    def test_example_files_validate_and_match_generator(self):
        for name, filename in (
                ("Balanced", "checklist-balanced.json"),
                ("Hardest to pair", "checklist-hardest.json")):
            doc = json.loads((APP / "examples" / filename).read_text())
            self.assertIn("not a live quote", doc["exampleNote"])
            self.assertTrue(validate_checklist(doc), filename)
            fresh = preset_plan(name)
            self.assertEqual(doc["steps"], fresh["steps"], filename)
            self.assertEqual(doc["linkabilityIndex"],
                             fresh["linkabilityIndex"], filename)

    def test_run_check_carries_both_checklists(self):
        def fake_quote(pair, amount, mode):
            full = amount >= 10 ** 17
            return {"mode": mode, "ok": True,
                    "amountInUsd": 44.90 if full else 11.225,
                    "amountOutUsd": 44.78 if full else 11.17,
                    "amountInFormatted": "0.1",
                    "amountOutFormatted": "12.345678901234",
                    "minAmountOutFormatted": "12.2",
                    "timeEstimateSeconds": 60}
        with mock.patch.object(server, "fetch_quote",
                               side_effect=fake_quote), \
                mock.patch.dict("os.environ",
                                {"NEAR_INTENTS_JWT": "test-only"}):
            status, payload = server.run_check(
                "bnb-wnear", "0.1", "basic", "fresh")
        self.assertEqual(status, 200)
        self.assertTrue(validate_checklist(payload["checklist"]["plan"]))
        self.assertTrue(validate_checklist(
            payload["checklistHardest"]["plan"]))
        self.assertEqual(
            payload["checklistHardest"]["plan"]["linkabilityIndex"],
            payload["hardest"]["linkabilityIndex"])


class BuilderArtifacts(unittest.TestCase):
    def test_examples_exist_and_are_dry(self):
        for filename in ("check.mjs", "check.py", "agent-dry.py",
                         "embed.html"):
            text = (APP / "examples" / filename).read_text()
            self.assertIn("/api/check", text + "embed.js"
                          if filename == "embed.html" else text)
        agent = (APP / "examples" / "agent-dry.py").read_text()
        self.assertIn("Nothing executed", agent)
        for forbidden in ("depositAddress", "private_key",
                          "signTransaction", "sendTransaction"):
            self.assertNotIn(forbidden, agent)

    def test_python_examples_compile(self):
        for filename in ("check.py", "agent-dry.py"):
            source = (APP / "examples" / filename).read_text()
            compile(source, filename, "exec")  # raises on syntax error

    @unittest.skipUnless(shutil.which("node"), "node not available")
    def test_js_syntax(self):
        for path in ("examples/check.mjs", "static/embed.js"):
            result = subprocess.run(
                ["node", "--check", str(APP / path)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_embed_is_script_not_iframe_and_text_only(self):
        embed = (APP / "static" / "embed.js").read_text()
        self.assertIn("/api/check", embed)
        self.assertIn("textContent", embed)
        self.assertNotIn("innerHTML", embed.replace(
            "never innerHTML", "").replace("no `innerHTML`", ""))
        self.assertIn("frame-ancestors 'none'", embed)
        self.assertIn("publicEndsText", embed)
        self.assertIn("retryAfterSeconds", embed)

    def test_deep_link_contract_in_app_and_docs(self):
        app_js = (APP / "static" / "app.js").read_text()
        for param in ('params.get("pair")', 'params.get("amount")',
                      'params.get("mode")', 'params.get("reuse")'):
            self.assertIn(param, app_js)
        docs = (APP / "docs" / "builders.md").read_text()
        self.assertIn("/?pair=bnb-wnear&amount=0.1&mode=basic"
                      "&reuse=fresh", docs)
        self.assertIn("no verified official deep-link", docs)
        self.assertIn("docs.near-intents.org", docs)


if __name__ == "__main__":
    unittest.main()
