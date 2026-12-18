#!/usr/bin/env python3
"""Fail when model output contains a credential this job issued.

usage: check_runtime_credentials.py AUDIT_PATH FILE...

AUDIT_PATH is the audit file serve_aws_credentials.py writes: a JSON list of
every access key ID, secret access key and session token it issued. The
check also covers the credential server token and any GitHub token in the
environment. A file that parses as JSON is checked a second time after its
escapes are decoded, because the publishers decode them before posting.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


ENVIRONMENT_CREDENTIALS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "CODEX_CREDENTIAL_PROXY_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
)
MAX_AUDIT_BYTES = 5_000_000
MAX_AUDIT_VALUES = 100
CHECK_FAILED = "The runtime credential check could not run."


class CredentialCheckError(RuntimeError):
    pass


def runtime_credential_values(audit_path: Path | None) -> list[bytes]:
    """Return the credential values that model output must not contain.

    These are the credential variables set in the environment and, when
    AUDIT_PATH is given, every credential the credential server issued.
    codex_issue_implementation.py calls this function too, so every job
    checks model output the same way.
    """
    values = {
        value.encode("utf-8")
        for name in ENVIRONMENT_CREDENTIALS
        if (value := os.environ.get(name, ""))
    }
    if audit_path is None:
        return sorted(values)
    try:
        if audit_path.stat().st_size > MAX_AUDIT_BYTES:
            raise CredentialCheckError("runtime credential audit is too large")
        audited = json.loads(audit_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CredentialCheckError(
            "runtime credential audit is invalid"
        ) from error
    if (
        not isinstance(audited, list)
        or not audited
        or len(audited) > MAX_AUDIT_VALUES
        or any(not isinstance(value, str) or not value for value in audited)
    ):
        raise CredentialCheckError("runtime credential audit is invalid")
    values.update(value.encode("utf-8") for value in audited)
    return sorted(values)


def decoded_forms(content: bytes) -> list[bytes]:
    forms = [content]
    try:
        # Keep every member so an earlier value with the same key is checked.
        parsed = json.loads(content, object_pairs_hook=list)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return forms
    forms.append(
        json.dumps(
            parsed,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8", errors="surrogatepass")
    )
    return forms


def contains_runtime_credential(
    content: bytes,
    credentials: list[bytes],
) -> bool:
    if any(credential in content for credential in credentials):
        return True
    return any(
        credential in form
        for form in decoded_forms(content)[1:]
        for credential in credentials
    )


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(
            "usage: check_runtime_credentials.py AUDIT_PATH FILE...",
            file=sys.stderr,
        )
        return 2
    check_error = None
    try:
        try:
            credentials = runtime_credential_values(Path(argv[1]))
        except CredentialCheckError as error:
            check_error = str(error)
        except Exception:
            check_error = CHECK_FAILED
        if check_error is not None:
            credentials = runtime_credential_values(None)

        for name in argv[2:]:
            try:
                content = Path(name).read_bytes()
                matched = contains_runtime_credential(content, credentials)
            except OSError:
                check_error = check_error or f"cannot read model output {name}"
                continue
            except Exception:
                check_error = check_error or CHECK_FAILED
                continue
            if matched:
                print(
                    f"::error::Model output {name} contains a runtime "
                    "credential.",
                    file=sys.stderr,
                )
                return 1
    except Exception:
        check_error = CHECK_FAILED
    if check_error is not None:
        print(f"::error::{check_error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
