import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import pending


class SpawnFlushEnvTests(unittest.TestCase):
    def test_flush_drops_t3_marker_and_keeps_recursion_guard(self):
        project = Path(tempfile.gettempdir())
        with patch.dict("os.environ", {"T3CODE_CLAUDE_CLI": "marker"}), \
                patch.object(pending, "_spawn_orphan", return_value=1) as spawn, \
                patch.object(pending.sys, "platform", "darwin"):
            pending._spawn_flush(project / "context.md", "session", project)
        env = spawn.call_args.args[1]
        self.assertNotIn("T3CODE_CLAUDE_CLI", env)
        self.assertEqual(env["CLAUDE_INVOKED_BY"], "memory_flush")


if __name__ == "__main__":
    unittest.main()
