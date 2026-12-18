#!/usr/bin/env python3

import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "scripts/run_claude_isolated.sh"
CONTAINER_ENVIRONMENT = {
    "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://127.0.0.1:4321/credentials",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN": "server-token",
}


def isolated_launch_environment(root: Path) -> dict[str, str]:
    startup = root / "isolate-launch-directory.sh"
    startup.write_text(
        """source() {
  builtin source "$@" || return "$?"
  model_launch_directory() { printf '%s/launch/%s\\n' "$TEST_LAUNCH_ROOT" "$1"; }
}
""",
        encoding="utf-8",
    )
    return {"BASH_ENV": str(startup), "TEST_LAUNCH_ROOT": str(root)}


class RunClaudeIsolatedTest(unittest.TestCase):
    def launch_fixture(self, root, cli_source, *, refuse=False, fail_discard=False):
        action = root / "action"
        bun = action / "bin/bun"
        bun.parent.mkdir(parents=True)
        bun.touch(mode=0o755)
        cli = action / "node_modules/@anthropic-ai/claude-agent-sdk-linux-x64/claude"
        cli.parent.mkdir(parents=True)
        cli.write_text(f"#!{sys.executable}\n{cli_source}", encoding="utf-8")
        cli.chmod(0o755)
        launch_file = root / "launch-env"
        sudo = root / "sudo"
        sudo.write_text(
            """#!/bin/bash
set -euo pipefail
if [[ "$1" == -H ]]; then shift; fi
shift 3
case "$1" in
  mkdir) exit 0 ;;
  mktemp) (umask 077; : > "$LAUNCH_FILE"); printf '%s\\n' "$LAUNCH_FILE"; exit 0 ;;
  /bin/rm) if [[ "$FAIL_DISCARD" == 1 ]]; then exit 1; fi ;;
  /usr/bin/env)
    if [[ "$REFUSE_LAUNCH" == 1 ]]; then
      [[ -f "$LAUNCH_FILE" ]]
      echo 'sudo refused the launch' >&2
      exit 42
    fi ;;
esac
exec "$@"
""",
            encoding="utf-8",
        )
        sudo.chmod(0o755)
        return {
            **CONTAINER_ENVIRONMENT,
            **isolated_launch_environment(root),
            "GITHUB_ACTION_PATH": str(action),
            "LAUNCH_FILE": str(launch_file),
            "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
            "REFUSE_LAUNCH": "1" if refuse else "0",
            "FAIL_DISCARD": "1" if fail_discard else "0",
        }, launch_file

    def test_sudo_refusal_discards_the_environment_file(self):
        with tempfile.TemporaryDirectory() as directory:
            environment, launch_file = self.launch_fixture(
                Path(directory), "raise SystemExit('unexpected model launch')\n", refuse=True
            )
            completed = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", str(WRAPPER)],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

            self.assertEqual(completed.returncode, 42, completed.stderr)
            self.assertIn("sudo refused the launch", completed.stderr)
            self.assertFalse(launch_file.exists())

    def test_forwards_cancel_signals_as_term_and_waits_for_the_child_status(self):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=signum), tempfile.TemporaryDirectory() as directory:
                self.assert_forwards_termination(Path(directory), signum)

    def assert_forwards_termination(self, directory, signum):
        environment, launch_file = self.launch_fixture(
            directory,
            """import os, signal, sys, time

def terminate(*_args):
    print('received TERM', flush=True)
    time.sleep(0.1)
    sys.exit(23)

signal.signal(signal.SIGTERM, terminate)
print(os.getpid(), flush=True)
while True:
    signal.pause()
""",
        )
        with subprocess.Popen(
            ["/bin/bash", "--noprofile", "--norc", str(WRAPPER)],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            text=True,
        ) as process:
            try:
                readable, _, _ = select.select([process.stdout], [], [], 5)
                self.assertTrue(readable, "Claude stub did not start")
                child_pid = int(process.stdout.readline())
                self.assertNotEqual(child_pid, process.pid)
                process.send_signal(signum)
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 23, stderr)
                self.assertEqual(stdout, "received TERM\n")
                self.assertFalse(launch_file.exists())
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_cleanup_failure_fails_an_otherwise_successful_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            environment, _ = self.launch_fixture(Path(directory), "pass\n", fail_discard=True)
            completed = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", str(WRAPPER)],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(completed.returncode, 1, completed.stderr)
            self.assertIn("Claude launch environment could not be removed.", completed.stderr)

    def test_missing_server_token_fails_before_creating_the_launch_file(self):
        with tempfile.TemporaryDirectory() as directory:
            environment, launch_file = self.launch_fixture(Path(directory), "pass\n")
            del environment["AWS_CONTAINER_AUTHORIZATION_TOKEN"]
            completed = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", str(WRAPPER)],
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(completed.returncode, 1, completed.stderr)
            self.assertIn("Claude is missing the AWS credential server token", completed.stderr)
            self.assertFalse(launch_file.exists())

    def test_cli_limit_preserves_arguments_input_results_and_exit_status(self):
        cases = (
            ("success", False, 51, 0),
            ("error_max_turns", True, 21, 0),
            ("error_during_execution", True, 1, 7),
        )
        for subtype, is_error, num_turns, exit_code in cases:
            with self.subTest(subtype=subtype), tempfile.TemporaryDirectory(
                dir=os.environ.get("TMPDIR")
            ) as temp:
                root = Path(temp)
                fake_bin = root / "bin"
                fake_bin.mkdir()
                sudo = fake_bin / "sudo"
                sudo.write_text(
                    """#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "-H" ]]; then shift; fi
[[ "$1" == "-u" && "$2" == "claude-review" && "$3" == "--" ]]
shift 3
exec "$@"
""",
                    encoding="utf-8",
                )
                sudo.chmod(0o755)

                action = root / "action"
                bun = action / "bin/bun"
                bun.parent.mkdir(parents=True)
                bun.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                bun.chmod(0o755)
                cli = action / (
                    "node_modules/@anthropic-ai/claude-agent-sdk-linux-x64/claude"
                )
                cli.parent.mkdir(parents=True)
                capture = root / "cli-input.json"
                result = {
                    "type": "result",
                    "subtype": subtype,
                    "is_error": is_error,
                    "num_turns": num_turns,
                }
                if not is_error:
                    result["structured_output"] = {
                        "comments": [],
                        "summary": "Review completed.",
                    }
                output = json.dumps(result) + "\n"
                cli.write_text(
                    f"#!{sys.executable}\n"
                    "import json, sys\n"
                    f"with open({str(capture)!r}, 'w') as handle:\n"
                    "    json.dump({'args': sys.argv[1:], "
                    "'input': sys.stdin.read()}, handle)\n"
                    f"sys.stdout.write({output!r})\n"
                    f"sys.exit({exit_code})\n",
                    encoding="utf-8",
                )
                cli.chmod(0o755)
                args = [
                    "--output-format", "stream-json",
                    "--input-format", "stream-json",
                    "--model", "test-model",
                    "--json-schema", '{"type": "object"}',
                ]
                prompt = '{"type":"user","message":"Review this diff"}\n'
                completed = subprocess.run(
                    ["bash", str(WRAPPER), *args],
                    env={
                        **os.environ,
                        **CONTAINER_ENVIRONMENT,
                        **isolated_launch_environment(root),
                        "GITHUB_ACTION_PATH": str(action),
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                    },
                    input=prompt,
                    capture_output=True,
                    text=True,
                    check=False,
                )

                self.assertEqual(completed.returncode, exit_code, completed.stderr)
                self.assertEqual(completed.stdout, output)
                self.assertEqual(list((root / "launch/claude-review").iterdir()), [])
                self.assertEqual(
                    json.loads(capture.read_text(encoding="utf-8")),
                    {"args": ["--max-turns", "20", *args], "input": prompt},
                )

    def test_claude_gets_the_credential_server_and_no_aws_keys(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            root = Path(temp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            sudo = fake_bin / "sudo"
            sudo.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "-H" ]]; then shift; fi
[[ "$1" == "-u" && "$2" == "claude-review" && "$3" == "--" ]]
shift 3
exec "$@"
""",
                encoding="utf-8",
            )
            sudo.chmod(0o755)
            action = root / "action"
            bun = action / "bin/bun"
            bun.parent.mkdir(parents=True)
            bun.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            bun.chmod(0o755)
            cli = action / (
                "node_modules/@anthropic-ai/claude-agent-sdk-linux-x64/claude"
            )
            cli.parent.mkdir(parents=True)
            capture = root / "cli-env.json"
            cli.write_text(
                f"#!{sys.executable}\n"
                "import json, os\n"
                f"with open({str(capture)!r}, 'w') as handle:\n"
                "    json.dump(dict(os.environ), handle)\n",
                encoding="utf-8",
            )
            cli.chmod(0o755)

            completed = subprocess.run(
                ["bash", str(WRAPPER)],
                env={
                    **os.environ,
                    **isolated_launch_environment(root),
                    "AWS_ACCESS_KEY_ID": "unused-see-credential-server",
                    "AWS_SECRET_ACCESS_KEY": "unused-see-credential-server",
                    "AWS_SESSION_TOKEN": "session-token",
                    "AWS_BEARER_TOKEN_BEDROCK": "bedrock-bearer-token",
                    "AWS_CONTAINER_AUTHORIZATION_TOKEN": "server-token",
                    "AWS_CONTAINER_CREDENTIALS_FULL_URI": (
                        "http://127.0.0.1:4321/credentials"
                    ),
                    "AWS_REGION": "us-east-1",
                    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "oidc-token",
                    "GITHUB_ACTION_PATH": str(action),
                    "GITHUB_TOKEN": "github-token",
                    "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                },
                input="",
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            environment = json.loads(capture.read_text(encoding="utf-8"))
            self.assertEqual(
                environment["AWS_CONTAINER_CREDENTIALS_FULL_URI"],
                "http://127.0.0.1:4321/credentials",
            )
            self.assertEqual(
                environment["AWS_CONTAINER_AUTHORIZATION_TOKEN"],
                "server-token",
            )
            self.assertEqual(environment["AWS_EC2_METADATA_DISABLED"], "true")
            for name in (
                "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN",
                "AWS_BEARER_TOKEN_BEDROCK",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
                "GITHUB_TOKEN",
            ):
                self.assertNotIn(name, environment)


if __name__ == "__main__":
    unittest.main()
