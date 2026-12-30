#!/usr/bin/env python3

from __future__ import annotations

import http.server
import json
import os
import re
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.client import HTTPException
from pathlib import Path
from time import sleep
from typing import Any, Callable


OIDC_AUDIENCE = "sts.amazonaws.com"
REFRESH_WINDOW = timedelta(minutes=15)
REQUEST_TIMEOUT_SECONDS = 15
STARTUP_RETRY_DELAYS = (1, 2, 4, 8, 16, 32)
STARTUP_TIMEOUT_SECONDS = (
    (len(STARTUP_RETRY_DELAYS) + 1) * 2 * REQUEST_TIMEOUT_SECONDS
    + sum(STARTUP_RETRY_DELAYS) + 10
)
STARTUP_FAILURE_FILE = "startup-failure.json"
GITHUB_OIDC = "GitHub OIDC"
AWS_STS = "AWS STS"
OIDC_REQUEST_ENVIRONMENT = ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
OIDC_ENVIRONMENT = (
    "AWS_REGION",
    "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME",
    "CODEX_BEDROCK_SESSION_POLICY",
    *OIDC_REQUEST_ENVIRONMENT,
)
ROLE_SESSION_DURATION_SECONDS = 3600
ROLE_SESSION_NAME_PATTERN = re.compile(r"^[A-Za-z0-9+=,.@_-]{2,64}$")
STS_CODE_PATTERN = re.compile(r"[A-Za-z]{1,64}")
# STS errors that a later attempt can clear: throttling, and STS failing to
# reach the identity provider, which AWS documents as often transient.
STS_RETRYABLE_CODES = {
    "Throttling", "ThrottlingException", "TooManyRequestsException",
    "RequestLimitExceeded", "RequestThrottled", "RequestThrottledException",
    "IDPCommunicationError",
}
# STS returns this InvalidIdentityToken message when it briefly cannot fetch
# GitHub's OIDC signing keys. Other InvalidIdentityToken errors, such as a
# wrong audience, are configuration errors.
STS_KEY_RETRIEVAL_FAILURE = "Couldn't retrieve verification key"


class MissingEnvironment(RuntimeError):
    pass


class CredentialRequestError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class RetryableCredentialError(CredentialRequestError):
    pass


def require_environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise MissingEnvironment(f"::error::{name} is not set in the job environment.")
    return value


def parse_expiration(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith("Z") else value
        )
        if parsed.tzinfo is None:
            raise RuntimeError("AWS credential expiration must include a timezone")
        # An offset can move a valid local time outside the UTC date range.
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as error:
        raise RuntimeError("AWS credential expiration is invalid") from error


def validate_credentials(credentials: dict[str, Any]) -> dict[str, str]:
    required = ("AccessKeyId", "SecretAccessKey", "Token", "Expiration")
    if any(
        not isinstance(credentials.get(name), str)
        or not credentials[name]
        for name in required
    ):
        raise RuntimeError("AWS returned invalid temporary credentials")
    parse_expiration(credentials["Expiration"])
    return {name: credentials[name] for name in required}


def sts_error(error: urllib.error.HTTPError) -> tuple[str | None, str]:
    """Return the code and the message of an STS error response."""
    try:
        root = ElementTree.fromstring(error.read(65_536))
        fields = {
            element.tag.rsplit("}", 1)[-1]: element.text or ""
            for element in root.iter()
        }
    except Exception:
        return None, ""
    code = fields.get("Code", "")
    return (code if STS_CODE_PATTERN.fullmatch(code) else None), fields.get("Message", "")


def retryable_sts_error(code: str | None, message: str) -> bool:
    if code == "InvalidIdentityToken":
        return STS_KEY_RETRIEVAL_FAILURE in message
    return code in STS_RETRYABLE_CODES


def read_response(
    request: urllib.request.Request, failure: str, *, sts: bool = False,
) -> tuple[bytes, int | None]:
    status = None
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", None)
            return response.read(1_000_001), status
    except urllib.error.HTTPError as error:
        with error:
            code, message = sts_error(error) if sts else (None, "")
        if error.code == 429 or 500 <= error.code <= 599 or retryable_sts_error(code, message):
            raise RetryableCredentialError(failure, error.code, code) from error
        raise CredentialRequestError(failure, error.code, code) from error
    except (OSError, HTTPException) as error:
        raise RetryableCredentialError(failure, status) from error


def request_github_oidc_token(
    request_url: str,
    request_token: str,
) -> str:
    parsed = urllib.parse.urlsplit(request_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise RuntimeError("GitHub OIDC request URL is invalid")
    query = urllib.parse.parse_qsl(
        parsed.query,
        keep_blank_values=True,
    )
    query = [
        (name, value)
        for name, value in query
        if name != "audience"
    ]
    query.append(("audience", OIDC_AUDIENCE))
    url = urllib.parse.urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urllib.parse.urlencode(query),
            parsed.fragment,
        )
    )
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Authorization": f"bearer {request_token}",
        },
    )
    body, status = read_response(request, "failed to request a fresh GitHub OIDC token")
    if len(body) > 1_000_000:
        raise CredentialRequestError("GitHub OIDC response is too large", status)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as error:
        raise CredentialRequestError("GitHub returned an invalid OIDC response", status) from error
    token = payload.get("value") if isinstance(payload, dict) else None
    if (
        not isinstance(token, str)
        or not 4 <= len(token) <= 20_000
    ):
        raise CredentialRequestError("GitHub returned an invalid OIDC token", status)
    return token


def xml_text(root: ElementTree.Element, name: str) -> str:
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == name:
            value = element.text
            if isinstance(value, str) and value:
                return value
    raise RuntimeError("AWS returned an invalid credential response")


def assume_role_with_web_identity(
    region: str,
    role_arn: str,
    role_session_name: str,
    inline_session_policy: str,
    web_identity_token: str,
    *,
    startup: bool = False,
) -> dict[str, str]:
    if re.fullmatch(r"[a-z0-9-]+", region) is None:
        raise RuntimeError("AWS region is invalid")
    if not role_arn.startswith("arn:") or len(role_arn) > 2_048:
        raise RuntimeError("AWS role ARN is invalid")
    if ROLE_SESSION_NAME_PATTERN.fullmatch(role_session_name) is None:
        raise RuntimeError("AWS role session name is invalid")
    try:
        policy = json.loads(inline_session_policy)
    except json.JSONDecodeError as error:
        raise RuntimeError("AWS inline session policy is invalid") from error
    if not isinstance(policy, dict):
        raise RuntimeError("AWS inline session policy is invalid")
    normalized_policy = json.dumps(
        policy,
        separators=(",", ":"),
        sort_keys=True,
    )
    if not 1 <= len(normalized_policy) <= 2_048:
        raise RuntimeError("AWS inline session policy is invalid")

    request = urllib.request.Request(
        f"https://sts.{region}.amazonaws.com/",
        data=urllib.parse.urlencode(
            {
                "Action": "AssumeRoleWithWebIdentity",
                "DurationSeconds": str(ROLE_SESSION_DURATION_SECONDS),
                "Policy": normalized_policy,
                "RoleArn": role_arn,
                "RoleSessionName": role_session_name,
                "Version": "2011-06-15",
                "WebIdentityToken": web_identity_token,
            }
        ).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    body, status = read_response(request, "failed to refresh AWS role credentials", sts=True)
    if len(body) > 1_000_000:
        raise CredentialRequestError("AWS credential response is too large", status)
    try:
        root = ElementTree.fromstring(body)
        credentials = validate_credentials({
            "AccessKeyId": xml_text(root, "AccessKeyId"),
            "SecretAccessKey": xml_text(root, "SecretAccessKey"),
            "Token": xml_text(root, "SessionToken"),
            "Expiration": xml_text(root, "Expiration"),
        })
    except (ElementTree.ParseError, LookupError, ValueError, RuntimeError) as error:
        raise CredentialRequestError("AWS returned an invalid credential response", status) from error
    if startup and parse_expiration(credentials["Expiration"]) <= datetime.now(timezone.utc):
        raise CredentialRequestError("Initial AWS credentials are already expired", status)
    return credentials


class CredentialAudit:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.values: set[str] = set()
        self.lock = threading.Lock()

    def record(self, credentials: dict[str, str]) -> None:
        try:
            with self.lock:
                self.values.update(
                    credentials[name]
                    for name in ("AccessKeyId", "SecretAccessKey", "Token")
                )
                temporary = self.path.with_name(
                    f".{self.path.name}.{os.getpid()}.tmp"
                )
                descriptor = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600,
                )
                with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                    json.dump(
                        sorted(self.values),
                        file,
                        ensure_ascii=True,
                        separators=(",", ":"),
                    )
                    file.write("\n")
                temporary.replace(self.path)
        except OSError as error:
            if "temporary" in locals():
                temporary.unlink(missing_ok=True)
            raise RuntimeError(
                "failed to update the runtime credential audit"
            ) from error


class RefreshingCredentialProvider:
    def __init__(
        self,
        credentials: dict[str, Any],
        refresh: Callable[[], dict[str, str]],
        audit: CredentialAudit,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.current = validate_credentials(credentials)
        self.refresh = refresh
        self.audit = audit
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.lock = threading.Lock()
        self.audit.record(self.current)

    def credentials(self) -> dict[str, str]:
        with self.lock:
            current_time = self.now()
            expiration = parse_expiration(self.current["Expiration"])
            if expiration <= current_time + REFRESH_WINDOW:
                try:
                    refreshed = validate_credentials(self.refresh())
                except RuntimeError:
                    if expiration <= self.now():
                        raise
                else:
                    if parse_expiration(
                        refreshed["Expiration"]
                    ) <= current_time:
                        raise RuntimeError(
                            "refreshed AWS credentials are already expired"
                        )
                    self.audit.record(refreshed)
                    self.current = refreshed
            return dict(self.current)


class CredentialHandler(http.server.BaseHTTPRequestHandler):
    server: Any

    def do_GET(self) -> None:
        expected = self.server.authorization_token
        provided = self.headers.get("Authorization", "")
        if (
            self.path != "/credentials"
            or not secrets.compare_digest(provided, expected)
        ):
            self.send_error(HTTPStatus.UNAUTHORIZED)
            return

        try:
            credentials = self.server.provider.credentials()
        except RuntimeError as error:
            print(
                f"AWS credential refresh failed: {error}",
                file=sys.stderr,
                flush=True,
            )
            self.send_error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "AWS credential refresh failed",
            )
            return
        body = json.dumps(credentials, separators=(",", ":")).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def initial_credentials(fetch: Callable[[], dict[str, str]]) -> dict[str, str]:
    for delay in STARTUP_RETRY_DELAYS:
        try:
            return fetch()
        except RetryableCredentialError:
            sleep(delay)
    return fetch()


def main() -> int:
    if len(sys.argv) != 3:
        print(
            "usage: serve_aws_credentials.py READY_PATH AUDIT_PATH",
            file=sys.stderr,
        )
        return 2

    try:
        region, role_arn, role_session_name, policy, request_url, request_token = (
            require_environment(name) for name in OIDC_ENVIRONMENT
        )
        authorization_token = require_environment("CODEX_CREDENTIAL_PROXY_TOKEN")
    except MissingEnvironment as error:
        print(error, file=sys.stderr)
        return 1

    call = GITHUB_OIDC

    def fetch(*, startup: bool = False) -> dict[str, str]:
        nonlocal call
        call = GITHUB_OIDC
        token = request_github_oidc_token(request_url, request_token)
        call = AWS_STS
        return assume_role_with_web_identity(
            region, role_arn, role_session_name, policy, token, startup=startup,
        )

    os.umask(0o077)
    try:
        credentials = initial_credentials(lambda: fetch(startup=True))
    except Exception as error:
        response_error = error if isinstance(error, CredentialRequestError) else None
        failure_path = Path(sys.argv[2]).with_name(STARTUP_FAILURE_FILE)
        with failure_path.open("x", encoding="utf-8") as failure:
            json.dump({
                "call": call,
                "status": response_error.status if response_error else None,
                "code": response_error.code if response_error else None,
            }, failure)
        return 1
    provider = RefreshingCredentialProvider(
        credentials, fetch, CredentialAudit(Path(sys.argv[2])),
    )
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        CredentialHandler,
    )
    server.provider = provider
    server.authorization_token = authorization_token

    ready_path = Path(sys.argv[1])
    ready_path.write_text(
        str(server.server_address[1]),
        encoding="ascii",
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
