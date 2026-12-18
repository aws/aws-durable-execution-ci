#!/usr/bin/env python3

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread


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
        "starttime": "$AWS_CREDENTIAL_SERVER_STARTTIME",
        "uri": "$AWS_CREDENTIAL_SERVER_URI",
        "token": "$AWS_CREDENTIAL_SERVER_TOKEN",
        "audit": "$AWS_CREDENTIAL_SERVER_AUDIT",
        "still_set": sys.argv[2:],
    },
    open(sys.argv[1], "w"),
)
EOF
"""

# The harness that every job's cleanup trap stands for: a failed start still
# stops the server and deletes its directory.
TRAP_HARNESS = """
set -euo pipefail
source "$SCRIPT"
trap stop_aws_credential_server EXIT
start_aws_credential_server "$STATE_DIR" "$@"
"""

# A later step, such as the Claude review's stop step, stops a server that
# another shell started.
STOP_HARNESS = """
set -euo pipefail
source "$SCRIPT"
stop_aws_credential_server "$SERVER_PID" "$STATE_DIR" "$SERVER_STARTTIME"
"""

LAUNCH_HARNESS = """
set -euo pipefail
source "$SCRIPT"
model_launch_directory() { printf '%s/launch/%s\\n' "$FIXTURE_DIR" "$1"; }
"""


def write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def starttime(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]


class StartAwsCredentialServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls.jsonl"
        self.sudo_calls = self.root / "sudo.jsonl"
        write_executable(
            self.bin / "sudo",
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(self.sudo_calls)!r}, 'a') as calls:\n"
            "    calls.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "assert sys.argv[1] == '-u' and sys.argv[3] == '--'\n"
            "os.execvp(sys.argv[4], sys.argv[4:])\n",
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
        """sandbox: blocks, reaches, times out, or breaks."""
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
            "if mode == 'timeout':\n"
            "    sys.exit(28)\n"
            "os.execv(command[0], command)\n",
        )
        return codex

    def start(
        self,
        *arguments: str,
        harness: str = HARNESS,
        extra_environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        environment = {
            **os.environ,
            **SERVER_ENVIRONMENT,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FIXTURE_DIR": str(self.root),
            "RESULT": str(self.result),
            "SCRIPT": str(SCRIPT),
            "STATE_DIR": str(self.state_dir),
            "UNSET_AFTER_START": " ".join(UNSET_AFTER_START),
            **(extra_environment or {}),
        }
        completed = subprocess.run(
            ["bash", "-c", harness, "harness", *arguments],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=12,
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
        openssl_env = self.root / "openssl-env.json"
        inspected_names = (*UNSET_AFTER_START, "aws_access_key_id", "AWS_REGION")
        write_executable(
            self.bin / "openssl",
            f"#!{sys.executable}\n"
            "import json, os\n"
            f"with open({str(openssl_env)!r}, 'w') as output:\n"
            f"    json.dump({{name: os.environ[name] for name in {inspected_names!r} "
            "if name in os.environ}, output)\n"
            "print('a' * 64)\n",
        )

        completed = self.start(
            "codex-review",
            str(codex),
            "/work",
            "--permission-profile",
            ":read-only",
            extra_environment={"aws_access_key_id": "previous-value"},
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(self.result.read_text(encoding="utf-8"))
        self.assertEqual(result["still_set"], [])
        self.assertEqual(result["starttime"], starttime(int(result["pid"])))
        environment = json.loads(openssl_env.read_text(encoding="utf-8"))
        for name in UNSET_AFTER_START:
            self.assertNotIn(name, environment)
        self.assertNotEqual(environment.get("aws_access_key_id"), SERVER_ENVIRONMENT["AWS_ACCESS_KEY_ID"])
        self.assertEqual(environment["AWS_REGION"], SERVER_ENVIRONMENT["AWS_REGION"])
        command_line = Path(f"/proc/{result['pid']}/cmdline").read_bytes()
        for name in UNSET_AFTER_START:
            self.assertNotIn(SERVER_ENVIRONMENT[name].encode(), command_line)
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
        self.assertNotIn(result["token"], self.sudo_calls.read_text())
        for flag in ("--header", "--fail"):
            self.assertNotIn(flag, calls[1]["argv"])
        for flag in ("--connect-timeout", "--max-time"):
            self.assertIn(flag, calls[1]["argv"])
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
            "network-disabled model tools reached the AWS credential server",
            completed.stderr,
        )
        self.assertFalse(self.result.exists())

    def test_http_503_counts_as_reachable_and_neither_probe_sends_a_token(self):
        authorization_headers = []

        class UnavailableHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                authorization_headers.append(self.headers.get("Authorization"))
                self.send_response(503)
                self.end_headers()

            def log_message(self, *_args):
                pass

        codex = self.fake_codex("reaches")
        with HTTPServer(("127.0.0.1", 0), UnavailableHandler) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                completed = self.start(
                    "codex-review", str(codex), "/work", "--permission-profile", ":read-only",
                    harness='source "$SCRIPT"\ncheck_aws_credential_server_unreachable "$@"',
                    extra_environment={
                        "AWS_CREDENTIAL_SERVER_URI": f"http://127.0.0.1:{server.server_port}",
                        "AWS_CREDENTIAL_SERVER_TOKEN": "server-token",
                    },
                )
            finally:
                server.shutdown()
                thread.join()

        self.assertEqual(completed.returncode, 1)
        self.assertIn("network-disabled model tools reached the AWS credential server", completed.stderr)
        self.assertEqual(authorization_headers, [None, None])

    def test_fails_when_the_runner_cannot_reach_the_server(self):
        codex = self.fake_codex("blocks")
        completed = self.start(
            "codex-review", str(codex), "/work", "--permission-profile", ":read-only",
            harness='source "$SCRIPT"\ncheck_aws_credential_server_unreachable "$@"',
            extra_environment={"AWS_CREDENTIAL_SERVER_URI": "http://127.0.0.1:0"},
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn("the AWS credential server is not reachable from the runner", completed.stderr)
        self.assertEqual(self.sandbox_calls(), [])

    def test_fails_on_a_sandbox_probe_status_other_than_seven(self):
        codex = self.fake_codex("timeout")
        completed = self.start(
            "codex-review", str(codex), "/work", "--permission-profile", ":read-only",
            harness=TRAP_HARNESS,
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn("the sandboxed AWS credential server probe exited with status 28", completed.stderr)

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

    def server_is_running(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        # A process that has exited but is not yet reaped is not running.
        status = Path(f"/proc/{pid}/status")
        return not (
            status.exists()
            and "\nState:\tZ" in status.read_text(encoding="utf-8")
        )

    def test_stop_from_another_shell_ends_the_server_and_deletes_its_files(self):
        codex = self.fake_codex("blocks")
        started = self.start(
            "codex-review",
            str(codex),
            "/work",
            "--permission-profile",
            ":read-only",
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertTrue((self.state_dir / "credentials.json").exists())

        stopped = self.start(
            harness=STOP_HARNESS,
            extra_environment={
                "SERVER_PID": str(self.server_pid),
                "SERVER_STARTTIME": json.loads(self.result.read_text())["starttime"],
            },
        )

        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.server_is_running(self.server_pid))

    def test_stop_still_works_after_the_toolkit_moves(self):
        toolkit = self.root / "toolkit"
        toolkit.mkdir()
        for script in (SCRIPT, SCRIPT.with_name("serve_aws_credentials.py")):
            shutil.copyfile(script, toolkit / script.name)
        started = self.start(extra_environment={"SCRIPT": str(toolkit / SCRIPT.name)})
        self.assertEqual(started.returncode, 0, started.stderr)
        moved = toolkit.rename(self.root / "moved-toolkit")

        stopped = self.start(
            harness=STOP_HARNESS,
            extra_environment={
                "SCRIPT": str(moved / SCRIPT.name),
                "SERVER_PID": str(self.server_pid),
                "SERVER_STARTTIME": json.loads(self.result.read_text())["starttime"],
            },
        )

        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertFalse(self.server_is_running(self.server_pid))
        self.assertFalse(self.state_dir.exists())

    def test_stop_treats_a_zombie_as_gone(self):
        self.state_dir.mkdir()
        with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            stopped = self.start(
                harness=STOP_HARNESS.replace(
                    'source "$SCRIPT"',
                    'source "$SCRIPT"\nprocess_has_argument() { exit 90; }\nkill() { exit 91; }',
                ),
                extra_environment={
                    "SERVER_PID": str(process.pid),
                    "SERVER_STARTTIME": starttime(process.pid),
                },
            )
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            self.assertFalse(self.state_dir.exists())

    def test_a_failed_start_ends_the_server_and_deletes_its_files(self):
        codex = self.fake_codex("reaches")

        completed = self.start(
            "codex-review",
            str(codex),
            "/work",
            "--permission-profile",
            ":read-only",
            harness=TRAP_HARNESS,
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn(
            "network-disabled model tools reached the AWS credential server",
            completed.stderr,
        )
        self.assertFalse(self.state_dir.exists())
        if self.server_pid is not None:
            self.assertFalse(self.server_is_running(self.server_pid))

    def test_start_reaps_the_child_before_returning_a_failure(self):
        fake_server = self.root / "serve_aws_credentials.py"
        fake_server.write_text(
            "import sys, time\n"
            "from pathlib import Path\n"
            "Path(sys.argv[1]).write_text('invalid port')\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        diagnostics = {
            "starttime": "could not read the AWS credential server start time",
            "port": "AWS credential server returned an invalid port",
        }
        for failure, diagnostic in diagnostics.items():
            with self.subTest(failure=failure):
                completed = self.start(
                    str(fake_server), failure,
                    harness="""
set -euo pipefail
source "$SCRIPT"
test_server_script="$1"
aws_credential_server_script() { printf '%s\\n' "$test_server_script"; }
if [[ "$2" == starttime ]]; then process_starttime() { return 1; }; fi
if start_aws_credential_server "$STATE_DIR"; then exit 99; fi
[[ ! -e "/proc/$AWS_CREDENTIAL_SERVER_PID" ]]
""",
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertIn(diagnostic, completed.stderr)

    def test_stop_reaps_its_child_without_a_starttime(self):
        self.state_dir.mkdir()
        completed = self.start(
            harness="""
set -euo pipefail
source "$SCRIPT"
sleep 30 </dev/null >/dev/null 2>&1 &
pid=$!
trap 'kill -TERM "$pid" 2>/dev/null || true' EXIT
stop_aws_credential_server "$pid" "$STATE_DIR" ''
[[ ! -e "/proc/$pid" ]]
""",
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(self.state_dir.exists())

    def test_stop_refuses_to_signal_a_matching_external_process_without_identity(self):
        server = SCRIPT.with_name("serve_aws_credentials.py")
        port = self.state_dir / "port"
        for missing in ("recorded", "current"):
            with self.subTest(missing=missing):
                self.state_dir.mkdir()
                command = [sys.executable, "-c", "import time; time.sleep(30)", str(server), str(port)]
                with subprocess.Popen(command) as process:
                    try:
                        harness = STOP_HARNESS
                        recorded = ""
                        if missing == "current":
                            recorded = starttime(process.pid)
                            harness = harness.replace(
                                'source "$SCRIPT"',
                                'source "$SCRIPT"\nprocess_identity() { return 1; }',
                            )
                        stopped = self.start(
                            harness=harness,
                            extra_environment={
                                "SERVER_PID": str(process.pid),
                                "SERVER_STARTTIME": recorded,
                            },
                        )
                        self.assertEqual(stopped.returncode, 1, stopped.stderr)
                        self.assertIn("could not verify the AWS credential server identity", stopped.stderr)
                        self.assertIsNone(process.poll())
                        self.assertFalse(self.state_dir.exists())
                    finally:
                        process.terminate()

    def test_stop_checks_starttime_before_requiring_the_port_argument(self):
        port = str(self.state_dir / "port")
        cases = (
            (f"{port}.other", 0, 1),
            (port, 1, 0),
        )
        for port_arg, time_offset, expected in cases:
            with self.subTest(port=port_arg, time_offset=time_offset):
                self.state_dir.mkdir()
                command = [sys.executable, "-c", "import time; time.sleep(30)", port_arg]
                with subprocess.Popen(command) as process:
                    try:
                        harness = STOP_HARNESS
                        if time_offset:
                            harness = harness.replace(
                                'source "$SCRIPT"',
                                'source "$SCRIPT"\nprocess_has_argument() { exit 90; }',
                            )
                        stopped = self.start(
                            harness=harness,
                            extra_environment={
                                "SERVER_PID": str(process.pid),
                                "SERVER_STARTTIME": str(int(starttime(process.pid)) + time_offset),
                            },
                        )
                        self.assertEqual(stopped.returncode, expected, stopped.stderr)
                        self.assertIsNone(process.poll())
                        self.assertFalse(self.state_dir.exists())
                    finally:
                        process.terminate()

    def test_copy_output_distinguishes_absence_from_read_failure(self):
        source = self.root / "model-output"
        source.write_text("checked bytes", encoding="utf-8")
        dangling = self.root / "dangling-output"
        dangling.symlink_to(self.root / "missing-target")
        fifo = self.root / "fifo-output"
        os.mkfifo(fifo)
        destination = self.root / "copy"
        for path, expected in ((source, 0), (self.root / "missing-output", 3), (dangling, 1), (fifo, 1)):
            with self.subTest(path=path):
                result = self.start(
                    str(path), str(destination),
                    harness='source "$SCRIPT"\ncopy_model_output codex-review "$@"',
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(destination.exists(), expected == 0)
                if expected == 0:
                    self.assertEqual(destination.read_bytes(), source.read_bytes())
                    self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        calls = [json.loads(line) for line in self.sudo_calls.read_text().splitlines()]
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(call[:3] == ["-u", "codex-review", "--"] for call in calls))

    def test_start_fails_on_token_command_error_in_a_conditional_context(self):
        result = self.start(
            harness="""
set -euo pipefail
source "$SCRIPT"
openssl() { printf '%064d\\n' 0; return 1; }
if start_aws_credential_server "$STATE_DIR"; then exit 99; fi
[[ ! -v AWS_CREDENTIAL_SERVER_PID ]]
""",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not generate the AWS credential server token", result.stderr)

    def test_stop_kills_a_child_that_ignores_term_after_interrupted_sleep(self):
        self.state_dir.mkdir()
        ready = self.root / "ready"
        server = self.root / "serve_aws_credentials.py"
        server.write_text(
            "import os, signal, sys, time\n"
            "from pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        try:
            completed = self.start(
                str(server), str(ready),
                harness="""
set -euo pipefail
source "$SCRIPT"
test_script="$1"
aws_credential_server_script() { printf '%s\\n' "$test_script"; }
python3 "$@" "$STATE_DIR/port" </dev/null >/dev/null 2>&1 &
pid=$!
for _ in {1..100}; do
  [[ -s "$2" ]] && break
  sleep 0.01
done
[[ -s "$2" ]]
sleep() { command sleep "$@"; return 1; }
stop_aws_credential_server "$pid" "$STATE_DIR" "$(process_starttime "$pid")"
[[ ! -e "/proc/$pid" ]]
""",
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(self.state_dir.exists())
        finally:
            if ready.exists():
                pid = int(ready.read_text())
                if self.server_is_running(pid):
                    os.kill(pid, 9)

    def test_stop_waits_for_exit_when_argv_disappears_after_term(self):
        self.state_dir.mkdir()
        signals = self.root / "signals"
        completed = self.start(
            harness="""
set -euo pipefail
source "$SCRIPT"
unset SECONDS
SECONDS=0
terminating=false
process_identity() {
  if (( SECONDS == 0 )); then printf 'R 456\\n'; else printf 'Z 456\\n'; fi
}
process_has_argument() { [[ "$terminating" == false ]]; }
kill() { printf '%s\\n' "$1" >> "$SIGNALS"; terminating=true; }
sleep() { SECONDS=$((SECONDS + 1)); }
stop_aws_credential_server 123 "$STATE_DIR" 456
""",
            extra_environment={"SIGNALS": str(signals)},
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(signals.read_text().splitlines(), ["-TERM"])
        self.assertFalse(self.state_dir.exists())

    def test_stop_reports_a_server_that_survives_both_signals(self):
        self.state_dir.mkdir()
        signals = self.root / "signals"
        completed = self.start(
            harness="""
set -euo pipefail
source "$SCRIPT"
is_aws_credential_server() { return 0; }
process_matches_starttime() { return 0; }
kill() { printf '%s\\n' "$1" >> "$SIGNALS"; return 1; }
sleep() { SECONDS=$((SECONDS + 1)); }
stop_aws_credential_server 123 "$STATE_DIR" 456
""",
            extra_environment={"SIGNALS": str(signals)},
        )

        self.assertEqual(completed.returncode, 1)
        self.assertIn("the AWS credential server is still running", completed.stderr)
        self.assertEqual(signals.read_text().splitlines(), ["-TERM", "-KILL"])
        self.assertFalse(self.state_dir.exists())

    def test_model_launcher_passes_only_the_pairs_without_putting_them_in_argv(self):
        token = "server-token=with spaces\nand a newline"
        completed = self.start(
            harness=LAUNCH_HARNESS + """
previous_file=
for _ in 1 2; do
  prepare_model_launch codex-review "AWS_CONTAINER_AUTHORIZATION_TOKEN=$TOKEN" EMPTY=
  env_file="$MODEL_LAUNCH_ENV_FILE"
  [[ "$env_file" == "$FIXTURE_DIR/launch/codex-review/"* ]]
  [[ "$env_file" != "$previous_file" && -O "$env_file" ]]
  [[ "$(stat -c '%a' "$env_file")" == 600 ]]
  "${MODEL_LAUNCH[@]}" /usr/bin/env -0
  [[ ! -e "$env_file" ]]
  previous_file="$env_file"
done
""",
            extra_environment={"TOKEN": token},
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertCountEqual(
            completed.stdout.rstrip("\0").split("\0"),
            [f"AWS_CONTAINER_AUTHORIZATION_TOKEN={token}", "EMPTY=", "_=/usr/bin/env"] * 2,
        )
        for line in self.sudo_calls.read_text().splitlines():
            for argument in json.loads(line):
                self.assertNotIn(token, argument)

    def test_discards_the_environment_file_when_launch_redirection_fails(self):
        completed = self.start(
            harness=LAUNCH_HARNESS + """
trap discard_model_launch EXIT
prepare_model_launch codex-review TOKEN=server-token
path="$MODEL_LAUNCH_ENV_FILE"
if "${MODEL_LAUNCH[@]}" /usr/bin/true < "$STATE_DIR/missing"; then exit 99; fi
[[ -f "$path" ]]
discard_model_launch
[[ ! -e "$path" ]]
""",
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_inner_launcher_removes_file_even_when_open_or_exec_fails(self):
        completed = self.start(
            harness=LAUNCH_HARNESS + """
trap discard_model_launch EXIT
prepare_model_launch codex-review TOKEN=server-token
path="$MODEL_LAUNCH_ENV_FILE"
if "${MODEL_LAUNCH[@]}" "$STATE_DIR/missing"; then exit 99; fi
[[ ! -e "$path" ]]
prepare_model_launch codex-review TOKEN=server-token
path="$MODEL_LAUNCH_ENV_FILE"
ln -sf "$STATE_DIR/missing" "$path"
if "${MODEL_LAUNCH[@]}" /usr/bin/true; then exit 99; fi
[[ ! -L "$path" ]]
""",
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_shared_checker_passes_the_server_token_and_preserves_status(self):
        audit = self.root / "credentials.json"
        result = self.root / "output.txt"
        audit.write_text('["issued-credential"]', encoding="utf-8")
        missing = self.root / "missing.json"
        cases = ((audit, "server-token", 1), (missing, "clean output", 2), (missing, "server-token", 1))
        for path, content, expected in cases:
            with self.subTest(status=expected):
                result.write_text(content, encoding="utf-8")
                completed = self.start(
                    str(result),
                    harness='source "$SCRIPT"\ncheck_model_output "$@"',
                    extra_environment={
                        "AWS_CREDENTIAL_SERVER_AUDIT": str(path),
                        "AWS_CREDENTIAL_SERVER_TOKEN": "server-token",
                    },
                )
                self.assertEqual(completed.returncode, expected, completed.stderr)


if __name__ == "__main__":
    unittest.main()
