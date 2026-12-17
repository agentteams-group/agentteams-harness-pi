"""Regression tests for the idempotent Pi agentDir seed in the worker entrypoint.

The entrypoint seeds ${PI_AGENT_DIR} from /opt/agentteams/pi-template on every
startup. The seed must not revert files owned by the worker or the package API
(installed extensions, settings.json), while template files the agentDir is
missing should still be seeded.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ENTRYPOINT = (
    Path(__file__).resolve().parents[1] / "scripts" / "pi-worker-entrypoint.sh"
)


@unittest.skipIf(os.name == "nt", "requires POSIX bash")
class PiProfileSeedTest(unittest.TestCase):
    def _seed_script(self) -> str:
        source = ENTRYPOINT.read_text(encoding="utf-8")
        step = source.index("# Step 10 [Pi]")
        start = source.index("\ncp -", step) + 1
        end = source.index("export PI_CODING_AGENT_DIR=", start)
        return source[start:end]

    def _run_seed(self, root: Path) -> None:
        command = "\n".join(
            [
                'export PI_AGENT_DIR="%s"' % (root / "worker-home" / ".pi"),
                'TEMPLATE_DIR="%s"' % (root / "pi-template"),
                'mkdir -p "$PI_AGENT_DIR"',
                self._seed_script().replace(
                    "/opt/agentteams/pi-template", "$TEMPLATE_DIR"
                ),
            ]
        )
        result = subprocess.run(
            ["bash", "-e", "-c", command],
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_seed_preserves_installed_extension_and_settings(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            template_pkg = (
                root / "pi-template" / "extensions" / "teamharness-pi"
            )
            template_pkg.mkdir(parents=True)
            (template_pkg / "package.json").write_text(
                '{"name": "agentteams-teamharness-pi", "version": "0.1.0"}\n'
            )
            (template_pkg / "extension.js").write_text("// image baseline\n")
            (template_pkg / "helper.js").write_text("// added by new image\n")
            (root / "pi-template" / "settings.json").write_text("{}\n")

            agent_dir = root / "worker-home" / ".pi"
            installed = agent_dir / "extensions" / "teamharness-pi"
            installed.mkdir(parents=True)
            worker_extension = "// installed or updated by the worker\n"
            worker_settings = (
                '{"packages": ["extensions/teamharness-pi", '
                '"npm:@example/pi-tool"], "theme": "dark"}\n'
            )
            (installed / "extension.js").write_text(worker_extension)
            (agent_dir / "settings.json").write_text(worker_settings)

            self._run_seed(root)

            self.assertEqual(
                (installed / "extension.js").read_text(),
                worker_extension,
                "installed extension files must survive the seed",
            )
            self.assertEqual(
                (agent_dir / "settings.json").read_text(),
                worker_settings,
                "worker settings and package declarations must survive the seed",
            )
            # Missing template files are still seeded (manifest and new file).
            self.assertEqual(
                (installed / "package.json").read_text(),
                '{"name": "agentteams-teamharness-pi", "version": "0.1.0"}\n',
            )
            self.assertEqual(
                (installed / "helper.js").read_text(),
                "// added by new image\n",
            )

    def test_seed_creates_missing_agent_dir(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            template_pkg = (
                root / "pi-template" / "extensions" / "teamharness-pi"
            )
            template_pkg.mkdir(parents=True)
            (template_pkg / "package.json").write_text(
                '{"name": "agentteams-teamharness-pi"}\n'
            )

            self._run_seed(root)

            agent_dir = root / "worker-home" / ".pi"
            self.assertEqual(
                (
                    agent_dir
                    / "extensions"
                    / "teamharness-pi"
                    / "package.json"
                ).read_text(),
                '{"name": "agentteams-teamharness-pi"}\n',
            )


if __name__ == "__main__":
    unittest.main()
