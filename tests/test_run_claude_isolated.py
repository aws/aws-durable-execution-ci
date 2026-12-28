from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path

from test_model_job import JobFixture, process_alive, wait_file


class RunClaudeIsolatedTest(JobFixture):
    def setUp(self):
        super().setUp()
        started = self.start_claude()
        self.assertEqual(started.returncode, 0, started)
        self.addCleanup(self.assert_stop)
        self.env.update(
            GITHUB_ACTION_PATH=str(self.root / "action"),
            AWS_ACCESS_KEY_ID="fixture-access",
            AWS_SECRET_ACCESS_KEY="fixture-key",
            GH_TOKEN="fixture-github",
            CLAUDE_CODE_USE_BEDROCK="1",
        )
        self.executable("action/bin/bun", "pass\n")
        self.cli = "action/node_modules/@anthropic-ai/claude-agent-sdk-linux-x64/claude"
        self.wrapper = [
            self.root / "bin/python3",
            Path(self.env["CLAUDE_TOOLKIT_DIR"]) / "run_claude_isolated.py",
        ]

    def assert_stop(self):
        stopped = self.stop_claude()
        self.assertEqual(stopped.returncode, 0, stopped)

    def test_cli_gets_allowlisted_environment_arguments_and_stdin(self):
        self.executable(self.cli, """
import json
import os
import sys
print(json.dumps({"args": sys.argv[1:], "env": dict(os.environ), "input": sys.stdin.read()}))
print("private CLI stderr", file=sys.stderr)
sys.exit(17)
""")
        result = subprocess.run(
            [*self.wrapper, "--model", "model name", "--no-session-persistence"],
            input="fixture stdin\n", env=self.env, cwd=self.root, text=True,
            capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 17, result)
        output = json.loads(result.stdout)
        self.assertEqual(output["args"], [
            "--max-turns", "20", "--model", "model name", "--no-session-persistence",
        ])
        self.assertEqual(output["input"], "fixture stdin\n")
        self.assertEqual(result.stderr, "")
        state = Path(self.env["CLAUDE_STATE_DIR"])
        self.assertEqual((state / "claude.log").read_text(), "private CLI stderr\n")
        token = json.loads((state / "server.json").read_text())["token"]
        env = output["env"]
        self.assertEqual(env["AWS_CONTAINER_AUTHORIZATION_TOKEN"], token)
        self.assertEqual(env["AWS_CONTAINER_CREDENTIALS_FULL_URI"],
                         f"http://127.0.0.1:{(state / 'port').read_text()}/credentials")
        self.assertEqual(set(env), {
            "AWS_CONTAINER_AUTHORIZATION_TOKEN", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
            "AWS_EC2_METADATA_DISABLED", "AWS_REGION", "AWS_DEFAULT_REGION", "CLAUDE_CODE_USE_BEDROCK",
            "HOME", "LANG", "LOGNAME", "PATH", "SHELL", "TMPDIR", "USER",
        })
        self.assertEqual(
            {name: env[name] for name in ("HOME", "LANG", "LOGNAME", "SHELL", "USER", "PATH")},
            {"HOME": "/home/claude-review", "LANG": "C.UTF-8", "LOGNAME": "claude-review",
             "SHELL": "/bin/bash", "USER": "claude-review",
             "PATH": f"{self.root / 'action/bin'}:/usr/local/bin:/usr/bin:/bin"},
        )
        self.assertNotIn(token, str(self.sudo_commands()))
        self.assertEqual(self.sweep_count(), 1)
        self.assert_no_launch_files()

    def test_wrapper_clears_all_inherited_aws_keys_before_sudo(self):
        from scripts.model_job import INHERITED_AWS_KEYS

        self.executable(self.cli, "pass\n")
        result = self.run_process(self.wrapper, **dict.fromkeys(INHERITED_AWS_KEYS, "fixture-inherited-key"))
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue(any("test" in args for args in self.sudo_commands()))
        self.assertFalse((self.root / "sudo-aws-keys").exists())

    def test_cancellation_uses_the_shared_sweep_and_returns_cli_status(self):
        marker = self.root / "model.pid"
        self.executable(self.cli, f"""
import os
import signal
import sys
from pathlib import Path
signal.signal(signal.SIGTERM, lambda *_: sys.exit(23))
Path({str(marker)!r}).write_text(str(os.getpid()))
signal.pause()
""")
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signum=signum):
                marker.unlink(missing_ok=True)
                with self.process(self.wrapper) as wrapper:
                    pid = int(wait_file(marker))
                    os.killpg(wrapper.pid, signum)
                    stdout, stderr = wrapper.communicate(timeout=6)
                self.assertEqual(wrapper.returncode, 137, (stdout, stderr))
                self.assertFalse(process_alive(pid))
                self.assert_no_launch_files()
        self.assertEqual(self.sweep_count(), 3)

    def test_uses_sweep_if_cli_ignores_term(self):
        marker = self.root / "model.pid"
        self.executable(self.cli, f"""
import os
import signal
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path({str(marker)!r}).write_text(str(os.getpid()))
signal.pause()
""")
        with self.process(self.wrapper) as wrapper:
            pid = int(wait_file(marker))
            wrapper.send_signal(signal.SIGTERM)
            stdout, stderr = wrapper.communicate(timeout=6)
        self.assertEqual(wrapper.returncode, 137, (stdout, stderr))
        self.assertFalse(process_alive(pid))
        self.assertEqual(self.sweep_count(), 1)
        self.assert_no_launch_files()

    def test_launch_refusal_removes_the_launch_file_in_the_wrapper(self):
        self.executable(self.cli, "pass\n")
        result = self.run_process(self.wrapper, FAILURE="launch")
        self.assertEqual(result.returncode, 1, result)
        self.assert_no_launch_files()
        self.assertEqual(self.sweep_count(), 1)

    def test_always_stop_removes_paths_left_by_failed_wrapper_cleanup(self):
        self.executable(self.cli, "pass\n")
        result = self.run_process(self.wrapper, FAILURE="discard")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("::error::Claude launch environment could not be removed.", result.stderr)
        self.assertTrue(list(self.root.glob("model-launch-*/env.*")))
        stopped = self.stop_claude()
        self.assertEqual(stopped.returncode, 0, stopped)
        self.assert_no_launch_files()

    def test_missing_server_token_fails_before_preparing_launch(self):
        self.executable(self.cli, "pass\n")
        state = Path(self.env["CLAUDE_STATE_DIR"])
        path = state / "server.json"
        saved = path.read_text()
        metadata = json.loads(saved)
        try:
            metadata["token"] = ""
            path.write_text(json.dumps(metadata))
            result = self.run_process(self.wrapper)
            self.assertEqual(result.returncode, 1, result)
            self.assertIn("Claude is missing the AWS credential server token", result.stderr)
            self.assertFalse((self.root / "model-launch-claude-review").exists())
        finally:
            path.write_text(saved)
