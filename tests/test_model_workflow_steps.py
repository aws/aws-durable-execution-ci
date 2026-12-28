from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from textwrap import dedent

from test_model_job import JobFixture, REPO, process_alive, wait_file

CODEX_REVIEW = "Review pull request with Codex on Amazon Bedrock"
ISSUE_TRIAGE = "Classify issue with Codex on Amazon Bedrock"
ISSUE_WORKER = "Implement current issue work with Codex"
NOTIFY = "Generate concise notification summary"

UNENCODABLE_REVIEWS = (
    r'{"summary":"\ud800","comments":[]}',
    r'{"summary":"OK","comments":[{"\udc00":"value"}]}',
)


class ModelWorkflowStepTest(JobFixture):
    def run_step(self, workflow_name, step_name, **env):
        workflow = (REPO / f".github/workflows/{workflow_name}.yml").read_text()
        block = workflow.split(f"      - name: {step_name}\n", 1)[1].split("\n      - name:", 1)[0]
        header, _, body = block.split("        run: ", 1)[1].partition("\n")
        command = header
        if header == "|":
            lines = []
            for line in body.splitlines():
                if line and not line.startswith("          "):
                    break
                lines.append(line)
            command = dedent("\n".join(lines))
        result = self.run_process(["bash", "--noprofile", "--norc", "-c", command], **env)
        result.stdout = re.sub(r"(?m)^::add-mask::[0-9a-f]{64}\n", "", result.stdout)
        return result

    def prepare_review(self):
        self.toolkit(".ai-review-toolkit/scripts")
        self.write("prompt.txt", "Review the diff.")

    def test_codex_review_uploads_canonical_json_without_printing_transcripts(self):
        self.prepare_review()
        self.codex_returns(r'{"summary":"discarded\u0000duplicate","summary":"OK","comments":[]}')
        result = self.run_step("codex-review", CODEX_REVIEW)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "Codex returned a valid review.\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual((self.root / "codex-review.json").read_text(), '{"summary":"OK","comments":[]}\n')
        self.assertFalse((self.root / "codex-review-credential-server").exists())

    def test_codex_review_checks_escaped_credentials_in_duplicate_members_on_any_status(self):
        self.prepare_review()
        for status in (0, 7):
            with self.subTest(status=status):
                review = self.write("codex-review.json", "Stale review")
                self.codex_returns(r'{"summary":"\u0069ssued-credential","summary":"OK","comments":[]}', status)
                result = self.run_step("codex-review", CODEX_REVIEW)
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(result.stdout, "::error::Codex output failed the runtime credential check.\n")
                self.assertEqual(result.stderr, "")
                self.assertFalse(review.exists())
                self.assertFalse((self.root / "codex-review-credential-server").exists())

    def test_codex_review_retries_on_invalid_shape_and_nul(self):
        self.prepare_review()
        for review in (
            r'{"summary":"with\u0000NUL","comments":[]}',
            r'{"summary":"OK","comments":[{"\u0000name":"value"}]}',
            '{"summary":"   ","comments":[]}',
            r'{"summary":"\u0085\u00a0\u2000\u202f\u3000","comments":[]}',
            '{"summary":"OK","comments":[]} {}',
            '{"summary":"OK","comments":[],"extra":null}',
            json.dumps({"summary": "a" * 4001, "comments": []}),
        ):
            with self.subTest(review=review):
                self.codex_returns(review)
                result = self.run_step("codex-review", CODEX_REVIEW)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn("Codex attempt 2 returned invalid review output.", result.stdout)
                self.assertNotIn("private model", result.stdout + result.stderr)
                self.assertFalse((self.root / "codex-review.json").exists())

    def test_codex_review_retries_model_failure_then_uploads_the_valid_review(self):
        self.prepare_review()
        self.codex_returns('{"summary":"OK","comments":[]}', first_status=7)
        result = self.run_step("codex-review", CODEX_REVIEW)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "::warning::Codex attempt 1 failed.\nCodex returned a valid review.\n")
        self.assertEqual(len((self.root / "model.jsonl").read_text().splitlines()), 2)
        self.assertEqual(sum("20m" in args for args in self.sudo_commands()), 2)

    def test_codex_review_retries_unencodable_strings_and_keys(self):
        self.prepare_review()
        valid = r'{"summary":"OK \ud83d\ude00","comments":[]}'
        for invalid in UNENCODABLE_REVIEWS:
            with self.subTest(review=invalid):
                attempts = self.root / "model.jsonl"
                attempts.unlink(missing_ok=True)
                self.codex_returns(valid, first_raw=invalid)
                result = self.run_step("codex-review", CODEX_REVIEW)
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual(result.stdout, "::warning::Codex attempt 1 returned invalid review output.\n"
                                               "Codex returned a valid review.\n")
                self.assertEqual(result.stderr, "")
                self.assertEqual(len(attempts.read_text().splitlines()), 2)
                self.assertEqual(json.loads((self.root / "codex-review.json").read_text(encoding="utf-8")),
                                 json.loads(valid))

    def test_review_serialization_rejects_nonfinite_numbers(self):
        self.prepare_review()
        self.codex_returns('{"summary":"OK","comments":[1e400]}')
        result = self.run_step("codex-review", CODEX_REVIEW)
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "::error::Codex review could not be written as JSON.\n")
        self.assertFalse((self.root / "codex-review.json").exists())

    def test_codex_review_accepts_a_bom_and_uses_jq_summary_whitespace(self):
        self.prepare_review()
        self.codex_returns('\ufeff' + r'{"summary":"\u001c","comments":[]}')
        result = self.run_step("codex-review", CODEX_REVIEW)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(json.loads((self.root / "codex-review.json").read_text()),
                         {"summary": "\x1c", "comments": []})

    def test_codex_review_cleans_launch_files_when_stdin_cannot_open(self):
        self.toolkit(".ai-review-toolkit/scripts")
        self.codex_returns('{"summary":"OK","comments":[]}')
        result = self.run_step("codex-review", CODEX_REVIEW)
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "::error::Codex input or log could not be opened.\n")
        self.assertFalse((self.root / "model.jsonl").exists())
        self.assert_no_launch_files()

    def test_codex_review_fails_without_retry_when_copy_cannot_run(self):
        self.prepare_review()
        self.codex_returns('{"summary":"OK","comments":[]}')
        result = self.run_step("codex-review", CODEX_REVIEW, FAILURE="copy")
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(
            result.stdout, "::error::Codex output could not be copied for the runtime credential check.\n",
        )
        self.assertEqual(result.stderr, "")
        self.assertFalse((self.root / "codex-review.json").exists())

    def prepare_triage(self):
        self.toolkit("scripts")
        for name in ("prompt.md", "context.json", "output-schema.json"):
            self.write(f".ai-issue-triage-context/{name}", "{}")

    def test_triage_hides_model_and_validator_output_and_retries(self):
        self.prepare_triage()
        self.codex_returns('{"labels":["invalid label"]}')
        self.write(
            "scripts/issue_triage.py",
            "import sys\nprint('private invalid label', file=sys.stderr)\nsys.exit(1)\n",
        )
        result = self.run_step("issue-triage", ISSUE_TRIAGE)
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("Codex attempt 2 returned invalid issue labels.", result.stdout)
        self.assertNotIn("private", result.stdout + result.stderr)
        self.assertFalse((self.root / "codex-triage-credential-server").exists())
        self.assertFalse((self.root / "issue-triage.json").exists())

    def test_triage_delegates_json_to_validator_and_retries_a_killed_validator(self):
        self.prepare_triage()
        self.codex_returns(r'{"labels":["discarded\u0000duplicate"],"labels":["ok"]}')
        self.write("scripts/issue_triage.py", """
import json
import os
import signal
import sys
from pathlib import Path
raw, _, validated = map(Path, sys.argv[2:])
marker = Path(os.environ["RUNNER_TEMP"]) / "first-validation"
if not marker.exists():
    marker.touch()
    os.kill(os.getpid(), signal.SIGKILL)
validated.write_text(json.dumps(json.loads(raw.read_text())))
""")
        result = self.run_step("issue-triage", ISSUE_TRIAGE)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout,
                         "::warning::Codex attempt 1 returned invalid issue labels.\n"
                         "Codex returned valid issue labels.\n")
        self.assertEqual(json.loads((self.root / "issue-triage.json").read_text()), {"labels": ["ok"]})
        self.assertEqual(sum("12m" in args for args in self.sudo_commands()), 2)

    def prepare_worker(self):
        self.toolkit("toolkit/scripts")
        self.write("toolkit/.github/prompts/codex-issue-implementation.md", "Implement the issue.")
        self.write("toolkit/.github/prompts/codex-issue-implementation-schema.json", "{}")
        self.write("codex-implementation-context.json", "{}")
        self.write(
            "toolkit/scripts/codex_issue_implementation.py",
            """
import os
import sys
from pathlib import Path
if sys.argv[1] == "trusted-instructions":
    Path(sys.argv[3]).write_text("{}")
else:
    raw, state, artifact, patch = map(Path, sys.argv[2:6])
    assert raw.parent == artifact.parent == patch.parent
    assert artifact.parent.name == "codex-credential-proxy"
    assert not (state.parent / artifact.name).exists()
    print("private validator stdout")
    print("private validator stderr", file=sys.stderr)
    artifact.write_text(os.environ.get("FIXTURE_ARTIFACT", "{}"))
    patch.write_text("fixture patch")
    sys.exit(int(os.environ["VALIDATION_STATUS"]))
""",
        )
        self.codex_returns("{}")

    def test_worker_stages_bundle_and_maps_trusted_refusal(self):
        self.prepare_worker()
        for status, expected in (
            (0, "Codex implementation passed validation."),
            (1, "::error::Codex implementation failed validation."),
            (3, "::error title=Workflow changes are not allowed::"),
        ):
            with self.subTest(status=status):
                result = self.run_step("codex-issue-worker", ISSUE_WORKER, VALIDATION_STATUS=str(status))
                self.assertEqual(result.returncode, int(status != 0), result)
                self.assertTrue(result.stdout.startswith(expected), result)
                self.assertNotIn("private", result.stdout + result.stderr)
                for suffix in ("-result.json", "-artifact.json", ".patch"):
                    self.assertEqual((self.root / f"codex-implementation{suffix}").exists(), status == 0)
                self.assertFalse((self.root / "codex-credential-proxy").exists())
        probe = json.loads((self.root / "probes.jsonl").read_text().splitlines()[0])
        model, _ = json.loads((self.root / "model.jsonl").read_text().splitlines()[0])
        self.assertEqual(probe[1:5], model[2:6])
        self.assertEqual(probe[5:7], ["--permission-profile", "worker"])
        self.assertEqual(model[6:8], ["--config", 'default_permissions="worker"'])

    def test_worker_checks_bundle_and_requires_cleanup_before_install(self):
        self.prepare_worker()
        for env in ({"FIXTURE_ARTIFACT": '{"text":"issued-credential"}'},
                    {"FAILURE": "stop"}, {"FAILURE": "remove-output"}):
            with self.subTest(env=env):
                result = self.run_step("codex-issue-worker", ISSUE_WORKER, VALIDATION_STATUS="0", **env)
                self.assertEqual(result.returncode, 1, result)
                self.assertFalse((self.root / "codex-implementation-artifact.json").exists())
                self.assertFalse((self.root / "codex-implementation.patch").exists())
                self.assertFalse((self.root / "codex-implementation-result.json").exists())
                self.assertFalse((self.root / "codex-credential-proxy").exists())

    def test_worker_delegates_model_json_to_its_validator(self):
        self.prepare_worker()
        raw = r'{"summary":"discarded\u0000duplicate","summary":"checked"}'
        self.codex_returns(raw)
        result = self.run_step("codex-issue-worker", ISSUE_WORKER, VALIDATION_STATUS="0")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual((self.root / "codex-implementation-result.json").read_text(), raw)

    def prepare_notification(self):
        self.toolkit(".notification-toolkit/scripts", ("summarize_notification.py",))
        self.write("notification-summary/prompt.txt", "Summarize the event.")
        self.write("notification-summary/context.json", "{}")

    def test_notify_rejects_credential_that_normalization_forms(self):
        self.prepare_notification()
        self.codex_returns("left https://example.invalid right")
        raw = self.write("notification-summary/raw-summary.txt", "Stale summary")
        result = self.run_step("notify", NOTIFY, AUDIT_CONTENT='["left right"]')
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "::error::Codex output failed the runtime credential check.\n")
        self.assertEqual((self.root / "github-output").read_text(), "credential-check=credential-found\n")
        self.assertFalse(raw.exists())

    def test_notify_distinguishes_credential_path_failure_from_checked_fallback(self):
        self.prepare_notification()
        for failure, raw, model_status, expected, published in (
            ("discard", "Valid summary", 0, 1, False),
            ("copy", "Valid summary", 0, 1, False),
            ("remove-output", "Valid summary", 0, 1, False),
            ("stop", "Valid summary", 0, 1, False),
            ("launch", "Valid summary", 0, 1, False),
            ("sweep", "Valid summary", 0, 1, False),
            ("server", "Valid summary", 0, 1, False),
            ("", "Valid summary", 7, 0, False),
            ("", "Valid summary", 124, 0, False),
            ("", None, 0, 0, False),
            ("", "", 0, 0, False),
            ("", "Valid summary", 0, 0, True),
        ):
            with self.subTest(failure=failure, raw=raw, model_status=model_status):
                output = self.write("github-output", "")
                destination = self.write("notification-summary/raw-summary.txt", "Stale summary")
                self.codex_returns(raw, model_status)
                result = self.run_step("notify", NOTIFY, FAILURE=failure)
                self.assertEqual(result.returncode, expected, result)
                self.assertEqual(output.read_text(), "credential-check=failed\n" if expected else "")
                self.assertNotIn("private", result.stdout + result.stderr)
                if not expected:
                    self.assertEqual(result.stdout + result.stderr, "")
                self.assertEqual(destination.exists(), published)
                self.assertFalse((self.root / "codex-summary-credential-server").exists())

    def test_notify_uses_fallback_after_checked_model_failure(self):
        self.prepare_notification()
        self.codex_returns("Unused summary", 7)
        event = self.write("event.json", json.dumps({"issue": {"title": "Add retries"}}))
        generate = self.run_step("notify", NOTIFY)
        self.assertEqual(generate.returncode, 0, generate)
        finalize = self.run_step(
            "notify", "Finalize notification summary", GENERATE_OUTCOME="success",
            GITHUB_EVENT_NAME="issues", GITHUB_EVENT_PATH=str(event),
        )
        self.assertEqual(finalize.returncode, 0, finalize)
        self.assertEqual((self.root / "github-output").read_text(), "summary=Issue: Add retries\n")

    def test_gnu_model_timeout_goes_through_the_notify_credential_check(self):
        self.prepare_notification()
        for raw, status, output in (
            ("clean summary", 0, ""),
            ("issued-credential", 1, "credential-check=credential-found\n"),
        ):
            with self.subTest(raw=raw):
                self.codex_returns(raw, pause=True)
                record = self.write("github-output", "")
                result = self.run_step("notify", NOTIFY, SHORT_MODEL="1")
                self.assertEqual(result.returncode, status, result)
                self.assertEqual(record.read_text(), output)
                self.assertFalse((self.root / "notification-summary/raw-summary.txt").exists())

    def test_notify_first_credential_failure_annotates_and_uses_event_summary(self):
        self.prepare_notification()
        self.codex_returns("Unused summary")
        event = self.write("event.json", json.dumps({"issue": {"title": "Add retries"}}))
        output = self.root / "github-output"
        for env, message in (
            ({"FAILURE": "sts-error"},
             "Could not get initial AWS role credentials: AWS STS returned HTTP 403 (AccessDenied)."),
            ({"FAILURE": "sts-encoding"},
             "Could not get initial AWS role credentials: AWS STS returned HTTP 403."),
            ({"ACTIONS_ID_TOKEN_REQUEST_TOKEN": ""},
             "ACTIONS_ID_TOKEN_REQUEST_TOKEN is not set in the job environment."),
            ({"ACTIONS_ID_TOKEN_REQUEST_URL": ""},
             "ACTIONS_ID_TOKEN_REQUEST_URL is not set in the job environment."),
            ({"FAILURE": "oidc-timeout", "SHORT_STARTUP": "1"},
             "could not get initial AWS role credentials: the request did not finish in time."),
        ):
            with self.subTest(env=env):
                output.unlink(missing_ok=True)
                raw = self.write("notification-summary/raw-summary.txt", "Stale summary")
                generate = self.run_step("notify", NOTIFY, **env)
                self.assertEqual(generate.returncode, 0, generate)
                self.assertEqual(generate.stdout, f"::error::{message}\n")
                if env.get("FAILURE") == "oidc-timeout":
                    self.assertTrue((self.root / "oidc-started").is_file())
                self.assertFalse(output.exists())
                self.assertFalse((self.root / "model.jsonl").exists())
                self.assertFalse(raw.exists())
                self.assertFalse((self.root / "codex-summary-credential-server").exists())
                finalize = self.run_step(
                    "notify", "Finalize notification summary", GENERATE_OUTCOME="success",
                    GITHUB_EVENT_NAME="issues", GITHUB_EVENT_PATH=str(event),
                )
                self.assertEqual(finalize.returncode, 0, finalize)
                self.assertEqual(output.read_text(), "summary=Issue: Add retries\n")

    def test_other_model_jobs_fail_when_the_first_credential_request_fails(self):
        self.prepare_review()
        self.prepare_triage()
        self.prepare_worker()
        self.private_toolkit()
        for workflow, step, state in (
            ("codex-review", CODEX_REVIEW, "codex-review-credential-server"),
            ("issue-triage", ISSUE_TRIAGE, "codex-triage-credential-server"),
            ("codex-issue-worker", ISSUE_WORKER, "codex-credential-proxy"),
            ("claude-review", "Start AWS credential server for Claude", "claude-credential-server"),
        ):
            with self.subTest(workflow=workflow):
                result = self.run_step(workflow, step, FAILURE="sts-error")
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(result.stdout,
                                 "::error::Could not get initial AWS role credentials: AWS STS returned HTTP 403 (AccessDenied).\n")
                self.assertFalse((self.root / state).exists())
                self.assertFalse((self.root / "model.jsonl").exists())

    def test_notify_finalize_passes_through_finalizer_stderr_and_status(self):
        self.prepare_notification()
        self.write(".notification-toolkit/scripts/summarize_notification.py", """
import sys
import os
assert sys.argv[1] == "finalize"
assert "AWS_ACCESS_KEY_ID" not in os.environ
print("Fixture finalizer diagnostic.", file=sys.stderr)
raise SystemExit(2)
""")
        result = self.run_step("notify", "Finalize notification summary", GENERATE_OUTCOME="success",
                               AWS_ACCESS_KEY_ID="fixture-inherited-key")
        self.assertEqual(result.returncode, 2, result)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "Fixture finalizer diagnostic.\n")

    def test_notify_preserves_a_match_when_copy_or_cleanup_fails(self):
        self.prepare_notification()
        for failure, diagnostic in (
            ("stop", "The notification credential server could not be stopped."),
            ("remove-output", "Codex output directory could not be removed."),
            ("copy", "Codex output could not be copied for the runtime credential check."),
        ):
            with self.subTest(failure=failure):
                output = self.write("github-output", "")
                self.codex_returns("Model summary", log="issued-credential")
                result = self.run_step("notify", NOTIFY, FAILURE=failure)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn(f"::error::{diagnostic}", result.stdout)
                self.assertNotIn("issued-credential", result.stdout + result.stderr)
                self.assertEqual(output.read_text(), "credential-check=credential-found\n")

    def test_notify_fails_when_credential_check_output_cannot_be_written(self):
        self.prepare_notification()
        self.codex_returns("issued-credential")
        output = self.root / "unwritable-output"
        output.mkdir()
        result = self.run_step("notify", NOTIFY, GITHUB_OUTPUT=str(output))
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("::error::Could not record the notification credential check result.", result.stdout)
        self.assertFalse((self.root / "notification-summary/raw-summary.txt").exists())
        report = self.run_step("notify", "Fail on a failed credential check", CREDENTIAL_CHECK="")
        self.assertEqual(report.returncode, 1, report)
        self.assertIn("The credential check could not run to completion", report.stdout)

    def test_claude_aborts_generate_in_debug_mode(self):
        result = self.run_step("claude-review", "Reject debug logging for Claude review")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("::error::Claude review does not run with debug logging", result.stdout)

    def test_claude_clears_checks_and_saves_the_pinned_execution_file(self):
        started = self.start_claude()
        self.assertEqual(started.returncode, 0, started)
        try:
            execution = self.write("claude-execution-output.json", "stale execution")
            unrelated = self.write("unrelated.json", "unrelated content")
            result = self.run_step("claude-review", "Clear Claude execution output")
            self.assertEqual(result.returncode, 0, result)
            self.assertFalse(execution.exists())
            cases = (
                ('{"summary":"OK","comments":[]}', "success", 0, True),
                (r'{"summary":"with\u0000NUL","comments":[]}', "success", 1, False),
                (r'{"summary":"earlier","summary":"OK","comments":[]}', "success", 0, True),
                (r'{"summary":"\u0069ssued-credential","comments":[]}', "failure", 1, False),
                ('{"summary":"OK","comments":[]}', "failure", 0, False),
            )
            for raw, outcome, status, saved in cases:
                with self.subTest(raw=raw, outcome=outcome):
                    execution.write_text(r'[{"type":"assistant","text":"unrelated\u0000NUL"},'
                                         '{"type":"result","structured_output":' + raw + "}]")
                    result = self.run_step("claude-review", "Save Claude review", REVIEW_OUTCOME=outcome,
                                           CLAUDE_EXECUTION_FILE=str(unrelated))
                    self.assertEqual(result.returncode, status, result)
                    self.assertEqual((self.root / "claude-review.json").exists(), saved)
                    if saved:
                        self.assertEqual(json.loads((self.root / "claude-review.json").read_text()),
                                         {"summary": "OK", "comments": []})
                    self.assertFalse(execution.exists())
                    self.assertTrue(unrelated.exists())
        finally:
            result = self.stop_claude()
            self.assertEqual(result.returncode, 0, result)

    def test_claude_requires_one_result_and_rejects_nonfinite_review_numbers(self):
        self.assertEqual(self.start_claude().returncode, 0)
        try:
            valid = '{"type":"result","structured_output":{"summary":"OK","comments":[]}}'
            nonfinite = valid.replace("[]", "[1e400]")
            for messages, diagnostic in (
                (f"[{valid},{valid}]", "Claude returned invalid structured review output."),
                (f"[{nonfinite}]", "Claude review could not be written as JSON."),
            ):
                with self.subTest(messages=messages):
                    execution = self.write("claude-execution-output.json", messages)
                    result = self.run_step("claude-review", "Save Claude review", REVIEW_OUTCOME="success")
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(result.stdout, f"::error::{diagnostic}\n")
                    self.assertFalse((self.root / "claude-review.json").exists())
                    self.assertFalse(execution.exists())
        finally:
            self.assertEqual(self.stop_claude().returncode, 0)

    def test_claude_rejects_unencodable_review_strings_and_keys(self):
        self.assertEqual(self.start_claude().returncode, 0)
        try:
            for review in UNENCODABLE_REVIEWS:
                with self.subTest(review=review):
                    execution = self.write("claude-execution-output.json",
                                           '[{"type":"result","structured_output":' + review + "}]")
                    result = self.run_step("claude-review", "Save Claude review", REVIEW_OUTCOME="success")
                    self.assertEqual(result.returncode, 1, result)
                    self.assertEqual(result.stdout, "::error::Claude returned invalid structured review output.\n")
                    self.assertEqual(result.stderr, "")
                    self.assertFalse((self.root / "claude-review.json").exists())
                    self.assertFalse(execution.exists())
        finally:
            self.assertEqual(self.stop_claude().returncode, 0)

    def test_claude_save_clears_execution_file_when_token_or_destination_fails(self):
        self.private_toolkit()
        for token in ("", "test-server-token"):
            with self.subTest(token_present=bool(token)):
                execution = self.write("claude-execution-output.json", "[]")
                self.write("claude-credential-server/server.json", json.dumps({"token": token}))
                if token:
                    (self.root / "claude-review.json").mkdir()
                result = self.run_step("claude-review", "Save Claude review", REVIEW_OUTCOME="success")
                self.assertEqual(result.returncode, 1, result)
                self.assertFalse(execution.exists())

    def test_claude_stop_continues_after_launch_directory_error(self):
        started = self.start_claude()
        self.assertEqual(started.returncode, 0, started)
        self.write("model-launch-claude-review", "invalid")
        result = self.stop_claude()
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("::error::Claude launch directory is invalid.", result.stdout)
        self.assertFalse(Path(self.env["CLAUDE_STATE_DIR"]).exists())

    def test_claude_toolkit_failure_leaves_no_directory(self):
        self.toolkit(".ai-review-toolkit/scripts")
        self.write(".ai-review-toolkit/scripts/run_claude_isolated.py",
                   (REPO / "scripts/run_claude_isolated.py").read_text())
        Path(self.env["GITHUB_OUTPUT"]).mkdir()
        result = self.run_step("claude-review", "Prepare private Claude toolkit")
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "::error::Could not prepare the private Claude toolkit.\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(list(self.root.glob("claude-review-toolkit.*")), [])

    def test_claude_stops_after_workspace_toolkit_moves(self):
        scripts = self.toolkit(".ai-review-toolkit/scripts")
        self.write(".ai-review-toolkit/scripts/run_claude_isolated.py",
                   (REPO / "scripts/run_claude_isolated.py").read_text())
        result = self.run_step("claude-review", "Prepare private Claude toolkit")
        self.assertEqual(result.returncode, 0, result)
        output = Path(self.env["GITHUB_OUTPUT"])
        toolkit = Path(output.read_text().strip().removeprefix("path="))
        self.assertEqual(stat.S_IMODE(toolkit.stat().st_mode), 0o700)
        self.assertEqual({p.name for p in toolkit.iterdir()}, {
            "model_job.py", "serve_aws_credentials.py", "check_runtime_credentials.py", "run_claude_isolated.py",
        })
        for copied in toolkit.iterdir():
            self.assertEqual(copied.read_bytes(), (scripts / copied.name).read_bytes())
            self.assertEqual(stat.S_IMODE(copied.stat().st_mode), 0o700)
        self.assertTrue(os.access(toolkit / "run_claude_isolated.py", os.X_OK))
        self.env["CLAUDE_TOOLKIT_DIR"] = str(toolkit)
        output.write_text("")
        started = self.run_step("claude-review", "Start AWS credential server for Claude")
        self.assertEqual(started.returncode, 0, started)
        self.assertEqual(output.read_text(), "")
        scripts.parent.rename(self.root / "moved-workspace-toolkit")
        result = self.run_step("claude-review", "Stop AWS credential server")
        self.assertEqual(result.returncode, 0, result)
        self.assertFalse(process_alive(int(wait_file(self.root / "server.pid"))))
