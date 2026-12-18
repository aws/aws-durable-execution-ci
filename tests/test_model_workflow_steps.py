import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent


REPO = Path(__file__).resolve().parents[1]
CODEX_REVIEW = "Review pull request with Codex on Amazon Bedrock"
ISSUE_TRIAGE = "Classify issue with Codex on Amazon Bedrock"
ISSUE_WORKER = "Implement current issue work with Codex"
NOTIFY = "Generate concise notification summary"

STUBS = """source "$REAL_CREDENTIAL_HELPERS"
start_aws_credential_server() {
  AWS_CREDENTIAL_SERVER_DIR="$1"
  AWS_CREDENTIAL_SERVER_AUDIT="$1/credentials.json"
  AWS_CREDENTIAL_SERVER_URI=http://127.0.0.1:1/credentials
  AWS_CREDENTIAL_SERVER_TOKEN=server-token
  install -d -m 700 "$1"
  if [[ "$FAILURE" != checker ]]; then
    printf '%s\\n' "$AUDIT_CONTENT" > "$AWS_CREDENTIAL_SERVER_AUDIT"
  fi
  if [[ "$FAILURE" == normalize-write ]]; then
    mkdir "$1/normalized-summary.txt"
  fi
  shift
  if (( $# )); then printf '%s\\n' "$@" > "$RUNNER_TEMP/probe-args"; fi
}
check_aws_credential_server_unreachable() { :; }
model_launch_directory() { printf '%s/launch/%s\\n' "$RUNNER_TEMP" "$1"; }
if [[ "$FAILURE" == launch-directory ]]; then
  model_launch_directory() { return 1; }
fi
if [[ "$FAILURE" == identity ]]; then
  id() { return 1; }
fi
if [[ "$FAILURE" == stop ]]; then
  stop_aws_credential_server() { rm -rf -- "$AWS_CREDENTIAL_SERVER_DIR"; return 1; }
fi
if [[ "$FAILURE" == discard-cleanup ]]; then
  discard_model_launch() { [[ "${FUNCNAME[1]:-}" != cleanup ]]; }
fi
sudo() {
  if [[ "$1" == -u ]]; then
    shift 2
    if [[ "$1" == -- ]]; then shift; fi
  fi
  local command="$1"; shift
  if [[ "$FAILURE" == copy && "$command" == /usr/bin/python3 ]]; then
    echo 'private copy diagnostic' >&2
    return 1
  fi
  if [[ "$FAILURE" == launch && "$command" == /usr/bin/env ]]; then
    return 1
  fi
  if [[ "$FAILURE" == identity && "$command" == chown ]]; then
    touch "$RUNNER_TEMP/chown-attempted"
    return 0
  fi
  if [[ "$FAILURE" == discard && "$command" == /bin/rm && ! -e "$RUNNER_TEMP/discard-failed" ]]; then
    touch "$RUNNER_TEMP/discard-failed"
    return 1
  fi
  if [[ "$FAILURE" == remove-output && "$command" == rm && "$1" == -rf ]]; then
    return 1
  fi
  local -a args=()
  while (( $# )); do
    case "$command:$1" in
      install:-o|install:-g)
        shift 2 ;;
      find:-user)
        [[ "$2" == claude-review ]] || return 1
        args+=(-user "$(id -un)"); shift 2 ;;
      *) args+=("$1"); shift ;;
    esac
  done
  "$command" "${args[@]}"
}
"""


class ModelWorkflowStepTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {
            **os.environ,
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
            "AWS_ACCESS_KEY_ID": "test-key",
            "AWS_SECRET_ACCESS_KEY": "test-secret",
            "AWS_SESSION_TOKEN": "test-session",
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
            "REAL_CREDENTIAL_HELPERS": str(REPO / "scripts/start_aws_credential_server.sh"),
            "REVIEW_PROMPT_PATH": str(self.root / "prompt.txt"),
            "RUNNER_TEMP": str(self.root),
            "TMPDIR": str(self.root),
            "TOOLKIT_PATH": str(self.root / "toolkit"),
        }

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def stub_toolkit(self, path):
        self.write(f"{path}/scripts/start_aws_credential_server.sh", STUBS)

    def stub_private_claude_toolkit(self):
        shared = self.write("private-claude-toolkit/start_aws_credential_server.sh", STUBS)
        self.env["CLAUDE_TOOLKIT_DIR"] = str(shared.parent)

    def codex_returns(self, raw, status=0, *, log="private model stdout"):
        write_result = f"output.write_text({raw!r})\n" if raw is not None else ""
        self.write(
            "codex",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"Path({str(self.root / 'model-args')!r}).write_text(json.dumps(sys.argv[1:]))\n"
            "output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n"
            f"{write_result}"
            f"print({log!r})\n"
            "print('private model stderr', file=sys.stderr)\n"
            f"sys.exit({status})\n",
        ).chmod(0o755)

    def run_step(self, workflow_name, step_name, **env):
        workflow = (REPO / f".github/workflows/{workflow_name}.yml").read_text()
        block = workflow.split(f"      - name: {step_name}\n", 1)[1].split("\n      - name:", 1)[0]
        header, _, body = block.split("        run: ", 1)[1].partition("\n")
        run = header
        if header == "|":
            lines = []
            for line in body.splitlines():
                if line and not line.startswith("          "):
                    break
                lines.append(line)
            run = dedent("\n".join(lines))
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", run],
            cwd=self.root,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_codex_review_uploads_canonical_json_without_printing_transcripts(self):
        self.stub_toolkit(".ai-review-toolkit")
        self.write("prompt.txt", "Review the diff.")
        self.codex_returns('{"summary":"Earlier text", "comments": [], "summary":"OK"}')

        result = self.run_step("codex-review", CODEX_REVIEW)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "Codex returned a valid review.\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            (self.root / "codex-review.json").read_text(),
            '{"summary":"OK","comments":[]}\n',
        )
        self.assertFalse((self.root / "codex-review-credential-server").exists())

    def test_codex_review_rejects_escaped_credentials_in_duplicate_members(self):
        self.stub_toolkit(".ai-review-toolkit")
        self.write("prompt.txt", "Review the diff.")
        raw = r'{"summary":"\u0069ssued-credential", "comments": [], "summary":"OK"}'
        for model_status in (0, 7):
            with self.subTest(model_status=model_status):
                review = self.write("codex-review.json", "Stale review")
                self.codex_returns(raw, model_status)

                result = self.run_step("codex-review", CODEX_REVIEW)

                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(
                    result.stdout,
                    "::error::Codex output failed the runtime credential check.\n",
                )
                self.assertEqual(result.stderr, "")
                self.assertFalse(review.exists())
                self.assertFalse((self.root / "codex-review-credential-server").exists())

    def test_codex_review_rejects_nul_in_review_strings(self):
        self.stub_toolkit(".ai-review-toolkit")
        self.write("prompt.txt", "Review the diff.")
        for review in (
            {"summary": "with\0NUL", "comments": []},
            {"summary": "OK", "comments": [{"body": "with\0NUL"}]},
        ):
            with self.subTest(review=review):
                self.codex_returns(json.dumps(review))
                result = self.run_step("codex-review", CODEX_REVIEW)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("Codex attempt 2 returned invalid review output.", result.stdout)
                self.assertNotIn("private model", result.stdout + result.stderr)
                self.assertFalse((self.root / "codex-review.json").exists())

    def test_codex_review_cleans_launch_files_when_stdin_cannot_open(self):
        self.stub_toolkit(".ai-review-toolkit")
        self.codex_returns('{"summary":"OK","comments":[]}')

        result = self.run_step("codex-review", CODEX_REVIEW)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "::error::Codex input or log could not be opened.\n")
        self.assertFalse((self.root / "model-args").exists())
        launch_dir = self.root / "launch/codex-review"
        self.assertEqual(list(launch_dir.iterdir()), [])

    def test_codex_review_fails_without_retry_when_copy_cannot_run(self):
        self.stub_toolkit(".ai-review-toolkit")
        self.write("prompt.txt", "Review the diff.")
        self.codex_returns('{"summary":"OK","comments":[]}')

        result = self.run_step("codex-review", CODEX_REVIEW, FAILURE="copy")

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stdout,
            "::error::Codex output could not be copied for the runtime credential check.\n",
        )
        self.assertEqual(result.stderr, "")
        self.assertFalse((self.root / "codex-review.json").exists())

    def test_triage_hides_model_and_rejected_label_diagnostics(self):
        self.stub_toolkit(".")
        for name in ("prompt.md", "context.json", "output-schema.json"):
            self.write(f".ai-issue-triage-context/{name}", "{}")
        self.codex_returns('{"labels":["rejected label"]}')
        self.write(
            "scripts/issue_triage.py",
            "import sys\nprint('private rejected label', file=sys.stderr)\nsys.exit(1)\n",
        )

        result = self.run_step("issue-triage", ISSUE_TRIAGE)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Codex attempt 2 returned invalid issue labels.", result.stdout)
        self.assertNotIn("private", result.stdout + result.stderr)
        self.assertFalse((self.root / "codex-triage-credential-server").exists())

        result = self.run_step("issue-triage", ISSUE_TRIAGE, FAILURE="copy")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stdout,
            "::error::Codex output could not be copied for the runtime credential check.\n",
        )
        self.assertEqual(result.stderr, "")

    def test_worker_captures_validator_output_and_uses_shared_profile(self):
        self.stub_toolkit("toolkit")
        self.write("toolkit/.github/prompts/codex-issue-implementation.md", "Implement the issue.")
        self.write("toolkit/.github/prompts/codex-issue-implementation-schema.json", "{}")
        self.write("codex-implementation-context.json", "{}")
        self.write(
            "toolkit/scripts/codex_issue_implementation.py",
            "import os, sys\nfrom pathlib import Path\n"
            "if sys.argv[1] == 'trusted-instructions':\n"
            "    Path(sys.argv[3]).write_text('{}')\n"
            "else:\n"
            "    print('private validator stdout')\n"
            "    print('private validator stderr', file=sys.stderr)\n"
            "    sys.exit(int(os.environ['VALIDATION_STATUS']))\n",
        )
        self.codex_returns("{}")

        diagnostics = {
            0: "Codex implementation passed validation.\n",
            1: "::error::Codex implementation failed validation.\n",
            3: (
                "::error title=Workflow changes are not allowed::"
                "Codex generated changes under .github/workflows, but workflow "
                "changes are not allowed for this request. Post a new "
                "`/ai implement --allow-workflow-changes` comment on the issue, "
                "or set the reusable workflow input `allow-workflow-changes: true`, then retry.\n"
            ),
        }
        for status, diagnostic in diagnostics.items():
            with self.subTest(status=status):
                result = self.run_step("codex-issue-worker", ISSUE_WORKER, VALIDATION_STATUS=str(status))
                self.assertEqual(result.returncode, int(status != 0), result.stderr)
                self.assertEqual(result.stdout, diagnostic)
                self.assertEqual(result.stderr, "")
                self.assertEqual((self.root / "codex-implementation-result.json").exists(), status == 0)
                self.assertFalse((self.root / "codex-credential-proxy").exists())

        probe = (self.root / "probe-args").read_text().splitlines()[3:]
        model = json.loads((self.root / "model-args").read_text())
        self.assertEqual(probe[-2:], ["--permission-profile", "worker"])
        self.assertEqual(probe[:-2], model[2:6])
        self.assertEqual(model[6:8], ["--config", 'default_permissions="worker"'])

        result = self.run_step(
            "codex-issue-worker", ISSUE_WORKER, FAILURE="identity", VALIDATION_STATUS="0",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.root / "chown-attempted").exists())

        result = self.run_step("codex-issue-worker", ISSUE_WORKER, FAILURE="copy", VALIDATION_STATUS="0")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stdout,
            "::error::Codex output could not be copied for the runtime credential check.\n",
        )
        self.assertEqual(result.stderr, "")
        self.assertFalse((self.root / "codex-implementation-result.json").exists())

    def prepare_notification(self):
        self.stub_toolkit(".notification-toolkit")
        (self.root / ".notification-toolkit/scripts/summarize_notification.py").symlink_to(
            REPO / "scripts/summarize_notification.py"
        )
        self.write("notification-summary/prompt.txt", "Summarize the event.")
        self.write("notification-summary/context.json", "{}")

    def test_notify_discards_output_when_normalization_forms_a_credential(self):
        self.prepare_notification()
        self.codex_returns("left https://example.invalid right")
        raw = self.write("notification-summary/raw-summary.txt", "Stale summary")

        result = self.run_step("notify", NOTIFY, AUDIT_CONTENT='["left right"]')

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "::error::Codex output failed the runtime credential check.\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            (self.root / "github-output").read_text(),
            "credential-check=credential-found\n",
        )
        self.assertFalse(raw.exists())
        self.assertFalse((self.root / "codex-summary-credential-server").exists())

    def test_notify_distinguishes_infrastructure_failure_from_model_failure(self):
        self.prepare_notification()
        output = self.root / "github-output"
        raw = self.root / "notification-summary/raw-summary.txt"
        cases = (
            ("discard", "Valid summary", 0, 1, "failed"),
            ("discard-cleanup", "Valid summary", 0, 1, "failed"),
            ("copy", "Valid summary", 0, 1, "failed"),
            ("checker", "Valid summary", 0, 1, "failed"),
            ("normalize-write", "Valid summary", 0, 1, "failed"),
            ("remove-output", "Valid summary", 0, 1, "failed"),
            ("stop", "Valid summary", 0, 1, "failed"),
            ("launch", "Valid summary", 0, 1, "failed"),
            ("", "Valid summary", 7, 0, ""),
            ("", "Valid summary", 124, 0, ""),
            ("", None, 0, 0, ""),
            ("", "", 0, 0, ""),
            ("", "Valid summary", 0, 0, ""),
        )
        for failure, text, model_status, expected_status, signal in cases:
            with self.subTest(failure=failure, text=text, model_status=model_status):
                output.write_text("")
                raw.write_text("Stale summary")
                self.codex_returns(text, model_status)
                result = self.run_step("notify", NOTIFY, FAILURE=failure)

                self.assertEqual(result.returncode, expected_status, result.stderr)
                self.assertEqual(output.read_text(), f"credential-check={signal}\n" if signal else "")
                self.assertNotIn("private", result.stdout + result.stderr)
                if not signal:
                    self.assertEqual(result.stdout + result.stderr, "")
                    self.assertEqual(raw.exists(), bool(text) and model_status == 0)
                self.assertFalse((self.root / "codex-summary-credential-server").exists())

    def test_notify_uses_fallback_after_generate_succeeds_on_model_failure(self):
        self.prepare_notification()
        self.codex_returns("Unused summary", 7)
        event = self.write("event.json", json.dumps({"issue": {"title": "Add retries"}}))

        generate = self.run_step("notify", NOTIFY)
        self.assertEqual(generate.returncode, 0, generate.stderr)
        self.assertEqual(generate.stdout + generate.stderr, "")
        finalize = self.run_step(
            "notify", "Finalize notification summary",
            GENERATE_OUTCOME="success", GITHUB_EVENT_NAME="issues", GITHUB_EVENT_PATH=str(event),
        )
        self.assertEqual(finalize.returncode, 0, finalize.stderr)
        self.assertEqual((self.root / "github-output").read_text(), "summary=Issue: Add retries\n")

    def test_notify_preserves_a_match_when_copy_or_cleanup_fails(self):
        self.prepare_notification()
        output = self.root / "github-output"
        for failure, diagnostic in (
            ("stop", "The notification credential server could not be stopped."),
            ("remove-output", "Codex output directory could not be removed."),
            ("discard-cleanup", "Codex launch environment could not be removed during cleanup."),
            ("copy", "Codex output could not be copied for the runtime credential check."),
        ):
            with self.subTest(failure=failure):
                output.write_text("")
                self.codex_returns("Model summary", log="issued-credential")
                result = self.run_step("notify", NOTIFY, FAILURE=failure)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"::error::{diagnostic}", result.stdout)
                self.assertNotIn("issued-credential", result.stdout + result.stderr)
                self.assertEqual(output.read_text(), "credential-check=credential-found\n")

    def test_notify_fails_when_the_credential_check_output_cannot_be_written(self):
        self.prepare_notification()
        self.codex_returns("issued-credential")
        output = self.root / "unwritable-output"
        output.mkdir()

        result = self.run_step("notify", NOTIFY, GITHUB_OUTPUT=str(output))

        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::Could not record the notification credential check result.", result.stdout)
        self.assertFalse((self.root / "notification-summary/raw-summary.txt").exists())
        report = self.run_step("notify", "Fail on a failed credential check", CREDENTIAL_CHECK="")
        self.assertEqual(report.returncode, 1)
        self.assertIn("The credential check could not run to completion", report.stdout)

    def test_claude_aborts_generate_in_debug_mode(self):
        result = self.run_step("claude-review", "Reject debug logging for Claude review")
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::Claude review does not run with debug logging", result.stdout)

    def test_claude_uses_and_cleans_the_pinned_execution_file(self):
        self.stub_private_claude_toolkit()
        execution = self.write("claude-execution-output.json", "stale execution")
        unrelated = self.write("unrelated.json", "unrelated content")
        audit = self.write("credentials.json", '["issued-credential"]')
        result = self.run_step("claude-review", "Clear Claude execution output")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(execution.exists())

        for summary, comments, status in (
            ("OK", [], 0),
            ("with\0NUL", [], 1),
            ("OK", [{"body": "with\0NUL"}], 1),
        ):
            with self.subTest(summary=summary, comments=comments):
                execution.write_text(json.dumps([{
                    "type": "result", "structured_output": {"summary": summary, "comments": comments},
                }]))
                result = self.run_step(
                    "claude-review", "Save Claude review",
                    REVIEW_OUTCOME="success",
                    CLAUDE_EXECUTION_FILE=str(unrelated),
                    AWS_CREDENTIAL_SERVER_TOKEN="server-token",
                    AWS_CREDENTIAL_SERVER_AUDIT=str(audit),
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual((self.root / "claude-review.json").exists(), status == 0)
                self.assertFalse(execution.exists())
                self.assertTrue(unrelated.exists())

        execution.write_text("leftover execution")
        leftover = self.write("launch/claude-review/env.leftover", "leftover launch environment")
        unrelated_launch_file = self.write("launch/claude-review/other", "untouched")
        result = self.run_step(
            "claude-review", "Stop AWS credential server",
            CREDENTIAL_SERVER_PID="", CREDENTIAL_SERVER_DIR="", CREDENTIAL_SERVER_STARTTIME="",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(execution.exists())
        self.assertFalse(leftover.exists())
        self.assertTrue(unrelated_launch_file.exists())

    def test_claude_save_rejects_missing_token_and_cleans_failed_output(self):
        self.stub_private_claude_toolkit()
        audit = self.write("credentials.json", '["issued-credential"]')
        review = self.root / "claude-review.json"
        content = json.dumps([{
            "type": "result", "structured_output": {"summary": "OK", "comments": []},
        }])
        for token in ("", "server-token"):
            with self.subTest(token_present=bool(token)):
                execution = self.write("claude-execution-output.json", content)
                if token:
                    review.mkdir()
                result = self.run_step(
                    "claude-review", "Save Claude review",
                    REVIEW_OUTCOME="success",
                    AWS_CREDENTIAL_SERVER_TOKEN=token,
                    AWS_CREDENTIAL_SERVER_AUDIT=str(audit),
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse(execution.exists())

    def test_claude_stop_continues_after_a_launch_directory_error(self):
        self.stub_private_claude_toolkit()
        state = self.root / "server"
        state.mkdir()

        result = self.run_step(
            "claude-review", "Stop AWS credential server", FAILURE="launch-directory",
            CREDENTIAL_SERVER_PID="", CREDENTIAL_SERVER_DIR=str(state), CREDENTIAL_SERVER_STARTTIME="",
        )

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(state.exists())

    def test_claude_stops_server_after_workspace_toolkit_moves(self):
        workspace_toolkit = self.root / ".ai-review-toolkit"
        scripts = workspace_toolkit / "scripts"
        scripts.mkdir(parents=True)
        filenames = (
            "start_aws_credential_server.sh",
            "serve_aws_credentials.py",
            "check_runtime_credentials.py",
            "run_claude_isolated.sh",
        )
        for filename in filenames:
            shutil.copyfile(REPO / "scripts" / filename, scripts / filename)

        runner_temp = self.root / "runner-temp"
        runner_temp.mkdir()
        output = Path(self.env["GITHUB_OUTPUT"])
        prepared = self.run_step(
            "claude-review", "Prepare private Claude toolkit", RUNNER_TEMP=str(runner_temp),
        )
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        private_toolkit = Path(output.read_text().strip().removeprefix("path="))
        self.assertEqual(private_toolkit.parent, runner_temp)
        self.assertEqual(stat.S_IMODE(private_toolkit.stat().st_mode), 0o700)
        self.assertEqual({file.name for file in private_toolkit.iterdir()}, set(filenames))
        for filename in filenames:
            self.assertEqual((private_toolkit / filename).read_bytes(), (scripts / filename).read_bytes())
        self.assertTrue(os.access(private_toolkit / "run_claude_isolated.sh", os.X_OK))

        startup = self.write(
            "isolate-launch-directory.sh",
            """source() {
  builtin source "$@" || return "$?"
  model_launch_directory() { printf '%s/launch/%s\\n' "$RUNNER_TEMP" "$1"; }
}
""",
        )
        step_environment = {
            "BASH_ENV": str(startup),
            "CLAUDE_TOOLKIT_DIR": str(private_toolkit),
            "RUNNER_TEMP": str(runner_temp),
        }
        output.write_text("")
        started = self.run_step(
            "claude-review", "Start AWS credential server for Claude", **step_environment,
            AWS_CREDENTIAL_EXPIRATION="2099-01-01T00:00:00Z",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="test-oidc-token",
            ACTIONS_ID_TOKEN_REQUEST_URL="http://127.0.0.1:1/oidc",
            AWS_ROLE_ARN="arn:aws:iam::123456789012:role/TestRole",
            AWS_ROLE_SESSION_NAME="claude-test-session",
            CODEX_BEDROCK_SESSION_POLICY='{"Version":"2012-10-17","Statement":[]}',
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        pid = int(values["pid"])
        state = Path(values["dir"])
        port_arg = os.fsencode(state / "port")

        def server_argv():
            try:
                return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            except FileNotFoundError:
                return []

        def kill_leftover_server():
            if port_arg in server_argv():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        self.addCleanup(kill_leftover_server)
        self.assertIn(os.fsencode(private_toolkit / "serve_aws_credentials.py"), server_argv())
        self.assertTrue(state.is_dir())
        workspace_toolkit.rename(self.root / "moved-workspace-toolkit")

        stopped = self.run_step(
            "claude-review", "Stop AWS credential server", **step_environment,
            CREDENTIAL_SERVER_PID=values["pid"],
            CREDENTIAL_SERVER_STARTTIME=values["starttime"],
            CREDENTIAL_SERVER_DIR=values["dir"],
        )

        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertNotIn(port_arg, server_argv())
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        except FileNotFoundError:
            pass
        else:
            if fields[19] == values["starttime"]:
                self.assertIn(fields[0], ("Z", "X"))
        self.assertFalse(state.exists())
