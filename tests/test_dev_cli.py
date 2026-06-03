from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import dev_cli


class DevCliTests(unittest.TestCase):
    def test_build_local_env_loads_project_dotenv_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / ".env").write_text(
                "STORAGE_ACTIVITIES_BUCKET=local-dev-bucket\nAETHERION_TARGET_HOST=localhost:7233\n",
                encoding="utf-8",
            )

            env = dev_cli.build_local_env({"PATH": "/usr/bin"}, project_root=root)

        self.assertEqual(env["STORAGE_ACTIVITIES_BUCKET"], "local-dev-bucket")
        self.assertEqual(env["AETHERION_TARGET_HOST"], "localhost:7233")
        self.assertEqual(env["PYTHONPATH"], str(root.resolve()))
        self.assertEqual(env["AETHERION_PACKAGES"], '["src"]')

    def test_build_local_env_keeps_existing_env_over_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / ".env").write_text(
                "STORAGE_ACTIVITIES_BUCKET=from-dotenv\n",
                encoding="utf-8",
            )

            env = dev_cli.build_local_env(
                {"PATH": "/usr/bin", "STORAGE_ACTIVITIES_BUCKET": "from-shell"},
                project_root=root,
            )

        self.assertEqual(env["STORAGE_ACTIVITIES_BUCKET"], "from-shell")

    def test_build_local_env_adds_project_root_and_default_packages(self) -> None:
        env = dev_cli.build_local_env({"PATH": "/usr/bin", "PYTHONPATH": "/tmp/existing"})

        self.assertEqual(
            env["PYTHONPATH"],
            os.pathsep.join([str(dev_cli.PROJECT_ROOT), "/tmp/existing"]),
        )
        self.assertEqual(env["AETHERION_PACKAGES"], '["src"]')

    def test_build_local_env_sets_isolated_queue_defaults_for_local_cli_commands(self) -> None:
        env = dev_cli.build_local_env(
            {"PATH": "/usr/bin"},
            cli_args=["run", "--agent"],
        )

        self.assertEqual(env["AETHERION_AGENT_TASK_QUEUE"], dev_cli.LOCAL_AGENT_QUEUE)
        self.assertEqual(env["AETHERION_TOOL_TASK_QUEUE"], dev_cli.LOCAL_TOOL_QUEUE)

        trigger_env = dev_cli.build_local_env(
            {"PATH": "/usr/bin"},
            cli_args=["agent", "DataMiner"],
        )

        self.assertEqual(trigger_env["AETHERION_AGENT_TASK_QUEUE"], dev_cli.LOCAL_AGENT_QUEUE)
        self.assertEqual(trigger_env["AETHERION_TOOL_TASK_QUEUE"], dev_cli.LOCAL_TOOL_QUEUE)

    def test_build_local_env_keeps_explicit_queue_overrides(self) -> None:
        env = dev_cli.build_local_env(
            {
                "PATH": "/usr/bin",
                "AETHERION_AGENT_TASK_QUEUE": "custom-agent",
                "AETHERION_TOOL_TASK_QUEUE": "custom-tool",
            },
            cli_args=["run", "--tool"],
        )

        self.assertEqual(env["AETHERION_AGENT_TASK_QUEUE"], "custom-agent")
        self.assertEqual(env["AETHERION_TOOL_TASK_QUEUE"], "custom-tool")

    def test_build_local_env_preserves_existing_package_config_and_dedupes_root(self) -> None:
        env = dev_cli.build_local_env(
            {
                "AETHERION_PACKAGES": '["custom"]',
                "PYTHONPATH": os.pathsep.join([str(dev_cli.PROJECT_ROOT), "/tmp/existing"]),
            }
        )

        self.assertEqual(env["AETHERION_PACKAGES"], '["custom"]')
        self.assertEqual(
            env["PYTHONPATH"],
            os.pathsep.join([str(dev_cli.PROJECT_ROOT), "/tmp/existing"]),
        )

    @patch("src.dev_cli.importlib.util.find_spec", return_value=None)
    @patch("src.dev_cli.shutil.which", return_value="/opt/homebrew/bin/aetherion")
    @patch("src.dev_cli.os.execvpe")
    def test_main_execs_aetherion_binary_with_bootstrapped_env(
        self,
        execvpe_mock,
        which_mock,
        _find_spec_mock,
    ) -> None:
        with patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True):
            dev_cli.main(["run", "--agent"])

        which_mock.assert_called_once_with("aetherion", path="/usr/bin")
        execvpe_mock.assert_called_once()
        binary, argv, env = execvpe_mock.call_args[0]
        self.assertEqual(binary, "/opt/homebrew/bin/aetherion")
        self.assertEqual(argv, ["/opt/homebrew/bin/aetherion", "run", "--agent"])
        self.assertEqual(env["AETHERION_PACKAGES"], '["src"]')
        self.assertEqual(env["PYTHONPATH"], str(dev_cli.PROJECT_ROOT))
        self.assertEqual(env["AETHERION_AGENT_TASK_QUEUE"], dev_cli.LOCAL_AGENT_QUEUE)
        self.assertEqual(env["AETHERION_TOOL_TASK_QUEUE"], dev_cli.LOCAL_TOOL_QUEUE)


if __name__ == "__main__":
    unittest.main()
