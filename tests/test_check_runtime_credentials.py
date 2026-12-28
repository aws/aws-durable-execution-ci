#!/usr/bin/env python3

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts/check_runtime_credentials.py"
)
AUDITED = ["ASIAISSUEDKEY", "issued/secret+key", "issued-session-token"]
SERVER_TOKEN = "f" * 64


class CheckRuntimeCredentialsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.audit = self.root / "credentials.json"
        self.audit.write_text(json.dumps(AUDITED), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def check(
        self,
        *contents: str,
        audit: Path | None = None,
        extra_environment: dict[str, str] | None = None,
    ):
        files = []
        for index, content in enumerate(contents):
            path = self.root / f"output-{index}.json"
            path.write_text(content, encoding="utf-8")
            files.append(str(path))
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("AWS_", "GH_", "GITHUB_", "CODEX_"))
        }
        environment["AWS_CONTAINER_AUTHORIZATION_TOKEN"] = SERVER_TOKEN
        environment.update(extra_environment or {})
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(audit or self.audit), *files],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_passes_output_without_credentials(self):
        completed = self.check(
            json.dumps({"summary": "Looks good.", "comments": []}),
            "plain text summary",
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_fails_on_each_audited_credential_and_the_server_token(self):
        for credential in [*AUDITED, SERVER_TOKEN]:
            with self.subTest(credential=credential):
                completed = self.check(
                    "clean",
                    json.dumps({"summary": f"see {credential}"}),
                )

                self.assertEqual(completed.returncode, 1)
                self.assertIn("output-1.json contains a runtime credential",
                              completed.stderr)
                self.assertNotIn(credential, completed.stderr)
                self.assertNotIn(credential, completed.stdout)

    def test_fails_on_a_credential_hidden_by_json_escapes(self):
        escaped = "".join(f"\\u{ord(character):04x}" for character in AUDITED[0])

        completed = self.check('{"summary": "' + escaped + '"}')

        self.assertEqual(completed.returncode, 1)

    def test_checks_escaped_credentials_in_earlier_duplicate_members(self):
        escaped = "".join(f"\\u{ord(character):04x}" for character in AUDITED[0])
        completed = self.check(
            '{"reviews":[{"summary":"' + escaped + '","summary":"clean"}]}'
        )

        self.assertEqual(completed.returncode, 1)
        self.assertNotIn(AUDITED[0], completed.stderr)

    def test_decoded_json_with_an_unpaired_surrogate_is_checked(self):
        escaped = "".join(f"\\u{ord(character):04x}" for character in AUDITED[0])
        for text, expected in (("", 0), (escaped, 1)):
            with self.subTest(expected=expected):
                completed = self.check(r'"\ud800' + text + '"')
                self.assertEqual(completed.returncode, expected, completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)

    def test_unexpected_error_returns_status_two_with_a_fixed_message(self):
        self.audit.write_text(r'["\ud800"]', encoding="utf-8")
        completed = self.check("private output text")

        self.assertEqual(completed.returncode, 2)
        self.assertEqual(
            completed.stderr, "::error::The runtime credential check could not run.\n"
        )
        self.assertEqual(completed.stdout, "")

    def test_checks_the_bedrock_bearer_token(self):
        completed = self.check(
            "bedrock-bearer-token",
            extra_environment={"AWS_BEARER_TOKEN_BEDROCK": "bedrock-bearer-token"},
        )

        self.assertEqual(completed.returncode, 1)
        self.assertNotIn("bedrock-bearer-token", completed.stderr)

    def test_rejects_a_missing_or_invalid_audit(self):
        for content in (None, "{}", "[]", '[""]', "not json"):
            with self.subTest(content=content):
                audit = self.root / "bad-audit.json"
                audit.unlink(missing_ok=True)
                if content is not None:
                    audit.write_text(content, encoding="utf-8")

                completed = self.check("clean", audit=audit)

                self.assertEqual(completed.returncode, 2)
                self.assertIn("runtime credential audit is invalid",
                              completed.stderr)

    def test_rejects_a_missing_output_file(self):
        completed = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                str(self.audit),
                str(self.root / "missing.json"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 2)
        self.assertIn("cannot read model output", completed.stderr)

    def test_a_match_takes_precedence_over_an_unreadable_input(self):
        output = self.root / "output.json"
        output.write_text(json.dumps({"summary": AUDITED[0]}), encoding="utf-8")
        completed = subprocess.run(
            [
                sys.executable, str(SCRIPT), str(self.audit),
                str(self.root / "missing.json"), str(output),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn("output.json contains a runtime credential", completed.stderr)

    def test_the_server_token_is_still_checked_if_the_audit_cannot_be_read(self):
        completed = self.check(SERVER_TOKEN, audit=self.root / "missing.json")

        self.assertEqual(completed.returncode, 1, completed.stderr)

    def test_values_without_an_audit_come_from_the_environment(self):
        # The issue worker calls this function directly, and passes no audit
        # path when its environment names none.
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "import check_runtime_credentials as check; "
                "print([value.decode() for value in "
                "check.runtime_credential_values(None)])",
                str(SCRIPT.parent),
            ],
            env={"PATH": os.environ.get("PATH", ""), "GH_TOKEN": "gh-token"},
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "['gh-token']")


if __name__ == "__main__":
    unittest.main()
