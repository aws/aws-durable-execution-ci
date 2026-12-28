from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
INTERPRETER = os.environ.get("MODEL_JOB_TEST_PYTHON", sys.executable)
MODEL_USERS = {"codex-review", "codex-triage", "codex-implement", "codex-summary", "claude-review"}
FIXTURE_UID = 424242
assert FIXTURE_UID not in (0, os.getuid())
assert os.environ.get("USER") not in MODEL_USERS

BOOTSTRAP = """
import os
import runpy
import sys
import time
from pathlib import Path
from types import SimpleNamespace

script = Path(sys.argv[1]).absolute()
sys.argv = sys.argv[1:]
sys.path.insert(0, str(script.parent))
if script.name not in ("model_job.py", "run_claude_isolated.py"):
    runpy.run_path(str(script), run_name="__main__")
    raise SystemExit(0)

import model_job
if os.environ.get("WAIT_FOR_SERVER_EXIT"):
    original_starttime = model_job.process_starttime
    def starttime_after_exit(pid):
        deadline = time.monotonic() + 3
        while original_starttime(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        return original_starttime(pid)
    model_job.process_starttime = starttime_after_exit
if os.environ.get("LIVE_SERVER_WITHOUT_IDENTITY"):
    model_job.process_starttime = lambda _: None
if os.environ.get("SHORT_STARTUP"):
    model_job.serve_aws_credentials.STARTUP_TIMEOUT_SECONDS = 0.6
if os.environ.get("SHORT_MODEL"):
    original_run = model_job.Model.run
    def run(self, command, **kwargs):
        command = list(command)
        command[command.index("/usr/bin/timeout") + 3] = "0.2s"
        return original_run(self, command, **kwargs)
    model_job.Model.run = run
if os.environ.get("RECORD_PROBE_TIMEOUTS"):
    original_run_helper = model_job.Cancellation.run
    def run_helper(self, args, **kwargs):
        if "sandbox" in args:
            with (Path(os.environ["FIXTURE_ROOT"]) / "probe-timeouts").open("a") as record:
                record.write(str(kwargs.get("timeout", model_job.HELPER_TIMEOUT)) + "\\n")
        return original_run_helper(self, args, **kwargs)
    model_job.Cancellation.run = run_helper
def getpwnam(user):
    if os.environ.get("FAILURE") == "no-model-user":
        raise KeyError(user)
    return SimpleNamespace(pw_uid=424242)
model_job.pwd = SimpleNamespace(getpwnam=getpwnam)
if os.environ.get("FAILURE") == "stop":
    original = model_job.CredentialServer.stop
    def stop(self, cancel):
        original(self, cancel)
        raise model_job.JobError("Fixture stop failure.")
    model_job.CredentialServer.stop = stop
if os.environ.get("RECORD_OIDC_HANDOFF"):
    original_start = model_job.CredentialServer.start
    def start(self, *args, **kwargs):
        original_start(self, *args, **kwargs)
        names = model_job.serve_aws_credentials.OIDC_REQUEST_ENVIRONMENT
        (Path(os.environ["FIXTURE_ROOT"]) / "runner-oidc").write_text(
            str(any(name in os.environ for name in names))
        )
    model_job.CredentialServer.start = start
if script.name == "model_job.py":
    raise SystemExit(model_job.main())
runpy.run_path(str(script), run_name="__main__")
"""

SUDO = """
import ast
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

root = Path(os.environ["FIXTURE_ROOT"])
failure = os.environ.get("FAILURE", "")
args = sys.argv[1:]
with (root / "sudo.jsonl").open("a") as file:
    file.write(json.dumps(args) + "\\n")
if any(key in os.environ for key in ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")):
    (root / "sudo-oidc").touch()
if any(key in os.environ for key in (
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_CREDENTIAL_EXPIRATION",
)):
    (root / "sudo-aws-keys").touch()
if args[0] == "-H":
    args.pop(0)
if args[0] == "-u":
    user, command = args[1], args[3:]
    assert user in {"codex-review", "codex-triage", "codex-implement", "codex-summary", "claude-review"}
    if command[0] == "/usr/bin/env":
        command = command[2:]
    if command[0] == "/usr/bin/python3":
        code = command[4]
        if "os.kill(-1," in code:
            helper_user, runner_uid, expires, directory, *paths = command[5:]
            assert helper_user == user
            assert runner_uid == str(os.getuid())
            for marker in ("model.pid", "writer.pid"):
                pidfile = root / marker
                if pidfile.exists():
                    try:
                        os.kill(int(pidfile.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if failure == "blocking-model" and (root / "model.pid").exists():
                (root / "sweeping").touch()
                time.sleep(0.3)
            if failure == "slow-cancel-cleanup":
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                (root / "sweeping").write_text("ready")
                time.sleep(4)
            if failure in ("slow-verifier", "signal-verifier"):
                if failure == "signal-verifier":
                    pid = os.fork()
                    if pid:
                        def relay(_signum, _frame):
                            with (root / "term-relayed").open("a") as record:
                                record.write("TERM\\n")
                            os.kill(pid, signal.SIGTERM)
                        signal.signal(signal.SIGTERM, relay)
                        (root / "sudo-verifier.pid").write_text(str(os.getpid()))
                        _, status = os.waitpid(pid, 0)
                        raise SystemExit(os.waitstatus_to_exitcode(status))
                    (root / "verifier.pid").write_text(str(os.getpid()))
                else:
                    time.sleep(0.75)
                # Compile only the wait, unlink and signal handler functions.
                functions = [node for node in ast.parse(code).body
                             if isinstance(node, ast.FunctionDef)
                             and node.name in ("unlink_launch_files", "finish_cleanup", "stop_waiting")]
                launch = Path(paths[0])
                assert launch.is_file()
                started = time.monotonic()
                def processes_running():
                    marker = root / "file-recreated"
                    if not marker.exists():
                        assert not launch.exists()
                        launch.touch()
                        marker.write_text("ready")
                    return True
                scope = {"Path": Path, "time": time, "paths": paths, "launch_directory": "",
                         "processes_running": processes_running, "deadline": float(expires)}
                exec(compile(ast.Module(body=functions, type_ignores=[]), "fixture-cleanup", "exec"), scope)
                signal.signal(signal.SIGTERM, scope["stop_waiting"])
                status = scope["finish_cleanup"]()
                (root / "verifier-result").write_text(json.dumps({
                    "status": status, "started": started, "finished": time.monotonic(),
                    "deadline": float(expires),
                }))
                raise SystemExit(status)
            if failure == "slow-cleanup" and (root / "model.jsonl").exists():
                time.sleep(1.2)
            if failure == "sweep" and user == "claude-review":
                assert (root / "claude-credential-server/port").exists()
            if directory:
                directory = Path(directory)
                if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
                    raise SystemExit(2)
                paths.extend(path for path in directory.glob("env.*") if path.is_file())
            if failure == "discard" and not (root / "failed-discard").exists():
                assert paths and Path(paths[-1]).is_file()
                (root / "failed-discard").touch()
                raise SystemExit(3)
            for path in paths:
                Path(path).unlink(missing_ok=True)
            raise SystemExit(int(failure == "sweep"))
        if "file.write(sys.stdin.buffer.read())" in code:
            if failure == "signal-verifier":
                Path(command[-1]).parent.mkdir(mode=0o700)
                Path(command[-1]).write_text("fixture launch data")
                raise SystemExit(1)
            if failure == "killed-writer":
                Path(command[-1]).parent.mkdir(mode=0o700)
                Path(command[-1]).write_text("fixture launch data")
                writer = subprocess.Popen(["/usr/bin/sleep", "20"])
                (root / "writer.pid").write_text(str(writer.pid))
                os.kill(os.getpid(), signal.SIGKILL)
            if failure == "delayed-writer":
                info = os.fstat(sys.stdin.fileno())
                assert stat.S_ISREG(info.st_mode) and info.st_nlink == 0
                assert os.lseek(sys.stdin.fileno(), 0, os.SEEK_CUR) == 0
                time.sleep(0.3)
                (root / "anonymous-input").touch()
        if "os.execve(command" in code:
            if failure == "launch":
                raise SystemExit(1)
            if failure == "discard":
                raise SystemExit(0)
            if failure == "killed-launch":
                os.kill(os.getpid(), signal.SIGKILL)
            if failure in ("blocking-model", "slow-verifier"):
                (root / "model.pid").write_text(str(os.getpid()))
                signal.pause()
        if "shutil.copyfileobj" in code and failure == "copy":
            raise SystemExit(1)
    if args[3] == "/usr/bin/env":
        command = args[3:]
else:
    command = args
    if command[0] == "install":
        for flag in ("-o", "-g"):
            if flag in command:
                index = command.index(flag)
                del command[index:index+2]
    if command[0] in ("chown", "chmod"):
        (root / "chown-attempted").touch()
        raise SystemExit(0)
    if command[:2] == ["rm", "-rf"] and failure == "remove-output":
        import shutil
        shutil.rmtree(command[-1])
        raise SystemExit(1)
    if command[:2] == ["rm", "-rf"] and failure == "slow-cleanup":
        time.sleep(1.2)
    if command[:2] == ["rm", "-rf"] and failure == "slow-cancel-cleanup":
        time.sleep(1.4)
os.execvp(command[0], command)
"""

SERVER_ENTRY = """
if __name__ == "__main__":
    import io
    import signal

    root = Path(os.environ["FIXTURE_ROOT"])
    if any(key in os.environ for key in (
        "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_CREDENTIAL_EXPIRATION",
    )):
        (root / "server-aws-keys").touch()
    (root / "server.pid").write_text(str(os.getpid()))
    if os.environ.get("FAILURE") == "server":
        print("private upstream response", file=sys.stderr)
        raise SystemExit(1)
    if os.environ.get("FAILURE") == "invalid-port":
        Path(sys.argv[1]).write_text("65536")
        signal.pause()
    if os.environ.get("FAILURE") in ("stubborn-server", "slow-cancel-cleanup"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if os.environ.get("FAILURE") == "blocking-server":
        signal.pause()
    if os.environ.get("FAILURE") == "unreachable-server":
        import socket
        bound = socket.socket()
        bound.bind(("127.0.0.1", 0))
        Path(sys.argv[1]).write_text(str(bound.getsockname()[1]))
        signal.pause()

    def fake_urlopen(request, **kwargs):
        if request.data is None:
            assert request.get_header("Authorization") == "bearer request-token"
            if os.environ.get("FAILURE") == "oidc-timeout":
                (root / "oidc-started").touch()
                signal.pause()
            if os.environ.get("FAILURE") == "oidc-error":
                raise urllib.error.HTTPError(
                    request.full_url, 403, "private failure reason", {},
                    io.BytesIO(b'{"message":"private upstream response"}'),
                )
            if os.environ.get("FAILURE") == "oidc-long-integer":
                response = io.BytesIO(b'{"value":"fixture-oidc","extra":' + b"9" * 4500 + b"}")
                response.status = 200
                return response
            return io.BytesIO(b'{"value":"fixture-oidc"}')
        if os.environ.get("FAILURE") == "sts-error":
            body = "<Error><Code>{}</Code><Message>private upstream response</Message></Error>".format(
                os.environ.get("FIXTURE_STS_CODE", "AccessDenied")
            )
            raise urllib.error.HTTPError(
                request.full_url, 403, "private failure reason", {}, io.BytesIO(body.encode()),
            )
        if os.environ.get("FAILURE") == "sts-encoding":
            body = b'<?xml version="1.0" encoding="unknown-fixture"?><Error><Code>AccessDenied</Code></Error>'
            raise urllib.error.HTTPError(
                request.full_url, 403, "private failure reason", {}, io.BytesIO(body),
            )
        if os.environ.get("FAILURE") == "sts-credential-encoding":
            encoding = os.environ["FIXTURE_STS_ENCODING"]
            response = io.BytesIO(f'<?xml version="1.0" encoding="{encoding}"?><Response>'.encode())
            response.status = 200
            return response
        if os.environ.get("FAILURE") == "sts-expiration-range":
            response = io.BytesIO(b'''<Response><Credentials>
              <AccessKeyId>fixture-access</AccessKeyId>
              <SecretAccessKey>issued-credential</SecretAccessKey>
              <SessionToken>fixture-session</SessionToken>
              <Expiration>0001-01-01T00:00:00+01:00</Expiration>
            </Credentials></Response>''')
            response.status = 200
            return response
        return io.BytesIO(b'''<Response><Credentials>
          <AccessKeyId>fixture-access</AccessKeyId>
          <SecretAccessKey>issued-credential</SecretAccessKey>
          <SessionToken>fixture-session</SessionToken>
          <Expiration>2099-08-22T06:30:00Z</Expiration>
        </Credentials></Response>''')

    class FixtureAudit(CredentialAudit):
        def record(self, credentials):
            super().record(credentials)
            self.path.write_text(os.environ["AUDIT_CONTENT"])

    urllib.request.urlopen = fake_urlopen
    CredentialAudit = FixtureAudit
    raise SystemExit(main())
"""


def wait_file(file: Path) -> str:
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if file.exists() and (content := file.read_text()):
            return content
        time.sleep(0.025)
    raise AssertionError(f"{file.name} was not created")


def process_alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[0] not in ("Z", "X")
    except FileNotFoundError:
        return False


class JobFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {
            **os.environ,
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "FIXTURE_ROOT": str(self.root),
            "MODEL_LAUNCH_ROOT": str(self.root),
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.invalid/oidc",
            "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/TestRole",
            "AWS_ROLE_SESSION_NAME": "test-session",
            "CODEX_BEDROCK_SESSION_POLICY": "{}",
            "AWS_REGION": "us-east-1",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AUDIT_CONTENT": '["issued-credential"]',
            "CODEX_MODEL": "test-model",
            "CODEX_REASONING_EFFORT": "low",
            "TRIAGE_MODEL": "test-model",
            "TRIAGE_REASONING_EFFORT": "low",
            "SUMMARY_MODEL": "test-model",
            "FAILURE": "",
            "GITHUB_OUTPUT": str(self.root / "github-output"),
            "GITHUB_WORKSPACE": str(self.root),
            "REVIEW_PROMPT_PATH": str(self.root / "prompt.txt"),
            "RUNNER_TEMP": str(self.root),
            "TOOLKIT_PATH": str(self.root / "toolkit"),
        }
        self.executable("bin/python3", BOOTSTRAP)
        self.executable("bin/sudo", SUDO)
        self.addCleanup(self.assert_processes_stopped)

    def assert_processes_stopped(self):
        for path in self.root.glob("*.pid"):
            pid = int(path.read_text())
            if process_alive(pid):
                os.kill(pid, signal.SIGKILL)
                self.fail(f"Fixture process for {path.name} did not stop.")

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def executable(self, name, source):
        path = self.write(name, f"#!{INTERPRETER}\n{source}")
        path.chmod(0o755)
        return path

    def toolkit(self, location, validators=()):
        for name in ("model_job.py", "check_runtime_credentials.py", *validators):
            self.write(f"{location}/{name}", (REPO / "scripts" / name).read_text())
        server = (REPO / "scripts/serve_aws_credentials.py").read_text().split(
            '\nif __name__ == "__main__":', 1,
        )[0]
        return self.write(f"{location}/serve_aws_credentials.py", server + SERVER_ENTRY).parent

    def private_toolkit(self):
        toolkit = self.toolkit("private-claude-toolkit")
        toolkit.chmod(0o700)
        shutil.copy2(REPO / "scripts/run_claude_isolated.py", toolkit)
        self.env["CLAUDE_TOOLKIT_DIR"] = str(toolkit)
        self.env["CLAUDE_STATE_DIR"] = str(self.root / "claude-credential-server")
        return toolkit

    def codex_returns(self, raw, status=0, *, log="private model stdout", probe_status=7,
                      first_status=None, first_raw=None, pause=False):
        write_result = f"output.write_text({raw!r})" if raw is not None else "output.unlink(missing_ok=True)"
        if first_raw is not None:
            write_result = f"if first_attempt:\n    output.write_text({first_raw!r})\nelse:\n    {write_result}"
        self.executable(
            "bin/codex",
            f"""
import json
import os
import signal
import sys
from pathlib import Path
root = Path({str(self.root)!r})
if sys.argv[1] == "sandbox":
    with (root / "probes.jsonl").open("a") as file:
        file.write(json.dumps(sys.argv[1:]) + "\\n")
    if "/usr/bin/true" in sys.argv:
        sys.exit({int(probe_status == -1)})
    sys.exit({probe_status})
output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
first_attempt = not (root / "model.jsonl").exists()
with (root / "model.jsonl").open("a") as file:
    file.write(json.dumps([sys.argv[1:], dict(os.environ)]) + "\\n")
{write_result}
print({log!r})
print("private model stderr", file=sys.stderr)
if {pause}:
    signal.pause()
sys.exit({first_status!r} if first_attempt and {first_status is not None} else {status})
""",
        )

    def process(self, args, **env):
        return subprocess.Popen(
            args, cwd=self.root, env={**self.env, **env}, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def run_process(self, args, **env):
        with self.process(args, **env) as process:
            try:
                stdout, stderr = process.communicate(timeout=12)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)

    def run_job(self, toolkit, command, **env):
        return self.run_process([self.root / "bin/python3", toolkit / "model_job.py", command], **env)

    def sudo_commands(self):
        record = self.root / "sudo.jsonl"
        return [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []

    def sweep_count(self):
        return sum(any("os.kill(-1," in arg for arg in call) for call in self.sudo_commands())

    def assert_no_launch_files(self):
        self.assertEqual(list(self.root.glob("model-launch-*/env.*")), [])

    def start_claude(self, **env):
        self.private_toolkit()
        return self.run_job(Path(self.env["CLAUDE_TOOLKIT_DIR"]), "claude-start", **env)

    def stop_claude(self, **env):
        return self.run_job(Path(self.env["CLAUDE_TOOLKIT_DIR"]), "claude-stop", **env)


class ModelJobTest(JobFixture):
    def setUp(self):
        super().setUp()
        self.review_toolkit = self.toolkit(".ai-review-toolkit/scripts")
        self.write("prompt.txt", "Review this change.")
        self.codex_returns('{"summary":"OK","comments":[]}')

    def review(self, **env):
        return self.run_job(self.review_toolkit, "codex-review", **env)

    def test_probe_and_launch_deliver_only_the_allowlist(self):
        result = self.review(AWS_ACCESS_KEY_ID="unused-test-key", GH_TOKEN="unused-test-token")
        self.assertEqual(result.returncode, 0, result)
        token = re.search(r"::add-mask::([a-f0-9]{64})", result.stdout)[1]
        commands = self.sudo_commands()
        argv, model_env = json.loads((self.root / "model.jsonl").read_text())
        self.assertEqual(argv[:3], ["exec", "--skip-git-repo-check", "--cd"])
        self.assertEqual(argv[argv.index("--model") + 1], "test-model")
        self.assertIn('model_reasoning_effort="low"', argv)
        self.assertEqual(model_env["AWS_CONTAINER_AUTHORIZATION_TOKEN"], token)
        self.assertRegex(model_env["AWS_CONTAINER_CREDENTIALS_FULL_URI"], r"^http://127\.0\.0\.1:\d+/credentials$")
        self.assertEqual(set(model_env), {
            "AWS_CONTAINER_AUTHORIZATION_TOKEN", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
            "AWS_EC2_METADATA_DISABLED", "AWS_REGION", "AWS_DEFAULT_REGION", "CODEX_HOME",
            "HOME", "LANG", "LOGNAME", "PATH", "SHELL", "USER",
        })
        self.assertEqual(
            {name: model_env[name] for name in ("HOME", "LANG", "LOGNAME", "SHELL", "USER", "PATH")},
            {"HOME": "/home/codex-review", "LANG": "C.UTF-8", "LOGNAME": "codex-review",
             "SHELL": "/bin/bash", "USER": "codex-review", "PATH": self.env["PATH"]},
        )
        self.assertNotIn(token, str(commands))
        self.assertEqual(self.sweep_count(), 2)
        probes = [json.loads(line) for line in (self.root / "probes.jsonl").read_text().splitlines()]
        self.assertEqual(probes[0][:5], ["sandbox", "--permission-profile", ":read-only", "--cd", str(self.root)])
        self.assertEqual(probes[0][-1], "/usr/bin/true")
        self.assertEqual(probes[1][5:-1], [
            "/usr/bin/curl", "--disable", "--silent", "--noproxy", "*", "--connect-timeout", "2",
            "--max-time", "5",
        ])
        self.assertNotIn(token, str(probes))
        self.assert_no_launch_files()

    def test_sandbox_probe_accepts_only_status_seven(self):
        for status, expected in (
            (0, "network-disabled model tools reached the AWS credential server"),
            (28, "the sandboxed AWS credential server probe exited with status 28"),
            (-1, "the Codex sandbox did not start"),
        ):
            with self.subTest(status=status):
                self.codex_returns("unused", probe_status=status)
                result = self.review()
                self.assertEqual(result.returncode, 1, result)
                self.assertIn(expected, result.stdout)
                self.assertFalse((self.root / "model.jsonl").exists())
                self.assertFalse((self.root / "codex-review-credential-server").exists())
        self.assertEqual(self.sweep_count(), 3)

    def test_oidc_request_variables_go_only_to_the_server_in_start_steps(self):
        for start in (self.review, self.start_claude):
            with self.subTest(step=start.__name__):
                result = start(RECORD_OIDC_HANDOFF="1")
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual((self.root / "runner-oidc").read_text(), "False")
                self.assertFalse((self.root / "sudo-oidc").exists())
        self.assertEqual(self.stop_claude().returncode, 0)

    def test_start_failures_have_fixed_messages_and_remove_state(self):
        for env, expected in (
            ({"AWS_ROLE_ARN": ""}, "AWS_ROLE_ARN is not set in the job environment."),
            ({"ACTIONS_ID_TOKEN_REQUEST_TOKEN": ""}, "ACTIONS_ID_TOKEN_REQUEST_TOKEN is not set in the job environment."),
            ({"FAILURE": "oidc-timeout", "SHORT_STARTUP": "1"},
             "could not get initial AWS role credentials: the request did not finish in time."),
            ({"FAILURE": "server"}, "AWS credential server exited before becoming ready."),
            ({"FAILURE": "invalid-port"}, "AWS credential server returned an invalid port"),
            ({"FAILURE": "unreachable-server"}, "the AWS credential server is not reachable from the runner"),
        ):
            with self.subTest(env=env):
                result = self.review(**env)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn(f"::error::{expected}", result.stdout)
                self.assertNotIn("private upstream response", result.stdout + result.stderr)
                self.assertFalse((self.root / "codex-review-credential-server").exists())

    def test_first_fetch_diagnostics_use_only_call_status_and_allowed_sts_code(self):
        for failure, code, detail in (
            ("oidc-error", "", "GitHub OIDC returned HTTP 403"),
            ("sts-error", "AccessDenied", "AWS STS returned HTTP 403 (AccessDenied)"),
            ("sts-error", "Bad-Code", "AWS STS returned HTTP 403"),
            ("sts-error", "A" * 65, "AWS STS returned HTTP 403"),
            ("sts-error", "Bad\nCode", "AWS STS returned HTTP 403"),
            ("sts-encoding", "", "AWS STS returned HTTP 403"),
        ):
            with self.subTest(failure=failure, code=code):
                result = self.review(FAILURE=failure, FIXTURE_STS_CODE=code)
                self.assertEqual(result.returncode, 1, result)
                annotations = [line for line in result.stdout.splitlines() if line.startswith("::error::")]
                self.assertEqual(annotations, [f"::error::Could not get initial AWS role credentials: {detail}."])
                self.assertEqual(result.stderr, "")
                self.assertNotIn("private", result.stdout)
                self.assertFalse((self.root / "codex-review-credential-server").exists())

    def test_unreadable_sts_credential_response_keeps_http_200(self):
        for encoding in ("unknown-fixture", "UTF-32", "UTF-8"):
            with self.subTest(encoding=encoding):
                result = self.review(FAILURE="sts-credential-encoding", FIXTURE_STS_ENCODING=encoding)
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(
                    [line for line in result.stdout.splitlines() if line.startswith("::error::")],
                    ["::error::Could not get initial AWS role credentials: AWS STS returned HTTP 200."],
                )
                self.assertEqual(result.stderr, "")

    def test_out_of_range_sts_expiration_keeps_http_200(self):
        result = self.review(FAILURE="sts-expiration-range")
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(
            [line for line in result.stdout.splitlines() if line.startswith("::error::")],
            ["::error::Could not get initial AWS role credentials: AWS STS returned HTTP 200."],
        )
        self.assertEqual(result.stderr, "")

    def test_oidc_integer_decode_error_keeps_http_200(self):
        result = self.review(FAILURE="oidc-long-integer", PYTHONINTMAXSTRDIGITS="4300")
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(
            re.sub(r"(?m)^::add-mask::[0-9a-f]{64}\n", "", result.stdout),
            "::error::Could not get initial AWS role credentials: GitHub OIDC returned HTTP 200.\n",
        )
        self.assertEqual(result.stderr, "")

    def test_claude_start_reports_early_exit_and_live_identity_failures_distinctly(self):
        for env, message in (
            ({"FAILURE": "sts-error", "WAIT_FOR_SERVER_EXIT": "1"},
             "Could not get initial AWS role credentials: AWS STS returned HTTP 403 (AccessDenied)."),
            ({"FAILURE": "server", "WAIT_FOR_SERVER_EXIT": "1"},
             "AWS credential server exited before becoming ready."),
            ({"FAILURE": "blocking-server", "LIVE_SERVER_WITHOUT_IDENTITY": "1"},
             "could not read the AWS credential server start time"),
        ):
            with self.subTest(env=env):
                result = self.start_claude(**env)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn(f"::error::{message}\n", result.stdout)
                self.assertEqual(result.stderr, "")
                self.assertFalse(Path(self.env["CLAUDE_STATE_DIR"]).exists())

    def test_cancelled_start_reaps_server_before_readiness(self):
        with self.process(
            [self.root / "bin/python3", self.review_toolkit / "model_job.py", "codex-review"],
            FAILURE="blocking-server",
        ) as process:
            server_pid = int(wait_file(self.root / "server.pid"))
            os.killpg(process.pid, signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 130, (stdout, stderr))
        self.assertFalse(process_alive(server_pid))
        self.assertFalse((self.root / "codex-review-credential-server").exists())
        self.assertEqual(self.sweep_count(), 1)

    def test_cancellation_stops_child_and_server_and_ignores_later_signals(self):
        for signum, group in ((signal.SIGINT, False), (signal.SIGTERM, True), (signal.SIGHUP, True)):
            with self.subTest(signum=signum, group=group):
                (self.root / "model.pid").unlink(missing_ok=True)
                sweep = self.root / "sweeping"
                sweep.unlink(missing_ok=True)
                with self.process(
                    [self.root / "bin/python3", self.review_toolkit / "model_job.py", "codex-review"],
                    FAILURE="blocking-model",
                ) as process:
                    model_pid = int(wait_file(self.root / "model.pid"))
                    if group:
                        os.killpg(process.pid, signum)
                        deadline = time.monotonic() + 3
                        while not sweep.exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue(sweep.exists())
                        os.killpg(process.pid, signal.SIGTERM)
                    else:
                        process.send_signal(signum)
                    stdout, stderr = process.communicate(timeout=6)
                self.assertEqual(process.returncode, 128 + signum, (stdout, stderr))
                self.assertFalse(process_alive(model_pid))
                self.assertFalse(process_alive(int(wait_file(self.root / "server.pid"))))
                self.assertFalse((self.root / "codex-review-credential-server").exists())
                self.assertFalse(list(self.root.glob("codex-review.*")))
                self.assert_no_launch_files()
        self.assertEqual(self.sweep_count(), 3)

    def test_cancelling_an_attempt_sweep_leaves_eight_seconds_for_all_four_stages(self):
        with self.process(
            [self.root / "bin/python3", self.review_toolkit / "model_job.py", "codex-review"],
            FAILURE="slow-cancel-cleanup",
        ) as process:
            wait_file(self.root / "sweeping")
            server_pid = int(wait_file(self.root / "server.pid"))
            started = time.monotonic()
            os.killpg(process.pid, signal.SIGINT)
            stdout, stderr = process.communicate(timeout=8.5)
            elapsed = time.monotonic() - started
        self.assertNotEqual(process.returncode, 0, (stdout, stderr))
        self.assertLess(elapsed, 8.5)
        sweeps = [args for args in self.sudo_commands() if any("os.kill(-1," in arg for arg in args)]
        self.assertEqual(len(sweeps), 2)
        before, after = [float(args[args.index("-c") + 4]) for args in sweeps]
        self.assertLess(after, before)
        self.assertIn("::error::Could not stop processes for the model user.", stdout)
        self.assertFalse(process_alive(server_pid))
        self.assertFalse((self.root / "codex-review-credential-server").exists())
        self.assertFalse(list(self.root.glob("codex-review.*")))

    def test_delayed_dispatch_leaves_time_for_the_final_unlink(self):
        with self.process(
            [self.root / "bin/python3", self.review_toolkit / "model_job.py", "codex-review"],
            FAILURE="slow-verifier",
        ) as process:
            wait_file(self.root / "model.pid")
            self.assertEqual(len(list(self.root.glob("model-launch-*/env.*"))), 1)
            sent_at = time.monotonic()
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=6)
        self.assertEqual(process.returncode, 130, (stdout, stderr))
        self.assertTrue((self.root / "file-recreated").is_file())
        result = json.loads((self.root / "verifier-result").read_text())
        self.assertEqual(result["status"], 1)
        self.assertGreaterEqual(result["started"] - sent_at, 0.75)
        self.assertGreaterEqual(result["finished"], result["deadline"])
        self.assertLess(result["finished"], result["deadline"] + 0.5)
        self.assert_no_launch_files()

    def test_cancellation_during_final_sweep_relays_term_and_reaps_verifier(self):
        with self.process(
            [self.root / "bin/python3", self.review_toolkit / "model_job.py", "codex-review"],
            FAILURE="signal-verifier",
        ) as process:
            sudo_pid = int(wait_file(self.root / "sudo-verifier.pid"))
            verifier_pid = int(wait_file(self.root / "verifier.pid"))
            wait_file(self.root / "file-recreated")
            sent_at = time.monotonic()
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 1, (stdout, stderr))
        self.assertEqual(self.sweep_count(), 1)
        self.assertEqual((self.root / "term-relayed").read_text(), "TERM\n")
        result = json.loads((self.root / "verifier-result").read_text())
        self.assertEqual(result["status"], 1)
        self.assertGreater(result["deadline"], sent_at + 2)
        self.assertLess(result["finished"], sent_at + 2)
        self.assertFalse(process_alive(sudo_pid))
        self.assertFalse(process_alive(verifier_pid))
        self.assert_no_launch_files()
        self.assertFalse((self.root / "codex-review-credential-server").exists())

    def test_killed_launcher_fails_without_retry(self):
        result = self.review(FAILURE="killed-launch")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("::error::Codex could not be launched.", result.stdout)
        self.assertNotIn("::warning::", result.stdout)
        self.assertEqual(self.sweep_count(), 2)
        self.assert_no_launch_files()

    def test_normal_cleanup_allows_commands_to_run_longer_than_one_second(self):
        result = self.review(FAILURE="slow-cleanup")
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue((self.root / "codex-review.json").is_file())
        self.assertEqual(self.sweep_count(), 2)
        self.assertFalse(any(path.is_dir() for path in self.root.glob("codex-review.*")))
        self.assert_no_launch_files()

    def test_final_cleanup_removes_the_path_after_attempt_unlink_failure(self):
        result = self.review(FAILURE="discard")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("::error::Codex launch environment could not be removed.", result.stdout)
        self.assertTrue((self.root / "failed-discard").is_file())
        sweeps = [args for args in self.sudo_commands() if any("os.kill(-1," in arg for arg in args)]
        self.assertEqual(len(sweeps), 2)
        self.assertEqual(sweeps[0][-1], sweeps[1][-1])
        self.assert_no_launch_files()
        self.assertFalse((self.root / "codex-review.json").exists())

    def test_killed_sudo_writer_is_swept_and_its_launch_path_is_removed(self):
        result = self.review(FAILURE="killed-writer")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("::error::Could not prepare the model launch environment.", result.stdout)
        self.assertEqual(self.sweep_count(), 1)
        self.assertFalse(process_alive(int(wait_file(self.root / "writer.pid"))))
        self.assert_no_launch_files()

    def test_delayed_writer_reads_the_full_launch_json_from_an_anonymous_file(self):
        region = "r" * 70_000
        result = self.review(FAILURE="delayed-writer", AWS_DEFAULT_REGION=region)
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue((self.root / "anonymous-input").is_file())
        _, environment = json.loads((self.root / "model.jsonl").read_text())
        self.assertEqual(environment["AWS_DEFAULT_REGION"], region)

    def test_inherited_aws_keys_are_removed_before_the_server_and_helpers(self):
        from scripts.model_job import INHERITED_AWS_KEYS

        result = self.review(**dict.fromkeys(INHERITED_AWS_KEYS, "fixture-inherited-key"))
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse((self.root / "server-aws-keys").exists())
        self.assertFalse((self.root / "sudo-aws-keys").exists())

    def test_both_sandbox_probes_use_the_default_helper_timeout(self):
        from scripts.model_job import HELPER_TIMEOUT

        result = self.review(RECORD_PROBE_TIMEOUTS="1")
        self.assertEqual(result.returncode, 0, result)
        timeouts = (self.root / "probe-timeouts").read_text().splitlines()
        self.assertEqual(timeouts, [str(HELPER_TIMEOUT)] * 2)

    def test_inline_launcher_removes_file_on_open_or_exec_failure(self):
        from scripts import model_job
        launch = self.root / "launch-env"
        for failure in ("open", "exec"):
            with self.subTest(failure=failure):
                if failure == "open":
                    launch.symlink_to(self.root / "missing")
                else:
                    launch.write_text("{}")
                result = self.run_process([
                    INTERPRETER, "-I", "-S", "-c", model_job.LAUNCH_MODEL,
                    launch, self.root / "missing",
                ])
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(launch.is_symlink())
                self.assertFalse(launch.exists())

    def test_stop_checks_identity_and_removes_private_state(self):
        result = self.start_claude()
        self.assertEqual(result.returncode, 0, result)
        state = Path(self.env["CLAUDE_STATE_DIR"])
        metadata = json.loads((state / "server.json").read_text())
        self.assertTrue(process_alive(metadata["pid"]))
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        for path in state.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
        self.assertFalse(Path(self.env["GITHUB_OUTPUT"]).exists())
        self.assertEqual(result.stdout, f"::add-mask::{metadata['token']}\n")
        launch_file = self.write("model-launch-claude-review/env.fixture", "fixture")
        result = self.stop_claude()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(launch_file.exists())
        self.assertFalse(state.exists())
        self.assertFalse(process_alive(metadata["pid"]))

    def test_stop_checks_argv_and_starttime_before_signaling(self):
        toolkit = self.private_toolkit()
        state = Path(self.env["CLAUDE_STATE_DIR"])
        with subprocess.Popen(["/usr/bin/sleep", "20"]) as child:
            try:
                starttime = Path(f"/proc/{child.pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
                for identity, expected in ((starttime, 1), (str(int(starttime) + 1), 0)):
                    with self.subTest(expected=expected):
                        self.write("claude-credential-server/server.json", json.dumps({
                            "pid": child.pid, "starttime": identity, "token": "fixture",
                        }))
                        result = self.run_job(toolkit, "claude-stop")
                        self.assertEqual(result.returncode, expected, result)
                        self.assertIsNone(child.poll())
                        self.assertFalse(state.exists())
            finally:
                child.terminate()

    def test_stubborn_detached_server_is_killed(self):
        result = self.start_claude(FAILURE="stubborn-server")
        self.assertEqual(result.returncode, 0, result)
        result = self.stop_claude()
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(process_alive(int(wait_file(self.root / "server.pid"))))

    def test_claude_stop_removes_state_and_launch_file_after_failed_sweep(self):
        self.assertEqual(self.start_claude().returncode, 0)
        pid = int(wait_file(self.root / "server.pid"))
        execution = self.write("claude-execution-output.json", "[]")
        launch = self.write("model-launch-claude-review/env.fixture", "fixture")
        saved = self.write("claude-review.json", "{}")
        result = self.stop_claude(FAILURE="sweep")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("Could not stop processes for the model user.", result.stdout)
        self.assertEqual(self.sweep_count(), 1)
        self.assertFalse(process_alive(pid))
        self.assertFalse(Path(self.env["CLAUDE_STATE_DIR"]).exists())
        self.assertFalse(execution.exists())
        self.assertFalse(launch.exists())
        self.assertTrue(saved.exists())

    def test_claude_stop_skips_sweep_if_the_model_user_is_absent(self):
        self.assertEqual(self.start_claude().returncode, 0)
        pid = int(wait_file(self.root / "server.pid"))
        result = self.stop_claude(FAILURE="no-model-user")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.sweep_count(), 0)
        self.assertFalse(process_alive(pid))
        self.assertFalse(Path(self.env["CLAUDE_STATE_DIR"]).exists())

    def test_launch_guard_refuses_runner_uid_without_calling_sudo(self):
        from scripts import model_job as module
        with patch.object(module.os, "getuid", return_value=FIXTURE_UID), patch.object(
            module.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=FIXTURE_UID),
        ):
            with patch.object(module, "cleanup_command") as command:
                with self.assertRaises(module.JobError):
                    module.cleanup_model_user("fixture-user", SimpleNamespace(signum=0, cleanup_limit=lambda: lambda: 0))
                command.assert_not_called()

    def test_copy_distinguishes_readable_absent_and_invalid_paths(self):
        from scripts import model_job
        source = self.write("regular", "model output")
        destination = self.root / "checked-copy"
        (self.root / "dangling").symlink_to(self.root / "missing")
        os.mkfifo(self.root / "pipe")
        def run(args, **kwargs):
            return subprocess.run(args, env=self.env, stderr=subprocess.DEVNULL, timeout=2, **kwargs).returncode
        model = SimpleNamespace(user="codex-review", cancel=SimpleNamespace(run=run))
        for path, expected in (
            (source, 0), (self.root / "missing", 3), (self.root / "dangling", 1), (self.root / "pipe", 1),
        ):
            with self.subTest(path=path.name):
                self.assertEqual(model_job.copy_model_output(model, path, destination), expected)
                self.assertEqual(destination.exists(), expected == 0)
                if expected == 0:
                    self.assertEqual(destination.read_bytes(), source.read_bytes())
                    self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
                    destination.unlink()

    def test_helper_stops_its_process_group_on_timeout_and_cancellation(self):
        descendant = self.write("descendant.py", """
import os
import signal
import sys
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()))
signal.pause()
""")
        helper = self.write("helper.py", """
import signal
import subprocess
import sys
subprocess.Popen([sys.executable, *sys.argv[1:]])
signal.pause()
""")
        supervisor = self.write("supervisor.py", """
import subprocess
import sys
sys.path.insert(0, sys.argv[1])
from model_job import Cancellation, Cancelled
try:
    Cancellation().run([sys.executable, *sys.argv[3:]], timeout=float(sys.argv[2]))
except Cancelled as error:
    raise SystemExit(error.status)
except subprocess.TimeoutExpired:
    raise SystemExit(4)
""")
        marker = self.root / "descendant.pid"
        for term in (False, True):
            with self.subTest(cancellation=term):
                marker.unlink(missing_ok=True)
                with self.process([
                    INTERPRETER, supervisor, self.review_toolkit, "8" if term else "1.5",
                    helper, descendant, marker,
                ]) as process:
                    pid = int(wait_file(marker))
                    if term:
                        os.killpg(process.pid, signal.SIGINT)
                    stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 130 if term else 4, (stdout, stderr))
                deadline = time.monotonic() + 1
                while process_alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(process_alive(pid))


class CleanupTest(unittest.TestCase):
    def test_cancelled_claude_toolkit_copy_writes_no_path_and_leaves_no_directory(self):
        from scripts import model_job

        with tempfile.TemporaryDirectory() as tmp, patch.object(model_job.signal, "signal"):
            root = Path(tmp)
            output = root / "github-output"
            cancel = model_job.Cancellation()
            cancel.receive(signal.SIGINT, None)
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                with self.assertRaises(model_job.Cancelled) as raised:
                    model_job.stage_claude_toolkit(root, cancel)
            self.assertEqual(raised.exception.status, 130)
            self.assertFalse(output.exists())
            self.assertEqual(list(root.glob("claude-review-toolkit.*")), [])

    def test_each_cleanup_stage_gets_its_own_two_seconds_after_a_signal(self):
        from scripts import model_job

        now = 100.0

        def sleep(seconds):
            nonlocal now
            now += seconds

        clock = SimpleNamespace(monotonic=lambda: now, sleep=sleep)
        with patch.object(model_job, "time", clock), patch.object(model_job.signal, "signal"):
            cancel = model_job.Cancellation()
            first_stage = cancel.cleanup_limit()
            self.assertEqual(first_stage(), 110)
            now = 101
            cancel.receive(signal.SIGINT, None)
            self.assertFalse(model_job.wait_until(lambda: False, first_stage))
            self.assertEqual(now, 103)
            cancel.receive(signal.SIGTERM, None)
            for expected in (105, 107, 109):
                self.assertFalse(model_job.wait_until(lambda: False, cancel.cleanup_limit()))
                self.assertEqual(now, expected)
            self.assertEqual(cancel.signum, signal.SIGINT)

    def test_cleanup_attempts_every_stage_once_in_order_preserving_first_error(self):
        from scripts import model_job

        calls = []
        first = PermissionError("fixture model stage failed")

        def fail(name, error):
            calls.append(name)
            raise error

        job = SimpleNamespace(
            name="codex-review", cancel=SimpleNamespace(cleanup_limit=lambda: lambda: 0),
            output_dir=Path("/fixture"),
            model=SimpleNamespace(cleanup=lambda: fail("sweep", first)),
            server=SimpleNamespace(stop=lambda _: fail("server", OSError())),
        )
        with patch.object(model_job, "cleanup_command", side_effect=lambda *_: calls.append("output") or 1):
            self.assertIs(model_job.CodexJob.cleanup(job), first)
        self.assertEqual(calls, ["sweep", "server", "output"])

    def test_sudo_helper_shutdown_signals_only_the_leader(self):
        from scripts import model_job

        child = SimpleNamespace(args=["sudo", "install"])
        with patch.object(model_job.signal, "signal"), patch.object(
            model_job.subprocess, "Popen", return_value=child,
        ), patch.object(model_job.Cancellation, "wait", side_effect=subprocess.TimeoutExpired(
            child.args, 1,
        )), patch.object(model_job, "stop_helper") as stop:
            with self.assertRaises(subprocess.TimeoutExpired):
                model_job.Cancellation().run(child.args, timeout=1)
        stop.assert_called_once_with(child, leader_only=True)
