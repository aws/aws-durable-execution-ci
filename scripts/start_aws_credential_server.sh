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
#   AWS_CREDENTIAL_SERVER_STARTTIME  the server process start time
#   AWS_CREDENTIAL_SERVER_URI    http://127.0.0.1:<port>/credentials
#   AWS_CREDENTIAL_SERVER_TOKEN  the Authorization value the server expects
#   AWS_CREDENTIAL_SERVER_AUDIT  the file listing every issued credential
#   AWS_CREDENTIAL_SERVER_DIR    STATE_DIR
#
# STATE_DIR holds the port file, the audit file and the server log, and is
# readable only by the account running the job. stop_aws_credential_server
# deletes it, so call that function on every exit path. When MODEL_USER is
# given, the function runs curl as that user under
# `codex sandbox SANDBOX_OPTION...` and fails if the sandbox can reach the
# server. The AWS key, role and OIDC variables go only to the server process.

aws_credential_server_script() {
  local script_dir
  script_dir="$(dirname -- "${BASH_SOURCE[0]}")" || return 1
  realpath -- "$script_dir/serve_aws_credentials.py"
}

process_identity() {
  local process_stat
  local -a fields
  { IFS= read -r process_stat < "/proc/$1/stat"; } 2>/dev/null || return 1
  # Field 22 is index 19 after removing the PID and parenthesized command name.
  read -r -a fields <<< "${process_stat##*) }"
  [[ "${fields[0]:-}" =~ ^[A-Za-z]$ && "${fields[19]:-}" =~ ^[0-9]+$ ]] || return 1
  printf '%s %s\n' "${fields[0]}" "${fields[19]}"
}

process_starttime() {
  local identity
  identity="$(process_identity "$1")" || return 1
  printf '%s\n' "${identity#* }"
}

start_aws_credential_server() {
  if [[ "$#" -ne 1 && "$#" -lt 4 ]]; then
    echo "usage: start_aws_credential_server STATE_DIR" \
      "[MODEL_USER CODEX_BIN SANDBOX_CWD SANDBOX_OPTION...]" >&2
    return 2
  fi

  local aws_access_key_id="${AWS_ACCESS_KEY_ID-}"
  local aws_secret_access_key="${AWS_SECRET_ACCESS_KEY-}"
  local aws_session_token="${AWS_SESSION_TOKEN-}"
  local aws_credential_expiration="${AWS_CREDENTIAL_EXPIRATION-}"
  local oidc_request_token="${ACTIONS_ID_TOKEN_REQUEST_TOKEN-}"
  local oidc_request_url="${ACTIONS_ID_TOKEN_REQUEST_URL-}"
  local aws_role_arn="${AWS_ROLE_ARN-}"
  local aws_role_session_name="${AWS_ROLE_SESSION_NAME-}"
  local bedrock_session_policy="${CODEX_BEDROCK_SESSION_POLICY-}"
  unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN \
    AWS_CREDENTIAL_EXPIRATION ACTIONS_ID_TOKEN_REQUEST_TOKEN \
    ACTIONS_ID_TOKEN_REQUEST_URL AWS_ROLE_ARN AWS_ROLE_SESSION_NAME \
    CODEX_BEDROCK_SESSION_POLICY
  export -n aws_access_key_id aws_secret_access_key aws_session_token \
    aws_credential_expiration oidc_request_token oidc_request_url \
    aws_role_arn aws_role_session_name bedrock_session_policy

  local state_dir="$1"
  shift
  # Set before the directory exists, so a failed start is cleaned up too.
  AWS_CREDENTIAL_SERVER_DIR="$state_dir"
  local server_script
  server_script="$(aws_credential_server_script)" || return 1
  local port_file="${state_dir}/port"
  local log_file="${state_dir}/server.log"

  install -d -m 700 "$state_dir" || return 1
  rm -f "$port_file" || return 1

  AWS_CREDENTIAL_SERVER_AUDIT="${state_dir}/credentials.json"
  if ! AWS_CREDENTIAL_SERVER_TOKEN="$(openssl rand -hex 32)" ||
    [[ ! "$AWS_CREDENTIAL_SERVER_TOKEN" =~ ^[0-9a-f]{64}$ ]]
  then
    echo "could not generate the AWS credential server token" >&2
    return 1
  fi
  echo "::add-mask::$AWS_CREDENTIAL_SERVER_TOKEN" || return 1

  AWS_ACCESS_KEY_ID="$aws_access_key_id" \
  AWS_SECRET_ACCESS_KEY="$aws_secret_access_key" \
  AWS_SESSION_TOKEN="$aws_session_token" \
  AWS_CREDENTIAL_EXPIRATION="$aws_credential_expiration" \
  ACTIONS_ID_TOKEN_REQUEST_TOKEN="$oidc_request_token" \
  ACTIONS_ID_TOKEN_REQUEST_URL="$oidc_request_url" \
  AWS_ROLE_ARN="$aws_role_arn" \
  AWS_ROLE_SESSION_NAME="$aws_role_session_name" \
  CODEX_BEDROCK_SESSION_POLICY="$bedrock_session_policy" \
  CODEX_CREDENTIAL_PROXY_TOKEN="$AWS_CREDENTIAL_SERVER_TOKEN" \
  python3 \
    "$server_script" \
    "$port_file" \
    "$AWS_CREDENTIAL_SERVER_AUDIT" \
    </dev/null >"$log_file" 2>&1 &
  AWS_CREDENTIAL_SERVER_PID="$!"
  if ! AWS_CREDENTIAL_SERVER_STARTTIME="$(process_starttime "$AWS_CREDENTIAL_SERVER_PID")"; then
    echo "could not read the AWS credential server start time" >&2
  elif wait_for_aws_credential_server "$port_file" "$log_file" "$@"; then
    return 0
  fi
  terminate_credential_server "$AWS_CREDENTIAL_SERVER_PID" "" \
    shell_child_running "$AWS_CREDENTIAL_SERVER_PID" || true
  return 1
}

wait_for_aws_credential_server() {
  local port_file="$1" log_file="$2" port
  shift 2
  for _ in {1..100}; do
    if [[ -s "$port_file" ]]; then
      break
    fi
    if ! kill -0 "$AWS_CREDENTIAL_SERVER_PID" 2>/dev/null; then
      cat "$log_file" >&2
      return 1
    fi
    sleep 0.1 || return 1
  done
  if [[ ! -s "$port_file" ]]; then
    echo "AWS credential server did not become ready" >&2
    return 1
  fi
  port="$(cat "$port_file")" || return 1
  if [[ ! "$port" =~ ^[0-9]{1,5}$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); then
    echo "AWS credential server returned an invalid port" >&2
    return 1
  fi
  AWS_CREDENTIAL_SERVER_URI="http://127.0.0.1:${port}/credentials"

  if [[ "$#" -gt 0 ]]; then
    check_aws_credential_server_unreachable "$@" || return 1
  fi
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

  local -a curl_args=(
    --disable --silent --noproxy '*' --connect-timeout 2 --max-time 5
    "$AWS_CREDENTIAL_SERVER_URI"
  )
  if ! /usr/bin/curl "${curl_args[@]}" >/dev/null 2>&1; then
    echo "the AWS credential server is not reachable from the runner" >&2
    return 1
  fi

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

  local curl_status=0
  sudo -u "$model_user" -- env -i \
    HOME="/home/${model_user}" \
    PATH="$PATH" \
    "$codex_bin" \
    sandbox \
    "$@" \
    --cd "$sandbox_cwd" \
    /usr/bin/curl \
    "${curl_args[@]}" \
    >/dev/null 2>&1 || curl_status="$?"
  case "$curl_status" in
    7) return 0 ;;
    0) echo "network-disabled model tools reached the AWS credential server" >&2 ;;
    *) echo "the sandboxed AWS credential server probe exited with status $curl_status" >&2 ;;
  esac
  return 1
}

model_launch_directory() {
  printf '/tmp/model-launch-%s\n' "$1"
}

# prepare_model_launch USER NAME=VALUE...
# MODEL_LAUNCH consumes a private file, leaving stdin for the model command.
prepare_model_launch() {
  local model_user="$1"
  shift
  local launch_dir launcher
  discard_model_launch || return 1
  MODEL_LAUNCH=()
  launch_dir="$(model_launch_directory "$model_user")" || return 1
  sudo -u "$model_user" -- mkdir -p -m 700 -- "$launch_dir" || return 1
  MODEL_LAUNCH_USER="$model_user"
  MODEL_LAUNCH_ENV_FILE="$(sudo -u "$model_user" -- mktemp "${launch_dir}/env.XXXXXX")" || return 1
  if ! { if (( $# )); then printf '%s\0' "$@"; fi; } |
    sudo -u "$model_user" -- /usr/bin/tee "$MODEL_LAUNCH_ENV_FILE" >/dev/null
  then
    discard_model_launch
    return 1
  fi

  # shellcheck disable=SC2016 # Expand these variables in the launcher.
  launcher='
    if ! exec 3< "$1"; then
      /bin/rm -f -- "$1"
      exit 1
    fi
    /bin/rm -- "$1" || exit 1
    mapfile -d "" -t model_env <&3 || exit 1
    exec 3<&-
    shift
    unset PWD OLDPWD SHLVL
    if (( ${#model_env[@]} )); then
      export "${model_env[@]}" || exit 1
    fi
    # Bash adds SHLVL=0 and omits _ when exec replaces the shell.
    exec /usr/bin/env -u SHLVL -- "_=$1" "$@"
  '
  # shellcheck disable=SC2034 # Workflow steps and the Claude wrapper run this array.
  MODEL_LAUNCH=(
    sudo -u "$model_user" -- /usr/bin/env -i
    /bin/bash --noprofile --norc -c "$launcher" model-launch "$MODEL_LAUNCH_ENV_FILE"
  )
}

discard_model_launch() {
  if [[ -n "${MODEL_LAUNCH_ENV_FILE:-}" ]]; then
    sudo -u "$MODEL_LAUNCH_USER" -- /bin/rm -f -- "$MODEL_LAUNCH_ENV_FILE" || return 1
    unset MODEL_LAUNCH_ENV_FILE MODEL_LAUNCH_USER
  fi
}

# Run the Codex invocation and its timeout. Status 3 means Codex failed or
# timed out. A launcher or timeout setup failure keeps its error status.
run_codex_model() {
  # shellcheck disable=SC2016 # Expand the arguments in the model user's shell.
  "${MODEL_LAUNCH[@]}" /bin/bash --noprofile --norc -c '
    unset PWD OLDPWD SHLVL
    status=0
    "$@" || status=$?
    case "$status" in
      0) exit 0 ;;
      125|126|127) exit 1 ;;
      *) exit 3 ;;
    esac
  ' codex-model "$@"
}

# Read with the model user's permissions. Distinguish an absent path from
# an inaccessible file or a link whose target cannot be opened.
copy_model_output() {
  local model_user="$1" source="$2" destination="$3" status=0
  if install -T -m 600 /dev/null "$destination" 2>/dev/null; then
    {
      sudo -u "$model_user" -- /usr/bin/python3 -I -c '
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
' "$source"
    } > "$destination" 2>/dev/null || status=$?
  else
    status=1
  fi
  if [[ "$status" -eq 0 ]]; then return 0; fi
  rm -f -- "$destination" || return 1
  if [[ "$status" -eq 3 ]]; then return 3; fi
  return 1
}

check_model_output() {
  if [[ -z "${AWS_CREDENTIAL_SERVER_TOKEN:-}" || -z "${AWS_CREDENTIAL_SERVER_AUDIT:-}" ]]; then
    return 2
  fi
  AWS_CONTAINER_AUTHORIZATION_TOKEN="$AWS_CREDENTIAL_SERVER_TOKEN" \
    python3 "${BASH_SOURCE[0]%/*}/check_runtime_credentials.py" \
      "$AWS_CREDENTIAL_SERVER_AUDIT" "$@"
}

shell_child_running() {
  # Bash tracks its running and stopped children even if /proc is unreadable.
  [[ $'\n'"$(jobs -pr; jobs -ps)"$'\n' == *$'\n'"$1"$'\n'* ]]
}

process_has_argument() {
  local arg
  {
    while IFS= read -r -d '' arg; do
      if [[ "$arg" == "$2" ]]; then return 0; fi
    done < "/proc/$1/cmdline"
  } 2>/dev/null
  return 1
}

process_matches_starttime() {
  local identity
  if ! identity="$(process_identity "$1")"; then
    [[ -e "/proc/$1/stat" ]] && return 2
    return 1
  fi
  [[ "${identity%% *}" != [ZX] ]] || return 1
  [[ "$2" =~ ^[0-9]+$ ]] || return 2
  [[ "${identity#* }" == "$2" ]]
}

# Return 0 for the running server, 1 if it is gone, and 2 if its identity
# cannot be verified.
is_aws_credential_server() {
  local pid="$1" port_file="$2" starttime="$3" argv_status=0
  if [[ -z "$starttime" ]]; then
    if shell_child_running "$pid"; then return 0; fi
    if [[ -n "$port_file" ]] && process_has_argument "$pid" "$port_file"; then return 2; fi
    return 1
  fi
  process_matches_starttime "$pid" "$starttime" || return "$?"
  if [[ -z "$port_file" ]] || ! process_has_argument "$pid" "$port_file"; then
    argv_status=2
  fi
  # The process can exit or its PID can be reused while reading argv.
  process_matches_starttime "$pid" "$starttime" || return "$?"
  return "$argv_status"
}

wait_for_credential_server_exit() {
  local deadline=$((SECONDS + $1))
  shift
  while (( SECONDS < deadline )); do
    "$@" || return "$?"
    sleep 0.1 || true
  done
  "$@"
}

terminate_credential_server() {
  local pid="$1" starttime="$2" status=0
  shift 2
  local -a running_check=("$@")
  # A process can lose its argv as it exits. Verify the port argument
  # before signaling and use the start time to wait for exit.
  if [[ -n "$starttime" ]]; then
    running_check=(process_matches_starttime "$pid" "$starttime")
  fi
  "$@" || status=$?
  # A process can exit between verifying its identity and signaling it.
  if [[ "$status" -eq 0 ]]; then
    kill -TERM "$pid" 2>/dev/null || true
    wait_for_credential_server_exit 5 "${running_check[@]}" || status=$?
  fi
  if [[ "$status" -eq 0 ]]; then
    "$@" || status=$?
  fi
  if [[ "$status" -eq 0 ]]; then
    kill -KILL "$pid" 2>/dev/null || true
    wait_for_credential_server_exit 2 "${running_check[@]}" || status=$?
  fi
  case "$status" in
    0) echo "the AWS credential server is still running" >&2; return 1 ;;
    1)
      # An unrelated child can still be running after an identity mismatch.
      if ! shell_child_running "$pid"; then
        wait "$pid" 2>/dev/null || true
      fi
      ;;
    2) echo "could not verify the AWS credential server identity" >&2; return 1 ;;
    *) echo "could not wait for the AWS credential server to stop" >&2; return 1 ;;
  esac
}

# stop_aws_credential_server [PID [STATE_DIR [STARTTIME]]]
#
# Stops the server and deletes STATE_DIR, which holds every credential the
# server issued. The arguments default to the values start_aws_credential_server
# set. A step other than the one that started the server passes all three.
stop_aws_credential_server() {
  local pid="${1:-${AWS_CREDENTIAL_SERVER_PID:-}}"
  local state_dir="${2:-${AWS_CREDENTIAL_SERVER_DIR:-}}"
  local starttime="${3-${AWS_CREDENTIAL_SERVER_STARTTIME:-}}"
  local status=0
  if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
    terminate_credential_server "$pid" "$starttime" is_aws_credential_server \
      "$pid" "${state_dir:+$state_dir/port}" "$starttime" || status=1
  elif [[ -n "$pid" ]]; then
    echo "invalid AWS credential server PID" >&2
    status=1
  fi
  if [[ -n "$state_dir" ]]; then
    rm -rf -- "$state_dir" || status=1
  fi
  return "$status"
}
