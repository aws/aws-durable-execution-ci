# shellcheck shell=bash
#
# Source this file from a workflow step, then call
# start_aws_credential_server. The step environment must hold the AWS
# credentials from aws-actions/configure-aws-credentials (AWS_ACCESS_KEY_ID,
# AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN, AWS_CREDENTIAL_EXPIRATION), plus
# AWS_REGION, AWS_ROLE_ARN, AWS_ROLE_SESSION_NAME, CODEX_BEDROCK_SESSION_POLICY
# and the GitHub OIDC request variables that serve_aws_credentials.py reads.
#
# start_aws_credential_server STATE_DIR [MODEL_USER CODEX_BIN SANDBOX_CWD
#   SANDBOX_OPTION...]
#
# The function starts serve_aws_credentials.py on 127.0.0.1, waits for its
# port, and sets these shell variables:
#
#   AWS_CREDENTIAL_SERVER_PID    the server process
#   AWS_CREDENTIAL_SERVER_URI    http://127.0.0.1:<port>/credentials
#   AWS_CREDENTIAL_SERVER_TOKEN  the Authorization value the server expects
#   AWS_CREDENTIAL_SERVER_AUDIT  the file listing every issued credential
#
# STATE_DIR holds the port file, the audit file and the server log, and is
# readable only by the account running the job. When MODEL_USER is given, the
# function runs curl as that user under `codex sandbox SANDBOX_OPTION...` and
# fails if the sandbox can reach the server. Finally it unsets the AWS key,
# role and OIDC variables, so later commands in the step only reach AWS
# through the server.

start_aws_credential_server() {
  if [[ "$#" -ne 1 && "$#" -lt 4 ]]; then
    echo "usage: start_aws_credential_server STATE_DIR" \
      "[MODEL_USER CODEX_BIN SANDBOX_CWD SANDBOX_OPTION...]" >&2
    return 2
  fi

  local state_dir="$1"
  shift
  local server_script
  server_script="$(dirname "${BASH_SOURCE[0]}")/serve_aws_credentials.py"
  local port_file="${state_dir}/port"
  local log_file="${state_dir}/server.log"
  local port

  install -d -m 700 "$state_dir"
  rm -f "$port_file"

  AWS_CREDENTIAL_SERVER_AUDIT="${state_dir}/credentials.json"
  AWS_CREDENTIAL_SERVER_TOKEN="$(openssl rand -hex 32)"
  echo "::add-mask::$AWS_CREDENTIAL_SERVER_TOKEN"

  CODEX_CREDENTIAL_PROXY_TOKEN="$AWS_CREDENTIAL_SERVER_TOKEN" \
  python3 \
    "$server_script" \
    "$port_file" \
    "$AWS_CREDENTIAL_SERVER_AUDIT" \
    </dev/null >"$log_file" 2>&1 &
  AWS_CREDENTIAL_SERVER_PID="$!"

  for _ in {1..100}; do
    if [[ -s "$port_file" ]]; then
      break
    fi
    if ! kill -0 "$AWS_CREDENTIAL_SERVER_PID" 2>/dev/null; then
      cat "$log_file" >&2
      return 1
    fi
    sleep 0.1
  done
  if [[ ! -s "$port_file" ]]; then
    echo "AWS credential server did not become ready" >&2
    return 1
  fi
  port="$(cat "$port_file")"
  if [[ ! "$port" =~ ^[0-9]+$ ]]; then
    echo "AWS credential server returned an invalid port" >&2
    return 1
  fi
  AWS_CREDENTIAL_SERVER_URI="http://127.0.0.1:${port}/credentials"

  if [[ "$#" -gt 0 ]]; then
    check_aws_credential_server_unreachable "$@" || return 1
  fi

  unset \
    ACTIONS_ID_TOKEN_REQUEST_TOKEN \
    ACTIONS_ID_TOKEN_REQUEST_URL \
    AWS_ACCESS_KEY_ID \
    AWS_CREDENTIAL_EXPIRATION \
    AWS_ROLE_ARN \
    AWS_ROLE_SESSION_NAME \
    AWS_SECRET_ACCESS_KEY \
    AWS_SESSION_TOKEN \
    CODEX_BEDROCK_SESSION_POLICY
}

# check_aws_credential_server_unreachable MODEL_USER CODEX_BIN SANDBOX_CWD
#   SANDBOX_OPTION...
#
# A model tool that learns the server token must still be unable to reach the
# server. Run the probe with the sandbox options the job gives Codex.
check_aws_credential_server_unreachable() {
  local model_user="$1"
  local codex_bin="$2"
  local sandbox_cwd="$3"
  shift 3

  if ! sudo -u "$model_user" -- env -i \
    HOME="/home/${model_user}" \
    PATH="$PATH" \
    "$codex_bin" \
    sandbox \
    "$@" \
    --cd "$sandbox_cwd" \
    /usr/bin/true
  then
    echo "the Codex sandbox did not start" >&2
    return 1
  fi

  if sudo -u "$model_user" -- env -i \
    HOME="/home/${model_user}" \
    PATH="$PATH" \
    "$codex_bin" \
    sandbox \
    "$@" \
    --cd "$sandbox_cwd" \
    /usr/bin/curl \
    --fail \
    --silent \
    --show-error \
    --header "Authorization: $AWS_CREDENTIAL_SERVER_TOKEN" \
    "$AWS_CREDENTIAL_SERVER_URI" \
    >/dev/null 2>&1
  then
    echo "network-disabled model tools reached AWS credentials" >&2
    return 1
  fi
}

# stop_aws_credential_server [PID]
stop_aws_credential_server() {
  local pid="${1:-${AWS_CREDENTIAL_SERVER_PID:-}}"
  if [[ -n "$pid" ]]; then
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  fi
}
