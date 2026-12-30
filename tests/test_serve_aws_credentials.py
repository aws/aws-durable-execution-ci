#!/usr/bin/env python3

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.serve_aws_credentials import (
    CredentialAudit,
    RefreshingCredentialProvider,
    assume_role_with_web_identity,
    initial_credentials,
    parse_expiration,
    request_github_oidc_token,
)


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts/serve_aws_credentials.py"
)
INTERPRETER = os.environ.get("MODEL_JOB_TEST_PYTHON", sys.executable)

MOCK_STS = """
import io
import runpy
import sys
import urllib.request

def urlopen(request, **kwargs):
    if request.data is None:
        return io.BytesIO(b'{"value":"test-oidc"}')
    return io.BytesIO(b'''<Response><Credentials>
      <AccessKeyId>ASIATESTACCESS</AccessKeyId>
      <SecretAccessKey>test-secret</SecretAccessKey>
      <SessionToken>test-session</SessionToken>
      <Expiration>2099-08-22T06:30:00Z</Expiration>
    </Credentials></Response>''')

urllib.request.urlopen = urlopen
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


class CredentialServerTest(unittest.TestCase):
    def test_requires_authorization_and_returns_container_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            ready_path = Path(directory) / "port"
            audit_path = Path(directory) / "credentials.json"
            environment = os.environ.copy()
            environment.update(
                {
                    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
                    "ACTIONS_ID_TOKEN_REQUEST_URL": (
                        "https://example.invalid/oidc"
                    ),
                    "AWS_REGION": "us-east-1",
                    "AWS_ROLE_ARN": (
                        "arn:aws:iam::123456789012:role/TestRole"
                    ),
                    "AWS_ROLE_SESSION_NAME": "codex-test-session",
                    "CODEX_BEDROCK_SESSION_POLICY": (
                        '{"Version":"2012-10-17","Statement":[]}'
                    ),
                    "CODEX_CREDENTIAL_PROXY_TOKEN": "proxy-token",
                }
            )
            process = subprocess.Popen(
                [
                    INTERPRETER, "-c", MOCK_STS,
                    str(SCRIPT),
                    str(ready_path),
                    str(audit_path),
                ],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                for _ in range(100):
                    if ready_path.exists():
                        break
                    if process.poll() is not None:
                        stdout, stderr = process.communicate()
                        self.fail(
                            f"server exited: {stdout!r} {stderr!r}"
                        )
                    time.sleep(0.01)
                self.assertTrue(ready_path.exists())
                url = (
                    f"http://127.0.0.1:{ready_path.read_text()}"
                    "/credentials"
                )

                request = urllib.request.Request(
                    url,
                    headers={"Authorization": "proxy-token"},
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    credentials = json.load(response)

                self.assertEqual(
                    credentials,
                    {
                        "AccessKeyId": "ASIATESTACCESS",
                        "SecretAccessKey": "test-secret",
                        "Token": "test-session",
                        "Expiration": "2099-08-22T06:30:00Z",
                    },
                )
                self.assertEqual(
                    set(json.loads(audit_path.read_text(encoding="utf-8"))),
                    {
                        "ASIATESTACCESS",
                        "test-secret",
                        "test-session",
                    },
                )
                self.assertEqual(
                    audit_path.stat().st_mode & 0o777,
                    0o600,
                )

                unauthorized = urllib.request.Request(
                    url,
                    headers={"Authorization": "wrong-token"},
                )
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(unauthorized, timeout=2)
                self.assertEqual(error.exception.code, 401)
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=2)

    def test_provider_refreshes_expiring_credentials_and_audits_them(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 8, 24, 20, 0, tzinfo=timezone.utc)
            audit_path = Path(directory) / "credentials.json"
            refresh = Mock(
                return_value={
                    "AccessKeyId": "ASIAREFRESHED",
                    "SecretAccessKey": "refreshed-secret",
                    "Token": "refreshed-session",
                    "Expiration": (
                        now + timedelta(hours=1)
                    ).isoformat(),
                }
            )
            provider = RefreshingCredentialProvider(
                {
                    "AccessKeyId": "ASIAINITIAL",
                    "SecretAccessKey": "initial-secret",
                    "Token": "initial-session",
                    "Expiration": (
                        now + timedelta(minutes=10)
                    ).isoformat(),
                },
                refresh,
                CredentialAudit(audit_path),
                now=lambda: now,
            )

            self.assertEqual(
                provider.credentials()["AccessKeyId"],
                "ASIAREFRESHED",
            )
            self.assertEqual(
                provider.credentials()["AccessKeyId"],
                "ASIAREFRESHED",
            )
            refresh.assert_called_once_with()
            self.assertEqual(
                set(json.loads(audit_path.read_text(encoding="utf-8"))),
                {
                    "ASIAINITIAL",
                    "initial-secret",
                    "initial-session",
                    "ASIAREFRESHED",
                    "refreshed-secret",
                    "refreshed-session",
                },
            )

    def test_provider_retries_refresh_while_current_session_is_valid(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 8, 24, 20, 0, tzinfo=timezone.utc)
            refresh = Mock(
                side_effect=RuntimeError("temporary refresh failure")
            )
            provider = RefreshingCredentialProvider(
                {
                    "AccessKeyId": "ASIAINITIAL",
                    "SecretAccessKey": "initial-secret",
                    "Token": "initial-session",
                    "Expiration": (
                        now + timedelta(minutes=10)
                    ).isoformat(),
                },
                refresh,
                CredentialAudit(Path(directory) / "credentials.json"),
                now=lambda: now,
            )

            self.assertEqual(
                provider.credentials()["AccessKeyId"],
                "ASIAINITIAL",
            )
            self.assertEqual(
                provider.credentials()["AccessKeyId"],
                "ASIAINITIAL",
            )
            self.assertEqual(refresh.call_count, 2)

    def test_provider_fails_when_expired_session_cannot_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 8, 24, 20, 0, tzinfo=timezone.utc)
            provider = RefreshingCredentialProvider(
                {
                    "AccessKeyId": "ASIAINITIAL",
                    "SecretAccessKey": "initial-secret",
                    "Token": "initial-session",
                    "Expiration": now.isoformat(),
                },
                Mock(side_effect=RuntimeError("refresh failed")),
                CredentialAudit(Path(directory) / "credentials.json"),
                now=lambda: now,
            )

            with self.assertRaisesRegex(
                RuntimeError,
                "refresh failed",
            ):
                provider.credentials()

    def test_provider_does_not_activate_unaudited_refresh(self):
        now = datetime(2026, 8, 24, 20, 0, tzinfo=timezone.utc)
        audit = Mock()
        audit.record.side_effect = [
            None,
            RuntimeError("audit write failed"),
        ]
        provider = RefreshingCredentialProvider(
            {
                "AccessKeyId": "ASIAINITIAL",
                "SecretAccessKey": "initial-secret",
                "Token": "initial-session",
                "Expiration": (
                    now + timedelta(minutes=10)
                ).isoformat(),
            },
            Mock(
                return_value={
                    "AccessKeyId": "ASIAREFRESHED",
                    "SecretAccessKey": "refreshed-secret",
                    "Token": "refreshed-session",
                    "Expiration": (
                        now + timedelta(hours=1)
                    ).isoformat(),
                }
            ),
            audit,
            now=lambda: now,
        )

        with self.assertRaisesRegex(RuntimeError, "audit write failed"):
            provider.credentials()

        self.assertEqual(provider.current["AccessKeyId"], "ASIAINITIAL")

    def test_refresh_uses_fresh_oidc_token_and_sts_web_identity(self):
        expiration = "2026-08-24T22:00:00Z"
        sts_response = f"""\
<AssumeRoleWithWebIdentityResponse>
  <AssumeRoleWithWebIdentityResult>
    <Credentials>
      <AccessKeyId>ASIAREFRESHED</AccessKeyId>
      <SecretAccessKey>refreshed-secret</SecretAccessKey>
      <SessionToken>refreshed-session</SessionToken>
      <Expiration>{expiration}</Expiration>
    </Credentials>
  </AssumeRoleWithWebIdentityResult>
</AssumeRoleWithWebIdentityResponse>
""".encode("utf-8")
        responses = [
            FakeResponse(b'{"value":"fresh-oidc-token"}'),
            FakeResponse(sts_response),
        ]
        with patch(
            "scripts.serve_aws_credentials.urllib.request.urlopen",
            side_effect=responses,
        ) as urlopen:
            oidc_token = request_github_oidc_token(
                (
                    "https://example.invalid/oidc?"
                    "api-version=2.0&audience=old"
                ),
                "request-token",
            )
            credentials = assume_role_with_web_identity(
                "us-east-1",
                "arn:aws:iam::123456789012:role/TestRole",
                "codex-test-session",
                '{"Version":"2012-10-17","Statement":[]}',
                oidc_token,
            )

        oidc_request = urlopen.call_args_list[0].args[0]
        self.assertEqual(
            urllib.parse.parse_qs(
                urllib.parse.urlsplit(oidc_request.full_url).query
            )["audience"],
            ["sts.amazonaws.com"],
        )
        self.assertEqual(
            oidc_request.get_header("Authorization"),
            "bearer request-token",
        )
        sts_request = urlopen.call_args_list[1].args[0]
        sts_payload = urllib.parse.parse_qs(
            sts_request.data.decode("utf-8")
        )
        self.assertEqual(
            sts_payload["Action"],
            ["AssumeRoleWithWebIdentity"],
        )
        self.assertEqual(sts_payload["DurationSeconds"], ["3600"])
        self.assertEqual(
            sts_payload["WebIdentityToken"],
            ["fresh-oidc-token"],
        )
        self.assertEqual(credentials["AccessKeyId"], "ASIAREFRESHED")
        self.assertEqual(credentials["Expiration"], expiration)

    def test_preserves_plain_expiration(self):
        expiration = "2026-08-22T06:30:00Z"

        self.assertEqual(
            parse_expiration(expiration),
            datetime(2026, 8, 22, 6, 30, tzinfo=timezone.utc),
        )

    def test_startup_retries_network_errors_and_5xx_with_backoff(self):
        failures = [
            urllib.error.URLError("private network detail"),
            *(
                urllib.error.HTTPError("https://example.invalid", status, "status", {}, io.BytesIO())
                for status in (503, 429, 500, 502, 504, 503)
            ),
        ]
        with patch("urllib.request.urlopen", side_effect=failures) as urlopen, patch(
            "scripts.serve_aws_credentials.sleep",
        ) as sleep:
            with self.assertRaisesRegex(RuntimeError, "^failed to request a fresh GitHub OIDC token$"):
                initial_credentials(lambda: request_github_oidc_token(
                    "https://example.invalid/oidc", "request-token",
                ))
        self.assertEqual(urlopen.call_count, 7)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4, 8, 16, 32])

    def test_sts_retries_only_transient_errors(self):
        backoff = [1, 2, 4, 8, 16, 32]
        key_failure = (
            "Couldn't retrieve verification key from your identity provider,  "
            "please reference AssumeRoleWithWebIdentity documentation for requirements"
        )
        for code, message, expected_delays in (
            ("Throttling", "private detail", backoff),
            ("IDPCommunicationError", "private detail", backoff),
            ("InvalidIdentityToken", key_failure, backoff),
            ("InvalidIdentityToken", "Incorrect token audience", []),
            ("AccessDenied", "private detail", []),
        ):
            with self.subTest(code=code, message=message):
                def deny(*args, **kwargs):
                    body = f"<Error><Code>{code}</Code><Message>{message}</Message></Error>"
                    raise urllib.error.HTTPError("https://example.invalid", 400, "status", {},
                                                 io.BytesIO(body.encode()))

                with patch("urllib.request.urlopen", side_effect=deny), patch(
                    "scripts.serve_aws_credentials.sleep",
                ) as sleep:
                    with self.assertRaisesRegex(RuntimeError, "^failed to refresh AWS role credentials$"):
                        initial_credentials(lambda: assume_role_with_web_identity(
                            "us-east-1", "arn:aws:iam::123456789012:role/test", "test-role", "{}", "test-oidc",
                        ))
                self.assertEqual([call.args[0] for call in sleep.call_args_list], expected_delays)


if __name__ == "__main__":
    unittest.main()
