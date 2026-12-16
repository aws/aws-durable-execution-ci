#!/usr/bin/env python3

import json
import os
import stat
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts/start_aws_credential_server.sh"

SERVER_ENVIRONMENT = {
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.invalid/oidc",
    "AWS_ACCESS_KEY_ID": "ASIATESTACCESS",
    "AWS_CREDENTIAL_EXPIRATION": "2099-08-22T06:30:00Z",
    "AWS_REGION": "us-east-1",
    "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/TestRole",
    "AWS_ROLE_SESSION_NAME": "codex-test-session",
    "AWS_SECRET_ACCESS_KEY": "test-secret",
    "AWS_SESSION_TOKEN": "test-session",
    "CODEX_BEDROCK_SESSION_POLICY": '{"Version":"2012-10-17","Statement":[]}',
}
UNSET_AFTER_START = (
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "AWS_ACCESS_KEY_ID",
    "AWS_CREDENTIAL_EXPIRATION",
    "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "CODEX_BEDROCK_SESSION_POLICY",
)

# The harness starts the server, reports what the caller can see, and leaves
# the server running so the test can query it.
HARNESS = """
set -euo pipefail
source "$SCRIPT"
start_aws_credential_server "$STATE_DIR" "$@"
unset_names=()
for name in $UNSET_AFTER_START; do
  if [[ -n "${!name+x}" ]]; then
    unset_names+=("$name")
  fi
done
python3 - "$RESULT" "${unset_names[@]+"${unset_names[@]}"}" <<EOF
import json, sys
json.dump(
    {
        "pid": "$AWS_CREDENTIAL_SERVER_PID",
        "uri": "$AWS_CREDENTIAL_SERVER_URI",
        "token": "$AWS_CREDENTIAL_SERVER_TOKEN",
        "audit": "$AWS_CREDENTIAL_SERVER_AUDIT",
        "still_set": sys.argv[2:],
    },
    open(sys.argv[1], "w"),
)
EOF
"""


def write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


class StartAwsCredentialServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls.jsonl"
        write_executable(
            self.bin / "sudo",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            '[[ "$1" == "-u" && "$3" == "--" ]]\n'
            "shift 3\n"
            'exec "$@"\n',
        )
        self.state_dir = self.root / "state"
        self.result = self.root / "result.json"
        self.server_pid = None

    def tearDown(self):
        if self.server_pid:
            try:
                os.kill(self.server_pid, 15)
            except ProcessLookupError:
                pass
        self.temp.cleanup()

    def fake_codex(self, sandbox: str) -> Path:
        """sandbox: blocks, reaches, or broken."""
        codex = self.root / "codex"
        write_executable(
            codex,
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            f"with open({str(self.calls)!r}, 'a') as calls:\n"
            "    calls.write(json.dumps({'argv': sys.argv[1:], "
            "'env': dict(os.environ)}) + '\\n')\n"
            "args = sys.argv[1:]\n"
            "assert args[0] == 'sandbox'\n"
            "command = args[args.index('--cd') + 2:]\n"
            f"mode = {sandbox!r}\n"
            "if mode == 'broken':\n"
            "    sys.exit(1)\n"
            "if command == ['/usr/bin/true']:\n"
            "    sys.exit(0)\n"
            "if mode == 'blocks':\n"
            "    sys.exit(7)\n"
            "os.execv(command[0], command)\n",
        )
        return codex

    def start(self, *arguments: str) -> subprocess.CompletedProcess:
        environment = {
            **os.environ,
            **SERVER_ENVIRONMENT,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "RESULT": str(self.result),
            "SCRIPT": str(SCRIPT),
            "STATE_DIR": str(self.state_dir),
            "UNSET_AFTER_START": " ".join(UNSET_AFTER_START),
        }
        completed = subprocess.run(
            ["bash", "-c", HARNESS, "harness", *arguments],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        if self.result.exists():
            self.server_pid = int(
                json.loads(self.result.read_text(encoding="utf-8"))["pid"]
            )
        else:
            pid = subprocess.run(
                ["pgrep", "-f", str(self.state_dir / "port")],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.split()
            self.server_pid = int(pid[0]) if pid else None
        return completed

    def sandbox_calls(self) -> list[dict]:
        if not self.calls.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls.read_text(encoding="utf-8").splitlines()
        ]

    def test_starts_private_server_checks_sandbox_and_unsets_keys(self):
        codex = self.fake_codex("blocks")

        completed = self.start(
            "codex-review",
            str(codex),
            "/work",
            "--permission-profile",
            ":read-only",
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(self.result.read_text(encoding="utf-8"))
        self.assertEqual(result["still_set"], [])
        self.assertRegex(
            result["uri"],
            r"^http://127\.0\.0\.1:[0-9]+/credentials$",
        )
        self.assertRegex(result["token"], r"^[0-9a-f]{64}$")
        self.assertIn(f"::add-mask::{result['token']}", completed.stdout)
        self.assertEqual(
            stat.S_IMODE(self.state_dir.stat().st_mode),
            0o700,
        )
        self.assertEqual(
            Path(result["audit"]),
            self.state_dir / "credentials.json",
        )
        self.assertEqual(
            set(json.loads(Path(result["audit"]).read_text(encoding="utf-8"))),
            {"ASIATESTACCESS", "test-secret", "test-session"},
        )

        request = urllib.request.Request(
            result["uri"],
            headers={"Authorization": result["token"]},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            self.assertEqual(json.load(response)["AccessKeyId"], "ASIATESTACCESS")

        calls = self.sandbox_calls()
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(
                call["argv"][:5],
                ["sandbox", "--permission-profile", ":read-only", "--cd", "/work"],
            )
            self.assertFalse(
                any(name.startswith("AWS_") for name in call["env"]),
                call["env"],
            )
        self.assertEqual(calls[0]["argv"][5:], ["/usr/bin/true"])
        self.assertEqual(calls[1]["argv"][5], "/usr/bin/curl")
        self.assertIn(f"Authorization: {result['token']}", calls[1]["argv"])
        self.assertEqual(calls[1]["argv"][-1], result["uri"])

    def test_fails_when_the_sandbox_reaches_the_server(self):
        codex = self.fake_codex("reaches")

        completed = self.start(
            "codex-review",
            str(codex),
            "/work",
            "--permission-profile",
            ":read-only",
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn(
            "network-disabled model tools reached AWS credentials",
            completed.stderr,
        )
        self.assertFalse(self.result.exists())

    def test_fails_when_the_sandbox_does_not_start(self):
        codex = self.fake_codex("broken")

        completed = self.start(
            "codex-review",
            str(codex),
            "/work",
            "--permission-profile",
            ":read-only",
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn("the Codex sandbox did not start", completed.stderr)
        self.assertEqual(len(self.sandbox_calls()), 1)

    def test_starts_without_a_sandbox_check_when_no_model_user_is_given(self):
        completed = self.start()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.sandbox_calls(), [])
        result = json.loads(self.result.read_text(encoding="utf-8"))
        self.assertEqual(result["still_set"], [])

    def test_rejects_a_partial_sandbox_check_request(self):
        completed = self.start("codex-review")

        self.assertEqual(completed.returncode, 2)
        self.assertIn("usage: start_aws_credential_server", completed.stderr)


if __name__ == "__main__":
    unittest.main()
