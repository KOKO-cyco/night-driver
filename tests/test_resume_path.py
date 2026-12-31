import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import night_web


class ResumePathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "alias").mkdir()
        (self.root / "alias/default").write_text("22\n")
        self.system = self.root / "bin"
        self.node(self.system, "12.22.9")
        env = patch.dict(os.environ, PATH=str(self.system), NVM_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def node(self, folder, version):
        folder.mkdir(parents=True, exist_ok=True)
        binary = folder / "node"
        binary.write_text(f"#!/bin/sh\necho v{version}\n")
        binary.chmod(0o755)

    def test_default_version_and_existing_path(self):
        for version in ("22.9.0", "22.23.2", "24.0.0"):
            self.node(self.root / "versions/node" / ("v" + version) / "bin", version)
        expected = self.root / "versions/node/v22.23.2/bin"
        self.assertEqual(night_web.resume_path(), f"{expected}:{self.system}")
        self.node(self.system, "20.0.0")
        self.assertEqual(night_web.resume_path(), str(self.system))

    def test_missing_default_keeps_path(self):
        self.assertEqual(night_web.resume_path(), str(self.system))
        (self.root / "alias/default").unlink()
        self.assertEqual(night_web.resume_path(), str(self.system))

    def test_resume_passes_path_to_systemd(self):
        (self.root / "state.json").write_text('{"phase":"plan"}')
        with patch.object(night_web.driver, "is_running", return_value=False), \
                patch.object(night_web, "resume_path", return_value="/tools:/usr/bin"), \
                patch.object(night_web.subprocess, "run") as launch:
            launch.return_value.returncode = 1
            night_web.resume_team(self.root, "")
            self.assertIn("--setenv=PATH=/tools:/usr/bin", launch.call_args.args[0])
