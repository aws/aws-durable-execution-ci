#!/usr/bin/env python3
"""Run the pinned Claude CLI as the Claude review user."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from model_job import (
    CLAUDE_USER, Cancellation, CredentialServer, JobError, Model, clear_inherited_aws_keys,
)


USER = CLAUDE_USER
ALLOWLIST = (
    "AWS_REGION", "AWS_DEFAULT_REGION", "ANTHROPIC_BEDROCK_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_ACTION",
    "CLAUDE_CODE_ATTRIBUTION_HEADER", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
    "CLAUDE_CODE_SCRIPT_CAPS", "DETAILED_PERMISSION_MESSAGES",
)


def run(model: Model) -> int:
    action_path = Path(os.environ["GITHUB_ACTION_PATH"])
    claude = action_path / "node_modules/@anthropic-ai/claude-agent-sdk-linux-x64/claude"
    bun_dir = action_path / "bin"
    for path, missing, inaccessible in (
        (claude, "The pinned Claude action did not install its bundled Linux CLI.",
         "claude-review cannot execute the pinned Claude CLI."),
        (bun_dir / "bun", "The pinned Claude action did not expose its Bun executable.",
         "claude-review cannot execute the pinned Bun runtime."),
    ):
        if not os.access(path, os.X_OK):
            raise JobError(missing)
        if model.cancel.run(["sudo", "-H", "-u", USER, "--", "test", "-x", path]):
            raise JobError(inaccessible)

    server = CredentialServer(Path(os.environ["CLAUDE_STATE_DIR"]))
    try:
        server.load()
    except (OSError, ValueError, KeyError):
        raise JobError("Claude is missing the AWS credential server token") from None
    try:
        credentials = server.model_environment()
    except OSError:
        raise JobError("Claude is missing the AWS credential server URI") from None
    environment = {
        **{name: os.environ[name] for name in ALLOWLIST if name in os.environ},
        **credentials,
        "PATH": f"{bun_dir}:/usr/local/bin:/usr/bin:/bin",
        "TMPDIR": "/home/claude-review/tmp",
    }
    descriptor = os.open(server.directory / "claude.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "wb") as stderr:
        model.prepare(environment)
        # The SDK exchanges messages with the CLI over stdin and stdout.
        # The CLI enforces its own turn limit.
        return model.run([claude, "--max-turns", "20", *sys.argv[1:]], stderr=stderr)


def main() -> int:
    clear_inherited_aws_keys()
    model = Model(USER, Cancellation())
    status = 1
    try:
        status = run(model)
    except (JobError, OSError, KeyError, subprocess.TimeoutExpired) as error:
        if isinstance(error, JobError):
            if str(error):
                print(f"::error::{error}", file=sys.stderr)
            status = error.status
        else:
            print("::error::Claude could not be launched.", file=sys.stderr)
    finally:
        try:
            model.cleanup()
        except (JobError, OSError) as error:
            message = str(error) if isinstance(error, JobError) else "Could not stop processes for the model user."
            print(f"::error::{message}", file=sys.stderr)
            status = status or 1
        else:
            child = model.child
            if child is not None and child.returncode is not None and status == 128 + model.cancel.signum:
                status = child.returncode
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    raise SystemExit(main())
