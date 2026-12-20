#!/usr/bin/env python3
"""Run the model and credential steps for the reusable workflows."""

from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

if __package__:
    from . import serve_aws_credentials
else:
    import serve_aws_credentials

SCRIPTS = Path(__file__).absolute().parent
PYTHON = "/usr/bin/python3"
QUIET = subprocess.DEVNULL
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
HELPER_TIMEOUT = 600
CLEANUP_TIMEOUT = 10
CANCEL_CLEANUP_TIMEOUT = 2
CLAUDE_USER = "claude-review"
CHECK_FAILED = "Codex output failed the runtime credential check."
SUMMARY_TEXT = re.compile(r"[^\t\n\v\f\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]")
INHERITED_AWS_KEYS = (
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_CREDENTIAL_EXPIRATION",
)
WORKFLOW_REFUSAL = (
    "::error title=Workflow changes are not allowed::"
    "Codex generated changes under .github/workflows, but workflow changes are not allowed "
    "for this request. Post a new `/ai implement --allow-workflow-changes` comment on the issue, "
    "or set the reusable workflow input `allow-workflow-changes: true`, then retry."
)
WORKER_PERMISSIONS = (
    "--config", 'permissions.worker.filesystem={":root"="read",":workspace_roots"="write"}',
    "--config", 'permissions.worker.network.enabled=false',
)
READ_ONLY = ("--permission-profile", ":read-only")

WRITE_LAUNCH_ENV = """
import os
import stat
import sys

path = sys.argv[1]
directory = os.path.dirname(path)
try:
    os.mkdir(directory, 0o700)
except FileExistsError:
    pass
info = os.lstat(directory)
if info.st_uid != os.getuid() or info.st_mode != stat.S_IFDIR | 0o700:
    raise SystemExit(1)
descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "wb") as file:
    file.write(sys.stdin.buffer.read())
"""
LAUNCH_MODEL = """
import json
import os
import sys

path, command, *args = sys.argv[1:]
try:
    file = open(path, "rb")
finally:
    os.unlink(path)
with file:
    environment = json.load(file)
os.execve(command, [command, *args], environment)
"""
CODEX_STATUS = """
import subprocess
import sys

status = subprocess.Popen(sys.argv[1:]).wait()
if status in (125, 126, 127):
    raise SystemExit(1)
raise SystemExit(3 if status else 0)
"""
COPY_OUTPUT = """
import os
import shutil
import stat
import sys

path = sys.argv[1]
try:
    os.lstat(path)
except FileNotFoundError:
    raise SystemExit(3)

with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
        raise SystemExit(1)
    shutil.copyfileobj(source, sys.stdout.buffer)
"""
KILL_USER_PROCESSES = """
import os
import pwd
import signal
import stat
import sys
import time
from pathlib import Path

user, runner_uid, expires, launch_directory, *paths = sys.argv[1:]
deadline = float(expires)

def stop_waiting(_signum, _frame):
    global deadline
    deadline = time.monotonic()

signal.signal(signal.SIGTERM, stop_waiting)
uid = os.getuid()
if uid != os.geteuid() or uid != pwd.getpwnam(user).pw_uid or uid in (0, int(runner_uid)):
    raise SystemExit(1)

def processes_running():
    for entry in Path("/proc").iterdir():
        if time.monotonic() >= deadline:
            return True
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        try:
            lines = (entry / "status").read_bytes().splitlines()
        except (FileNotFoundError, ProcessLookupError):
            continue
        real_uid = next((line.split()[1] for line in lines if line.startswith(b"Uid:")), None)
        state = next((line.split()[1] for line in lines if line.startswith(b"State:")), None)
        if real_uid == str(uid).encode() and state not in (b"Z", b"X"):
            return True
    return False

def unlink_launch_files():
    files = [Path(path) for path in paths]
    if launch_directory:
        directory = Path(launch_directory)
        try:
            info = directory.lstat()
        except FileNotFoundError:
            pass
        else:
            if info.st_uid != uid or info.st_mode != stat.S_IFDIR | 0o700:
                return 2
            for path in directory.glob("env.*"):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if info.st_uid == uid and stat.S_ISREG(info.st_mode):
                    files.append(path)

    status = 0
    for path in files:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            status = 3
    return status

def finish_cleanup():
    unlink_launch_files()
    try:
        while (running := processes_running()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
    finally:
        # A writer can finish creating a file as it dies.
        status = unlink_launch_files()
    return 1 if running else status

try:
    os.kill(-1, signal.SIGKILL)
except ProcessLookupError:
    pass
raise SystemExit(finish_cleanup())
"""


class JobError(Exception):
    def __init__(self, message: str = "", status: int = 1) -> None:
        super().__init__(message)
        self.status = status


class Cancelled(JobError):
    pass


class InitialCredentialError(JobError):
    pass


class Cancellation:
    def __init__(self) -> None:
        self.signum = 0
        self.received_at = float("inf")
        for signum in SIGNALS:
            signal.signal(signum, self.receive)

    def receive(self, signum: int, _frame: object) -> None:
        if not self.signum:
            self.signum = signum
            self.received_at = time.monotonic()

    def check(self) -> None:
        if self.signum:
            raise Cancelled(status=128 + self.signum)

    def cleanup_limit(self) -> Callable[[], float]:
        started = time.monotonic()
        # Each stage gets its own limit, including when a signal arrives during it.
        return lambda: min(
            started + CLEANUP_TIMEOUT, max(started, self.received_at) + CANCEL_CLEANUP_TIMEOUT,
        )

    def wait(self, child: subprocess.Popen, timeout: float = float("inf")) -> int:
        expires = time.monotonic() + timeout

        def deadline() -> float:
            self.check()
            return expires

        if not wait_until(lambda: child.poll() is not None, deadline):
            raise subprocess.TimeoutExpired(child.args, timeout)
        self.check()
        return child.returncode

    def run(self, args: list, *, timeout: float = HELPER_TIMEOUT,
            stdin=QUIET, stdout=QUIET, stderr=QUIET, **kwargs) -> int:
        self.check()
        child = subprocess.Popen(
            args, start_new_session=True, stdin=stdin, stdout=stdout, stderr=stderr, **kwargs,
        )
        try:
            return self.wait(child, timeout)
        except (Cancelled, OSError, subprocess.TimeoutExpired):
            try:
                stop_helper(child, leader_only=args[0] == "sudo")
            except OSError:
                pass
            raise


def wait_until(finished: Callable[[], bool], deadline: Callable[[], float]) -> bool:
    while not finished():
        remaining = deadline() - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))
    return True


def stop_helper(child: subprocess.Popen, *, leader_only: bool) -> None:
    def send(signum: int) -> bool:
        try:
            if leader_only:
                if child.poll() is not None:
                    return False
                child.send_signal(signum)
            else:
                os.killpg(child.pid, signum)
        except ProcessLookupError:
            return False
        return True

    def gone() -> bool:
        child.poll()
        return not send(0)

    if send(signal.SIGTERM):
        grace = time.monotonic() + 0.25
        if not wait_until(gone, lambda: grace):
            send(signal.SIGKILL)
    reaped = time.monotonic() + 0.25
    wait_until(lambda: child.poll() is not None, lambda: reaped)


def cleanup_stages(*stages: Callable[[], None]) -> Exception | None:
    first_error = None
    for stage in stages:
        try:
            stage()
        except Exception as error:
            if first_error is None:
                first_error = error
    return first_error


def private_open(path: Path, mode: str = "wb"):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(descriptor, mode, encoding="utf-8" if mode == "w" else None)


def annotation(message: str) -> None:
    print(f"::error::{message}", flush=True)


def as_user(user: str, *args) -> list:
    return ["sudo", "-u", user, "--", "/usr/bin/env", "-i", *args]


def inline(code: str, *args) -> list:
    return [PYTHON, "-I", "-S", "-c", code, *args]


def cleanup_command(
    args: list, deadline: Callable[[], float], *, term_on_cancel: Callable[[], bool] | None = None,
) -> int:
    child = subprocess.Popen(
        args, stdin=QUIET, stdout=QUIET, stderr=QUIET, start_new_session=True,
    )

    def finished() -> bool:
        nonlocal term_on_cancel
        if child.poll() is not None:
            return True
        if term_on_cancel is not None and term_on_cancel():
            term_on_cancel = None
            child.terminate()
        return False

    if wait_until(finished, deadline):
        return child.returncode
    child.kill()
    child.poll()
    return 1


def model_launch_directory(user: str) -> Path:
    return Path(os.environ.get("MODEL_LAUNCH_ROOT", "/tmp")) / f"model-launch-{user}"


def cleanup_model_user(
    user: str, cancel: Cancellation, *paths: Path,
    launch_directory: Path | None = None, child: subprocess.Popen | None = None,
) -> None:
    initial_signal = cancel.signum
    deadline = cancel.cleanup_limit()
    helper_deadline = deadline() - 0.5
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return
    runner_uid = os.getuid()
    failure = "Could not stop processes for the model user."
    if uid in (0, runner_uid):
        raise JobError(failure)
    args = inline(KILL_USER_PROCESSES, user, str(runner_uid), str(helper_deadline),
                  launch_directory or "", *paths)
    status = cleanup_command(
        as_user(user, *args), deadline, term_on_cancel=lambda: cancel.signum != initial_signal,
    )
    if status == 2:
        raise JobError("Claude launch directory is invalid.")
    if status == 3:
        model_name = "Claude" if user == CLAUDE_USER else "Codex"
        raise JobError(f"{model_name} launch environment could not be removed.")
    if status:
        raise JobError(failure)
    if child is not None and cancel.signum:
        wait_until(lambda: child.poll() is not None, deadline)


class Model:
    def __init__(self, user: str, cancel: Cancellation) -> None:
        self.user = user
        self.cancel = cancel
        self.launch_files: list[Path] = []
        self.child: subprocess.Popen | None = None

    def prepare(self, environment: dict[str, str]) -> None:
        environment = {
            **environment, "HOME": f"/home/{self.user}", "LANG": "C.UTF-8",
            "LOGNAME": self.user, "SHELL": "/bin/bash", "USER": self.user,
        }
        launch_file = model_launch_directory(self.user) / f"env.{secrets.token_hex(16)}"
        self.launch_files.append(launch_file)
        args = as_user(self.user, *inline(WRITE_LAUNCH_ENV, launch_file))
        with tempfile.TemporaryFile() as payload:
            payload.write(json.dumps(environment).encode())
            payload.flush()
            payload.seek(0)
            if self.cancel.run(args, stdin=payload):
                raise JobError("Could not prepare the model launch environment.")

    def run(self, command: list, **kwargs) -> int:
        self.cancel.check()
        args = as_user(self.user, *inline(LAUNCH_MODEL, self.launch_files[-1], *command))
        self.child = subprocess.Popen(args, start_new_session=True, **kwargs)
        return self.cancel.wait(self.child)

    def cleanup(self) -> None:
        cleanup_model_user(self.user, self.cancel, *self.launch_files, child=self.child)


def process_starttime(pid: int) -> str | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return fields[19] if fields[0] not in ("Z", "X") else None


def stop_server_process(send, finished, deadline: Callable[[], float]) -> None:
    if finished():
        return
    send(signal.SIGTERM)
    grace = time.monotonic() + 2
    if wait_until(finished, lambda: min(grace, deadline() - 0.25)):
        return
    send(signal.SIGKILL)
    if not wait_until(finished, deadline):
        raise JobError("the AWS credential server is still running")


class CredentialServer:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.port_file = directory / "port"
        self.audit = directory / "credentials.json"
        self.metadata = directory / "server.json"
        self.child: subprocess.Popen | None = None

    def port(self) -> int:
        raw = self.port_file.read_text(encoding="ascii").strip()
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 5 or not 1 <= int(raw) <= 65535:
            raise JobError("AWS credential server returned an invalid port")
        return int(raw)

    @property
    def uri(self) -> str:
        return f"http://127.0.0.1:{self.port()}/credentials"

    def start(self, cancel: Cancellation, *, detached: bool = False) -> None:
        for name in serve_aws_credentials.OIDC_ENVIRONMENT:
            if name in serve_aws_credentials.OIDC_REQUEST_ENVIRONMENT and not os.environ.get(name):
                raise InitialCredentialError(f"{name} is not set in the job environment.")
            serve_aws_credentials.require_environment(name)
        self.directory.mkdir(mode=0o700)
        self.token = secrets.token_hex(32)
        print(f"::add-mask::{self.token}", flush=True)
        environment = {**os.environ, "CODEX_CREDENTIAL_PROXY_TOKEN": self.token}
        for name in serve_aws_credentials.OIDC_REQUEST_ENVIRONMENT:
            os.environ.pop(name)
        with private_open(self.directory / "server.log") as log:
            self.child = subprocess.Popen(
                [sys.executable, SCRIPTS / "serve_aws_credentials.py", self.port_file, self.audit],
                env=environment,
                stdin=QUIET, stdout=log, stderr=log, start_new_session=True,
            )
        if detached:
            starttime = process_starttime(self.child.pid)
            if starttime is None:
                if self.child.poll() is not None:
                    self.startup_failed()
                raise JobError("could not read the AWS credential server start time")
            with private_open(self.metadata, "w") as file:
                json.dump({"pid": self.child.pid, "starttime": starttime, "token": self.token}, file)

        deadline = time.monotonic() + serve_aws_credentials.STARTUP_TIMEOUT_SECONDS
        while True:
            cancel.check()
            if self.child.poll() is not None:
                self.startup_failed()
            if self.port_file.exists() and self.port_file.stat().st_size:
                self.port()
                return
            if time.monotonic() >= deadline:
                raise InitialCredentialError("could not get initial AWS role credentials: the request did not finish in time.")
            time.sleep(0.1)

    def startup_failed(self) -> None:
        path = self.directory / serve_aws_credentials.STARTUP_FAILURE_FILE
        try:
            failure = json.loads(path.read_bytes())
        except (FileNotFoundError, ValueError):
            failure = {}
        call = failure.get("call") if isinstance(failure, dict) else None
        if call not in (serve_aws_credentials.GITHUB_OIDC, serve_aws_credentials.AWS_STS):
            raise JobError("AWS credential server exited before becoming ready.")
        status, code = failure.get("status"), failure.get("code")
        detail = f"{call} request failed"
        if type(status) is int and 100 <= status <= 599:
            detail = f"{call} returned HTTP {status}"
            if (call == serve_aws_credentials.AWS_STS and isinstance(code, str)
                    and serve_aws_credentials.STS_CODE_PATTERN.fullmatch(code)):
                detail += f" ({code})"
        raise InitialCredentialError(f"Could not get initial AWS role credentials: {detail}.")

    def load(self) -> None:
        self.token = json.loads(self.metadata.read_bytes())["token"]
        if not self.token:
            raise JobError("Claude is missing the AWS credential server token")

    def stop(self, cancel: Cancellation) -> None:
        deadline = cancel.cleanup_limit()
        try:
            if self.child is not None:
                child = self.child
                stop_server_process(child.send_signal, lambda: child.poll() is not None, deadline)
            elif self.metadata.exists():
                self.stop_detached(deadline)
        finally:
            if self.directory.exists():
                shutil.rmtree(self.directory)

    def stop_detached(self, deadline: Callable[[], float]) -> None:
        state = json.loads(self.metadata.read_bytes())
        pid, starttime = state["pid"], state["starttime"]
        if type(pid) is not int or pid < 1:
            raise JobError("invalid AWS credential server PID")
        if not isinstance(starttime, str) or not starttime.isdecimal():
            raise JobError("could not verify the AWS credential server identity")
        def send(signum: int) -> None:
            if process_starttime(pid) != starttime:
                return
            try:
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            except (FileNotFoundError, ProcessLookupError):
                return
            if process_starttime(pid) != starttime:
                return
            if os.fsencode(self.port_file) not in argv:
                raise JobError("could not verify the AWS credential server identity")
            try:
                os.kill(pid, signum)
            except ProcessLookupError:
                pass

        stop_server_process(send, lambda: process_starttime(pid) != starttime, deadline)

    def model_environment(self) -> dict[str, str]:
        return {
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": self.uri,
            "AWS_CONTAINER_AUTHORIZATION_TOKEN": self.token,
            "AWS_EC2_METADATA_DISABLED": "true",
        }

    def check(self, cancel: Cancellation, *paths: Path) -> int:
        return cancel.run(
            [sys.executable, SCRIPTS / "check_runtime_credentials.py", self.audit, *paths],
            env={**os.environ, "AWS_CONTAINER_AUTHORIZATION_TOKEN": self.token},
        )

    def probe(self, model: Model, codex: str, cwd: Path, *options: str) -> None:
        curl = [
            "/usr/bin/curl", "--disable", "--silent", "--noproxy", "*",
            "--connect-timeout", "2", "--max-time", "5", self.uri,
        ]
        if model.cancel.run(curl):
            raise JobError("the AWS credential server is not reachable from the runner")
        probe = as_user(
            model.user, f"HOME=/home/{model.user}", f"PATH={os.environ['PATH']}",
            codex, "sandbox", *options, "--cd", cwd,
        )
        if model.cancel.run([*probe, "/usr/bin/true"]):
            raise JobError("the Codex sandbox did not start")
        status = model.cancel.run([*probe, *curl])
        if status == 0:
            raise JobError("network-disabled model tools reached the AWS credential server")
        if status != 7:
            raise JobError(f"the sandboxed AWS credential server probe exited with status {status}")


def copy_model_output(model: Model, source: Path, destination: Path) -> int:
    status = 1
    try:
        with private_open(destination) as output:
            args = as_user(model.user, *inline(COPY_OUTPUT, source))
            status = model.cancel.run(args, stdout=output)
    except OSError:
        pass
    finally:
        if status:
            destination.unlink(missing_ok=True)
    return status if status in (0, 3) else 1


def read_json(path: Path, *, encoding: str = "utf-8"):
    with path.open(encoding=encoding) as file:
        return json.load(file)


def review_shape(value) -> bool:
    if not isinstance(value, dict) or value.keys() != {"comments", "summary"}:
        return False
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            if "\0" in item:
                return False
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return False
    return True


def write_review(path: Path, value, *, pretty: bool = False) -> None:
    with private_open(path, "w") as file:
        json.dump(value, file, ensure_ascii=False, allow_nan=False, indent=2 if pretty else None,
                  separators=None if pretty else (",", ":"))
        file.write("\n")


class CodexJob:
    def __init__(self, name: str, user: str, state: str, cancel: Cancellation) -> None:
        self.name = name
        self.cancel = cancel
        self.temp = Path(os.environ["RUNNER_TEMP"])
        self.workspace = Path(os.environ["GITHUB_WORKSPACE"])
        self.model = Model(user, cancel)
        self.server = CredentialServer(self.temp / state)
        self.output_dir: Path | None = None
        self.credential_check = ""
        self.codex = shutil.which("codex")
        self.log = self.server.directory / "codex.log"

    def run(self, *args, stdout=QUIET, **kwargs) -> int:
        return self.cancel.run(list(args), stdout=stdout, **kwargs)

    def require_command(self, *args) -> None:
        if self.run(*args):
            raise JobError("Could not prepare the Codex job files.")

    def make_output_dir(self, prefix: str) -> Path:
        self.output_dir = (model_launch_directory(self.model.user).parent
                           / f"{prefix}.{secrets.token_hex(8)}")
        if self.run(*as_user(self.model.user, "/usr/bin/mkdir", "-m", "700", self.output_dir)):
            raise JobError("Could not prepare the Codex output directory.")
        return self.output_dir

    def check(self, *paths: Path) -> bool:
        status = self.server.check(self.cancel, *paths)
        if status == 1:
            self.credential_check = "credential-found"
        if status:
            annotation(CHECK_FAILED)
        return status == 0

    def attempt(self, source: Path, raw: Path, prompt: Path, duration: str,
                command: list, *, kill_after: str = "30s") -> tuple[int, int]:
        environment = {
            **self.server.model_environment(),
            "AWS_REGION": os.environ["AWS_REGION"],
            "AWS_DEFAULT_REGION": os.environ.get("AWS_DEFAULT_REGION", os.environ["AWS_REGION"]),
            "CODEX_HOME": f"/home/{self.model.user}/.codex",
            "PATH": os.environ["PATH"],
        }
        if self.name == "worker":
            environment["GIT_OPTIONAL_LOCKS"] = "0"
        self.model.prepare(environment)
        timeout = ["/usr/bin/timeout", "--signal=TERM", f"--kill-after={kill_after}", duration]
        self.log.unlink(missing_ok=True)
        try:
            with prompt.open("rb") as stdin, private_open(self.log) as log:
                try:
                    status = self.model.run(inline(CODEX_STATUS, *timeout, *command),
                                            stdin=stdin, stdout=log, stderr=log)
                except OSError:
                    status = 1
        except OSError:
            raise JobError("Codex input or log could not be opened.") from None

        self.model.cleanup()
        self.cancel.check()
        failed = False
        if status not in (0, 3):
            annotation("Codex could not be launched.")
            failed = True
        copied = copy_model_output(self.model, source, raw)
        if copied not in (0, 3):
            annotation("Codex output could not be copied for the runtime credential check.")
            failed = True
        checked = [self.log, raw] if copied == 0 else [self.log]
        if not self.check(*checked) or failed:
            raise JobError()
        return status, copied

    def cleanup(self) -> Exception | None:
        def stop_server() -> None:
            try:
                self.server.stop(self.cancel)
            except (JobError, OSError, ValueError, KeyError):
                server_name = "notification" if self.name == "notify" else "AWS"
                raise JobError(f"The {server_name} credential server could not be stopped.") from None

        def remove_output() -> None:
            if self.output_dir is not None and cleanup_command(
                ["sudo", "rm", "-rf", "--", self.output_dir], self.cancel.cleanup_limit(),
            ):
                raise JobError("Codex output directory could not be removed.")

        return cleanup_stages(self.model.cleanup, stop_server, remove_output)


def model_reasoning(name: str) -> str:
    return f'model_reasoning_effort="{os.environ[name]}"'


def try_review_or_triage(
    job: CodexJob, source: Path, raw: Path, prompt: Path, duration: str, command: list,
    validate: Callable[[], Path | None], invalid: str, exhausted: str, *reset: Path,
) -> bytes:
    for attempt in (1, 2):
        job.require_command(*as_user(job.model.user, "/bin/rm", "-f", "--", source))
        for path in (raw, *reset):
            path.unlink(missing_ok=True)
        status, copied = job.attempt(source, raw, prompt, duration, command)
        if status == 3:
            print(f"::warning::Codex attempt {attempt} failed.")
            continue
        if copied == 0:
            validated = validate()
            if validated is not None:
                return validated.read_bytes()
        print(f"::warning::Codex attempt {attempt} {invalid}")
    raise JobError(exhausted)


def review(job: CodexJob, destination: Path) -> dict[Path, bytes]:
    job.server.probe(job.model, job.codex, job.workspace, *READ_ONLY)
    source = job.make_output_dir("codex-review") / "review.json"
    raw = job.server.directory / "review.json"
    schema = job.workspace / ".ai-review-toolkit/.github/prompts/ai-pr-review-schema.json"
    prompt = Path(os.environ["REVIEW_PROMPT_PATH"])
    command = [
        job.codex, "exec", "--skip-git-repo-check", "--cd", job.workspace,
        "--output-last-message", source, "--output-schema", schema,
        "--color", "never", "--model", os.environ["CODEX_MODEL"],
        "--config", model_reasoning("CODEX_REASONING_EFFORT"),
        "--config", 'model_provider="amazon-bedrock"',
        "--config", 'default_permissions=":read-only"',
        "--config", 'shell_environment_policy.inherit="core"',
        "--config", 'shell_environment_policy.exclude=["AWS_*","GH_*","GITHUB_*"]',
        "--ephemeral",
    ]

    def validate() -> Path | None:
        try:
            value = read_json(raw, encoding="utf-8-sig")
        except (ValueError, RecursionError):
            return None
        if not review_shape(value):
            return None
        summary = value["summary"]
        if not isinstance(summary, str) or len(summary) > 4000 or not SUMMARY_TEXT.search(summary):
            return None
        canonical = raw.with_name("canonical-review.json")
        try:
            write_review(canonical, value)
        except (OSError, ValueError, RecursionError):
            raise JobError("Codex review could not be written as JSON.") from None
        if not job.check(canonical):
            raise JobError()
        return canonical

    return {destination: try_review_or_triage(
        job, source, raw, prompt, "20m", command, validate, "returned invalid review output.",
        "Codex did not return a valid review after two attempts.",
    )}


def read_only_codex(job: CodexJob, output: Path, prompt: str, model: str, reasoning: str,
                    *schema_option) -> list:
    return [
        job.codex, "--ask-for-approval", "never", "--sandbox", "read-only",
        "--disable", "apps", "--disable", "browser_use", "--disable", "computer_use",
        "--disable", "hooks", "--disable", "image_generation", "--disable", "multi_agent",
        "--disable", "plugins", "--disable", "shell_tool", "--disable", "unified_exec",
        "--disable", "view_image", "--strict-config", "--model", model,
        "--config", reasoning, "--config", 'model_provider="amazon-bedrock"',
        "--config", 'default_permissions=":read-only"', "--config", 'web_search="disabled"',
        "--config", "allow_login_shell=false", "--config", 'history.persistence="none"',
        "--config", 'shell_environment_policy.inherit="none"',
        "exec", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
        "--cd", output.parent, "--output-last-message", output, *schema_option,
        "--color", "never", "--ephemeral", prompt,
    ]


def triage(job: CodexJob, destination: Path) -> dict[Path, bytes]:
    context_dir = job.workspace / ".ai-issue-triage-context"
    context = context_dir / "context.json"
    output = job.make_output_dir("codex-issue-triage")
    job.server.probe(job.model, job.codex, output, *READ_ONLY)
    source, schema = output / "result.json", output / "schema.json"
    raw = job.server.directory / "result.json"
    validated = job.server.directory / destination.name
    validation_log = job.server.directory / "triage-validation.log"
    command = read_only_codex(
        job, source, (context_dir / "prompt.md").read_bytes().decode().rstrip("\n"),
        os.environ["TRIAGE_MODEL"], model_reasoning("TRIAGE_REASONING_EFFORT"),
        "--output-schema", schema,
    )
    job.require_command(
        "sudo", "install", "-m", "400", "-o", job.model.user, "-g", job.model.user,
        context_dir / "output-schema.json", schema,
    )

    def validate() -> Path | None:
        with private_open(validation_log) as log:
            try:
                status = job.run(sys.executable, SCRIPTS / "issue_triage.py", "validate",
                                 raw, context, validated, stdout=log, stderr=log)
            except subprocess.TimeoutExpired:
                return None
        if status:
            return None
        if not job.check(raw, validated):
            raise JobError()
        return validated

    return {destination: try_review_or_triage(
        job, source, raw, context, "12m", command, validate, "returned invalid issue labels.",
        "Codex did not return valid issue labels after two attempts.", validated, validation_log,
    )}


def worker(job: CodexJob, result: Path, artifact: Path, patch: Path) -> dict[Path, bytes]:
    job.server.probe(job.model, job.codex, job.workspace, *WORKER_PERMISSIONS,
                     "--permission-profile", "worker")
    temp, state_dir = job.temp, job.server.directory
    job.output_dir = temp / "codex-implementation-output"
    output = job.output_dir / "result"
    source = output / "result.json"
    schema = output / "schema.json"
    prompt_dir = SCRIPTS.parent / ".github/prompts"
    state = temp / "codex-implementation-state.json"
    instructions = state_dir / "codex-trusted-instructions.json"
    validator = SCRIPTS / "codex_issue_implementation.py"
    job.require_command(sys.executable, validator, "trusted-instructions", state,
                        instructions, job.workspace)
    prompt = state_dir / "codex-implementation-prompt.md"
    with private_open(prompt) as file:
        file.write((prompt_dir / "codex-issue-implementation.md").read_bytes())
        file.write(b"\n\n```json\n")
        file.write(instructions.read_bytes())
        file.write(b"```\n\n\nUntrusted reconciliation context follows:\n\n\n```json\n")
        file.write((temp / "codex-implementation-context.json").read_bytes())
        file.write(b"```\n")
    user = job.model.user
    job.require_command("sudo", "install", "-d", "-m", "711", "-o", "root", "-g",
                        "root", job.output_dir)
    job.require_command("sudo", "install", "-d", "-m", "750", "-o", "root", "-g", user, output)
    job.require_command("sudo", "install", "-m", "440", "-o", "root", "-g", user,
                        prompt_dir / "codex-issue-implementation-schema.json", schema)
    job.require_command("sudo", "install", "-m", "600", "-o", user, "-g", user, "/dev/null", source)
    command = [
        job.codex, "--ask-for-approval", "never", *WORKER_PERMISSIONS,
        "--config", 'default_permissions="worker"',
        "--disable", "apps", "--disable", "browser_use", "--disable", "computer_use",
        "--disable", "hooks", "--disable", "image_generation", "--disable", "multi_agent",
        "--disable", "plugins", "--disable", "view_image", "--strict-config",
        "--model", os.environ["CODEX_MODEL"], "--config", model_reasoning("CODEX_REASONING_EFFORT"),
        "--config", 'model_provider="amazon-bedrock"', "--config", 'web_search="disabled"',
        "--config", "project_doc_max_bytes=0", "--config", "allow_login_shell=false",
        "--config", 'history.persistence="none"', "--config", 'shell_environment_policy.inherit="core"',
        "--config", 'shell_environment_policy.set={HOME="/home/codex-implement",GIT_OPTIONAL_LOCKS="0"}',
        "--config", 'shell_environment_policy.exclude=["AWS_*","GH_*","GITHUB_*"]',
        "exec", "--ignore-user-config", "--ignore-rules", "--cd", job.workspace,
        "--output-last-message", source, "--output-schema", schema,
        "--color", "never", "--ephemeral", "-",
    ]
    raw = state_dir / result.name
    status, copied = job.attempt(source, raw, prompt, "2h", command)
    if status != 0:
        raise JobError("Codex implementation attempt failed.", status)
    if copied != 0:
        raise JobError("Codex implementation failed validation.")
    job.require_command("sudo", "chown", "-R", f"{os.getuid()}:{os.getgid()}", job.workspace)
    job.require_command("sudo", "chmod", "-R", "u+rwX,go-rwx", job.workspace)

    staged_artifact, staged_patch = state_dir / artifact.name, state_dir / patch.name
    with private_open(state_dir / "implementation-validation.log") as log:
        status = job.run(
            sys.executable, validator, "validate-model", raw, state, staged_artifact,
            staged_patch, job.workspace, stdout=log, stderr=log,
            env={**os.environ, "AWS_CONTAINER_AUTHORIZATION_TOKEN": job.server.token,
                 "CODEX_CREDENTIAL_PROXY_TOKEN": job.server.token,
                 "CODEX_RUNTIME_CREDENTIALS_PATH": str(job.server.audit)},
        )
    if status == 3:
        print(WORKFLOW_REFUSAL)
        raise JobError()
    if status:
        raise JobError("Codex implementation failed validation.")
    if not job.check(staged_artifact, staged_patch):
        raise JobError()
    return {result: raw.read_bytes(), artifact: staged_artifact.read_bytes(), patch: staged_patch.read_bytes()}


def notify(job: CodexJob, destination: Path) -> dict[Path, bytes]:
    source = job.make_output_dir("codex-notification-summary") / "summary.txt"
    job.server.probe(job.model, job.codex, source.parent, *READ_ONLY)
    context = destination.parent
    raw = job.server.directory / "summary.txt"
    normalized = job.server.directory / "normalized-summary.txt"
    command = read_only_codex(
        job, source, (context / "prompt.txt").read_bytes().decode().rstrip("\n"),
        os.environ["SUMMARY_MODEL"], 'model_reasoning_effort="low"',
    )
    status, copied = job.attempt(source, raw, context / "context.json", "2m", command, kill_after="15s")
    if copied != 0:
        return {}
    normalized_status = job.run(sys.executable, SCRIPTS / "summarize_notification.py", "normalize",
                                raw, normalized)
    if normalized_status == 1:
        return {}
    if normalized_status:
        raise JobError("Codex summary could not be normalized for the runtime credential check.")
    if not job.check(normalized):
        raise JobError()
    return {destination: raw.read_bytes()} if status == 0 else {}


CODEX_JOBS = {
    "codex-review": ("codex-review", "codex-review-credential-server", review,
                     ("codex-review.json",), "Codex returned a valid review."),
    "issue-triage": ("codex-triage", "codex-triage-credential-server", triage,
                     ("issue-triage.json",), "Codex returned valid issue labels."),
    "worker": ("codex-implement", "codex-credential-proxy", worker,
               ("codex-implementation-result.json", "codex-implementation-artifact.json",
                "codex-implementation.patch"), "Codex implementation passed validation."),
    "notify": ("codex-summary", "codex-summary-credential-server", notify,
               ("notification-summary/raw-summary.txt",), ""),
}


def install_checked(files: dict[Path, bytes], cancel: Cancellation) -> None:
    try:
        for path, content in files.items():
            cancel.check()
            with private_open(path) as file:
                file.write(content)
        cancel.check()
    except (JobError, OSError):
        for path in files:
            path.unlink(missing_ok=True)
        raise


def run_codex_job(name: str, cancel: Cancellation) -> None:
    user, directory, run, filenames, success = CODEX_JOBS[name]
    job = CodexJob(name, user, directory, cancel)
    destinations = [job.temp / filename for filename in filenames]
    try:
        try:
            for path in destinations:
                path.unlink(missing_ok=True)
            if name in ("issue-triage", "notify"):
                os.chdir("/tmp")
            if job.codex is None:
                raise JobError("Codex could not be launched.")
            try:
                job.server.start(cancel)
            except InitialCredentialError as error:
                if name != "notify":
                    raise
                annotation(str(error))
                staged = {}
            else:
                staged = run(job, *destinations)
        finally:
            step_failed = sys.exc_info()[0] is not None
            cleanup_error = job.cleanup()
            if step_failed and isinstance(cleanup_error, JobError):
                annotation(str(cleanup_error))
        if cleanup_error is not None:
            raise cleanup_error
        install_checked(staged, cancel)
    except (JobError, serve_aws_credentials.MissingEnvironment, OSError, KeyError,
            ValueError, subprocess.TimeoutExpired):
        if name == "notify":
            try:
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
                    file.write(f"credential-check={job.credential_check or 'failed'}\n")
            except (OSError, KeyError):
                annotation("Could not record the notification credential check result.")
        raise
    if success:
        print(success)


CLAUDE_TOOLKIT = (
    "model_job.py",
    "serve_aws_credentials.py",
    "check_runtime_credentials.py",
    "run_claude_isolated.py",
)


def stage_claude_toolkit(temp: Path, cancel: Cancellation) -> None:
    """Copy the scripts the Claude steps run into a new directory only this user can open."""
    failed = "Could not prepare the private Claude toolkit."
    try:
        directory = Path(tempfile.mkdtemp(prefix="claude-review-toolkit.", dir=temp))
    except OSError:
        raise JobError(failed) from None
    try:
        for name in CLAUDE_TOOLKIT:
            shutil.copyfile(SCRIPTS / name, directory / name)
            (directory / name).chmod(0o700)
        cancel.check()
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"path={directory}\n")
    except Cancelled:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    except (OSError, KeyError):
        shutil.rmtree(directory, ignore_errors=True)
        raise JobError(failed) from None


def save_claude(cancel: Cancellation, server: CredentialServer, execution: Path) -> None:
    review_file = execution.with_name("claude-review.json")
    checked_review = {}
    try:
        review_file.unlink(missing_ok=True)
        outcome = os.environ["REVIEW_OUTCOME"]
        server.load()
        stderr = server.directory / "claude.log"
        check_paths = [stderr] if stderr.exists() else []
        if not (outcome != "success" and not execution.exists()):
            if not os.access(execution, os.R_OK):
                raise JobError("Claude execution output is not readable.")
            check_paths.append(execution)
        if check_paths and server.check(cancel, *check_paths):
            raise JobError("Claude output failed the runtime credential check.")
        if outcome != "success":
            return
        try:
            messages = read_json(execution)
            if isinstance(messages, dict):
                messages = messages.values()
            reviews = [
                message["structured_output"] for message in messages
                if message is not None and message.get("type") == "result"
                and "structured_output" in message
            ]
            if len(reviews) != 1 or not review_shape(reviews[0]):
                raise ValueError("Invalid structured review.")
        except (ValueError, TypeError, AttributeError, RecursionError):
            raise JobError("Claude returned invalid structured review output.") from None
        staged = server.directory / review_file.name
        staged.unlink(missing_ok=True)
        try:
            write_review(staged, reviews[0], pretty=True)
        except (OSError, ValueError, RecursionError):
            raise JobError("Claude review could not be written as JSON.") from None
        if server.check(cancel, staged):
            raise JobError("Claude output failed the runtime credential check.")
        checked_review[review_file] = staged.read_bytes()
    finally:
        execution.unlink(missing_ok=True)
    install_checked(checked_review, cancel)


def stop_claude(cancel: Cancellation, server: CredentialServer, execution: Path) -> None:
    error = cleanup_stages(
        lambda: cleanup_model_user(
            CLAUDE_USER, cancel, launch_directory=model_launch_directory(CLAUDE_USER),
        ),
        lambda: server.stop(cancel),
        lambda: execution.unlink(missing_ok=True),
    )
    if error is not None:
        raise error


def clear_inherited_aws_keys() -> None:
    for name in INHERITED_AWS_KEYS:
        os.environ.pop(name, None)


def run_step(command: str, cancel: Cancellation) -> int:
    clear_inherited_aws_keys()
    if command in CODEX_JOBS:
        run_codex_job(command, cancel)
        return 0
    temp = Path(os.environ["RUNNER_TEMP"])
    execution = temp / "claude-execution-output.json"
    server = CredentialServer(temp / "claude-credential-server")
    if command == "claude-start":
        try:
            server.start(cancel, detached=True)
            cancel.check()
        except (JobError, serve_aws_credentials.MissingEnvironment, OSError, ValueError):
            try:
                server.stop(cancel)
            except (JobError, OSError, subprocess.TimeoutExpired):
                annotation("The AWS credential server could not be stopped.")
            raise
    elif command == "claude-toolkit":
        stage_claude_toolkit(temp, cancel)
        return 0
    elif command == "claude-clear":
        execution.unlink(missing_ok=True)
    elif command == "claude-save":
        save_claude(cancel, server, execution)
    elif command == "claude-stop":
        stop_claude(cancel, server, execution)
    elif command == "notify-finalize":
        raw = temp / "notification-summary/raw-summary.txt"
        if os.environ["GENERATE_OUTCOME"] != "success":
            raw.unlink(missing_ok=True)
        return cancel.run([sys.executable, SCRIPTS / "summarize_notification.py", "finalize", raw],
                          stdout=None, stderr=None)
    cancel.check()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(
        *CODEX_JOBS, "claude-toolkit", "claude-start", "claude-clear", "claude-save", "claude-stop",
        "notify-finalize",
    ))
    args = parser.parse_args()
    cancel = Cancellation()
    try:
        return run_step(args.command, cancel)
    except serve_aws_credentials.MissingEnvironment as error:
        print(error, flush=True)
        return 1
    except JobError as error:
        if str(error):
            annotation(str(error))
        return error.status
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        annotation("Model job could not complete.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
