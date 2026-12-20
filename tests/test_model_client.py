import importlib
import sys
import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
model_client = importlib.import_module("model_client")


class ModelClientTests(unittest.TestCase):
    def setUp(self):
        # Never read the real ~/.agents/models.json: tests choose engines themselves.
        registry = patch.object(model_client, "MODELS_REGISTRY", Path("/nonexistent/models.json"))
        registry.start()
        self.addCleanup(registry.stop)

    def test_complete_wiki_context_requires_registered_project(self):
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'engine.json'
            project = Path(temp) / 'project'
            with patch.object(model_client, 'CONFIG_PATH', config):
                self.assertFalse(model_client.wiki_context_allowed(project))
                config.write_text(json.dumps({'engine': 'grok'}))
                self.assertFalse(model_client.wiki_context_allowed(project))
                config.write_text(json.dumps({'engine': 'grok', 'wiki_context_projects': [str(project.resolve())],
                                              'wiki_context_engines': ['grok', 'luna']}))
                self.assertTrue(model_client.wiki_context_allowed(project))
                self.assertFalse(model_client.wiki_context_allowed(Path(temp) / 'other'))
                config.write_text(json.dumps({'engine': 'haiku', 'wiki_context_projects': [str(project.resolve())],
                                              'wiki_context_engines': ['grok', 'luna']}))
                self.assertFalse(model_client.wiki_context_allowed(project))

    def test_complete_wiki_consent_can_cover_project_roots(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / 'projects'
            root.mkdir()
            config = Path(temp) / 'engine.json'
            config.write_text(json.dumps({'engine': 'grok', 'fallback': 'luna',
                'wiki_context_roots': [str(root)], 'wiki_context_engines': ['grok', 'luna']}))
            with patch.object(model_client, 'CONFIG_PATH', config):
                self.assertTrue(model_client.wiki_context_allowed(root / 'new-project'))
                self.assertFalse(model_client.wiki_context_allowed(root))
                self.assertFalse(model_client.wiki_context_allowed(root.parent / 'outside'))
                (root / 'external-link').symlink_to(root.parent, target_is_directory=True)
                self.assertFalse(model_client.wiki_context_allowed(root / 'external-link' / 'outside'))
                with patch.dict('os.environ', {'CMC_ENGINE': 'haiku'}):
                    self.assertFalse(model_client.wiki_context_allowed(root / 'new-project'))

    def test_falls_back_to_configured_engine(self):
        failed = {"ok": False, "engine": "grok", "error": "unavailable"}
        passed = {"ok": True, "engine": "luna", "text": "ok"}
        with patch.object(model_client, "load_engines", return_value=("grok", "luna")), \
             patch.object(model_client, "_disabled", return_value=False), \
             patch.object(model_client, "_run", side_effect=[failed, passed]) as run, \
             patch("alerts.notify"):
            result = model_client.run_text_prompt("prompt", Path.cwd())

        self.assertTrue(result["ok"])
        self.assertEqual(result["fallback_from"], "grok")
        self.assertEqual([call.args[0] for call in run.call_args_list], ["grok", "luna"])

    def test_qwen_is_tried_only_when_preferred(self):
        with patch.object(model_client, 'load_engines', return_value=('haiku', 'luna')), \
             patch.object(model_client, '_cooling', return_value=False):
            self.assertNotIn('qwen', model_client.engine_chain())
            self.assertEqual(['qwen', 'haiku', 'luna', 'grok'], model_client.engine_chain(prefer='qwen'))

    def test_kontora_client_returns_text_and_limit_errors(self):
        kontora_client = importlib.import_module("kontora_client")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'scripts' / 'razbor').mkdir(parents=True)
            (root / 'scripts' / 'razbor' / 'modeli.py').write_text('')
            done = lambda out: type('P', (), {'stdout': out, 'stderr': '', 'returncode': 0})()
            with patch.object(kontora_client, 'KONTORA_DIR', root), \
                 patch.object(kontora_client.subprocess, 'run', return_value=done(
                     'noise\n' + json.dumps({'ok': True, 'text': '- 10:00 Дима: да', 'model': 'go/qwen4-max'}))) as run:
                result = kontora_client.run_kontora('prompt', root)
            self.assertTrue(result['ok'])
            self.assertEqual(('qwen', 'go/qwen4-max', '- 10:00 Дима: да'),
                             (result['engine'], result['model'], result['text']))
            self.assertEqual('prompt', run.call_args.kwargs['input'])
            with patch.object(kontora_client, 'KONTORA_DIR', root), \
                 patch.object(kontora_client.subprocess, 'run', return_value=done(
                     json.dumps({'ok': False, 'error': 'rate limit: all busy'}))):
                result = kontora_client.run_kontora('prompt', root)
            self.assertFalse(result['ok'])
            self.assertTrue(model_client.is_limit_error(result['error']))
        with patch.object(kontora_client, 'KONTORA_DIR', Path('/nonexistent')):
            self.assertFalse(kontora_client.run_kontora('prompt', Path('.'))['ok'])

    def test_engine_on_usage_limit_is_skipped_for_three_hours(self):
        limited = {"ok": False, "engine": "grok", "error": "Usage limit reached"}
        passed = {"ok": True, "engine": "luna", "text": "ok"}
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(model_client, "COOLDOWN_PATH", Path(temp) / "cooldown.json"), \
             patch.object(model_client, "load_engines", return_value=("grok", "luna")), \
             patch.object(model_client, "_run", side_effect=[limited, passed, passed]) as run, \
             patch("alerts.notify"):
            model_client.run_text_prompt("prompt", Path(temp))
            model_client.run_text_prompt("prompt", Path(temp))
            self.assertEqual([c.args[0] for c in run.call_args_list], ["grok", "luna", "luna"])
            self.assertEqual(model_client.LIMIT_COOLDOWN_S, 3 * 60 * 60)
            self.assertEqual(model_client._cooldowns()["grok"]["hits"], 1)

    def test_mechanical_phase_can_prefer_only_the_configured_fallback(self):
        with patch.object(model_client, 'load_engines', return_value=('grok', 'luna')), \
                patch.object(model_client, '_run', return_value={'ok': True, 'text': 'proposal'}) as run:
            self.assertTrue(model_client.run_text_prompt('merge', Path.cwd(), prefer_fallback=True)['ok'])
        self.assertEqual('luna', run.call_args.args[0])

    def test_switched_off_engine_is_never_called(self):
        passed = {"ok": True, "engine": "luna", "text": "ok"}
        with patch.object(model_client, "load_engines", return_value=("grok", "luna")), \
             patch.object(model_client, "_disabled", side_effect=lambda e: e == "grok"), \
             patch.object(model_client, "_run", side_effect=[passed]) as run, \
             patch("alerts.notify"):
            result = model_client.run_text_prompt("prompt", Path.cwd())

        self.assertTrue(result["ok"])
        self.assertNotIn("grok", [call.args[0] for call in run.call_args_list])

    def test_claude_rate_limit_markers_and_reset_time_parsed(self):
        err = '{"api_error_type":"rate_limit_error","api_error":"usage_limit_reached","result":"You\'ve hit your 5-hour limit · resets 11:30pm (America/Buenos_Aires)"}'
        self.assertTrue(model_client.is_limit_error(err))
        # 2026-12-08 22:57 -03:00 -> reset at 23:30 -03:00 (+120s buffer)
        from datetime import datetime, timezone, timedelta
        now_ts = datetime(2026, 12, 8, 22, 57, tzinfo=timezone(timedelta(hours=-3))).timestamp()
        reset_ts = model_client.parse_limit_reset(err, now=now_ts)
        expected = datetime(2026, 12, 8, 23, 32, tzinfo=timezone(timedelta(hours=-3))).timestamp()
        self.assertEqual(reset_ts, expected)

    def test_billing_outage_cools_engine_for_24_hours(self):
        err = "Claude Code can't use your Claude subscription, usually because your plan has ended or a payment is past due"
        self.assertTrue(model_client.is_billing_error(err))
        self.assertTrue(model_client.is_limit_error(err))
        now_ts = 1_797_700_000.0
        self.assertEqual(model_client.parse_limit_reset(err, now=now_ts), now_ts + 24 * 3600)

    def test_kontora_engine_runs_wiki_sborka_with_json_schema_and_wiki_context(self):
        kontora_client = importlib.import_module("kontora_client")
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "scripts" / "razbor").mkdir(parents=True)
            (root / "scripts" / "razbor" / "modeli.py").write_text("")
            config = root / "engine.json"
            config.write_text(json.dumps({
                "engine": "kontora",
                "wiki_context_roots": [str(root)],
                "wiki_context_engines": ["grok", "luna", "haiku", "kontora"],
            }))
            with patch.object(model_client, "CONFIG_PATH", config):
                self.assertEqual(["kontora", "haiku", "luna", "grok"], model_client.engine_chain())
                self.assertTrue(model_client.wiki_context_allowed(root / "proj"))
            seen = {}

            def fake_run(cmd, **kwargs):
                seen["cmd"] = cmd
                seen["schema_exists"] = bool(cmd[-1]) and Path(cmd[-1]).is_file()
                return type("P", (), {
                    "stdout": json.dumps({"ok": True, "text": '{"ok": true}', "model": "agy/gemini-4-hydrogen-low"}),
                    "stderr": "",
                    "returncode": 0,
                })()

            with patch.object(kontora_client, "KONTORA_DIR", root), \
                 patch.object(kontora_client.subprocess, "run", side_effect=fake_run):
                res = model_client._run("kontora", "merge", root, 2, (), json_schema=schema)
            self.assertTrue(res["ok"])
            self.assertEqual("kontora", res["engine"])
            self.assertIn("wiki-sborka", seen["cmd"])
            self.assertTrue(seen["schema_exists"])


if __name__ == "__main__":
    unittest.main()
