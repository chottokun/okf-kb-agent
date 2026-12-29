#!/usr/bin/env bash
# Generic agent-neutral batch runner with optional preflight probe, log-silence
# watchdog, configurable error-pattern scan, and deterministic END_REASON + EXIT
# markers.
#
# Caller must supply an explicit command after `--` or via RUN_BATCH_CMD.
# --model and --prompt-file are optional generic template variables exported to
# the child process as RUN_BATCH_MODEL and RUN_BATCH_PROMPT_FILE.
set -u

WORK_DIR="${RUN_BATCH_WORK_DIR:-}"
REPO_DIR="${RUN_BATCH_REPO_DIR:-.}"
LOG="${RUN_BATCH_LOG:-}"
PROMPT_FILE="${RUN_BATCH_PROMPT_FILE:-}"
MODEL="${RUN_BATCH_MODEL:-}"
CMD="${RUN_BATCH_CMD:-}"
ERROR_PATTERN="${RUN_BATCH_ERROR_PATTERN:-(rate limit|quota|429)}"
PROBE_CMD="${RUN_BATCH_PROBE_CMD:-}"
NO_PROBE="${RUN_BATCH_NO_PROBE:-0}"
PROBE_TIMEOUT="${RUN_BATCH_PROBE_TIMEOUT:-180}"
IDLE_TIMEOUT="${RUN_BATCH_IDLE_TIMEOUT:-2700}"
POLL_INTERVAL="${RUN_BATCH_POLL_INTERVAL:-60}"
KILL_GRACE="${RUN_BATCH_KILL_GRACE:-5}"

usage() {
  cat <<'EOF'
Usage: scripts/run_batch.sh [OPTIONS] [-- COMMAND [ARG ...]]

Runs a caller-supplied batch command (after `--` or via RUN_BATCH_CMD) with
optional preflight probe, log-silence watchdog, configurable error-pattern
detection, and deterministic END_REASON/EXIT footer markers.

Options:
  --work-dir <dir>        Batch work directory (default: $RUN_BATCH_WORK_DIR)
  --repo-dir <dir>        Working directory to cd into (default: .)
  --log <path>            Run log path (default: <work-dir>/run.log)
  --prompt-file <path>    Generic template var exported as RUN_BATCH_PROMPT_FILE
  --model <id>            Generic template var exported as RUN_BATCH_MODEL
  --error-pattern <re>    Case-insensitive extended regex for quota/error scan
                          (default: $RUN_BATCH_ERROR_PATTERN or "(rate limit|quota|429)")
  --probe-cmd <cmd>       Optional shell command for preflight probe; skipped when unset
  --no-probe              Skip preflight probe even if --probe-cmd is set
  --probe-timeout <sec>   Preflight probe timeout in seconds (default: 180)
  --idle-timeout <sec>    Max log silence in seconds before kill (default: 2700)
  --poll-interval <sec>   Watchdog poll interval in seconds (default: 60)
  --kill-grace <sec>      Seconds between TERM and KILL (default: 5)
  -h, --help              Show this help message and exit

Environment variables:
  RUN_BATCH_CMD            Shell command to execute when `-- COMMAND` is omitted
  RUN_BATCH_WORK_DIR       Default for --work-dir
  RUN_BATCH_REPO_DIR       Default for --repo-dir
  RUN_BATCH_LOG            Default for --log
  RUN_BATCH_PROMPT_FILE    Default for --prompt-file (generic template var)
  RUN_BATCH_MODEL          Default for --model (generic template var)
  RUN_BATCH_ERROR_PATTERN  Default for --error-pattern
  RUN_BATCH_PROBE_CMD      Default for --probe-cmd (probe runs only when set)
  RUN_BATCH_NO_PROBE       Set to 1 to skip preflight probe
  RUN_BATCH_PROBE_TIMEOUT  Default for --probe-timeout
  RUN_BATCH_IDLE_TIMEOUT   Default for --idle-timeout
  RUN_BATCH_POLL_INTERVAL  Default for --poll-interval
  RUN_BATCH_KILL_GRACE     Default for --kill-grace

Note: Agent-specific defaults and probes (including OPENCODE_BIN / --opencode-bin)
have been removed. Callers must provide an explicit command and optional probe.
EOF
}

CUSTOM_CMD=()
while [ $# -gt 0 ]; do
  case "$1" in
    --work-dir)
      WORK_DIR="${2:-}"
      shift 2
      ;;
    --repo-dir)
      REPO_DIR="${2:-}"
      shift 2
      ;;
    --log)
      LOG="${2:-}"
      shift 2
      ;;
    --prompt-file)
      PROMPT_FILE="${2:-}"
      shift 2
      ;;
    --model)
      MODEL="${2:-}"
      shift 2
      ;;
    --error-pattern)
      ERROR_PATTERN="${2:-}"
      shift 2
      ;;
    --probe-cmd)
      PROBE_CMD="${2:-}"
      shift 2
      ;;
    --no-probe)
      NO_PROBE=1
      shift
      ;;
    --probe-timeout)
      PROBE_TIMEOUT="${2:-}"
      shift 2
      ;;
    --idle-timeout)
      IDLE_TIMEOUT="${2:-}"
      shift 2
      ;;
    --poll-interval)
      POLL_INTERVAL="${2:-}"
      shift 2
      ;;
    --kill-grace)
      KILL_GRACE="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      CUSTOM_CMD=("$@")
      break
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

cd "$REPO_DIR" || {
  echo "error: cannot cd to repo-dir: $REPO_DIR" >&2
  exit 2
}

if [ -z "$LOG" ]; then
  if [ -n "$WORK_DIR" ]; then
    LOG="$WORK_DIR/run.log"
  else
    echo "error: specify --work-dir or --log" >&2
    exit 2
  fi
fi

if [ -z "$PROMPT_FILE" ] && [ -n "$WORK_DIR" ]; then
  if [ -f "$WORK_DIR/prompt.md" ]; then
    PROMPT_FILE="$WORK_DIR/prompt.md"
  elif [ -f "$WORK_DIR/prompt.txt" ]; then
    PROMPT_FILE="$WORK_DIR/prompt.txt"
  fi
fi

if [ ${#CUSTOM_CMD[@]} -eq 0 ] && [ -z "$CMD" ]; then
  echo "error: specify a command after -- or set RUN_BATCH_CMD" >&2
  usage >&2
  exit 2
fi

export RUN_BATCH_WORK_DIR="$WORK_DIR"
export RUN_BATCH_REPO_DIR="$REPO_DIR"
export RUN_BATCH_LOG="$LOG"
export RUN_BATCH_PROMPT_FILE="$PROMPT_FILE"
export RUN_BATCH_MODEL="$MODEL"

mkdir -p "$(dirname "$LOG")"

_terminate_child() {
  local pid="$1"
  local grace="$2"
  kill -TERM "$pid" 2>/dev/null || true
  pkill -TERM -P "$pid" 2>/dev/null || true
  local waited=0
  while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt "$grace" ]; do
    sleep 1
    waited=$((waited + 1))
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL "$pid" 2>/dev/null || true
    pkill -KILL -P "$pid" 2>/dev/null || true
  fi
}

_has_error_pattern() {
  local file="$1"
  local offset="$2"
  [ -n "$ERROR_PATTERN" ] || return 1
  tail -c +"$((offset + 1))" "$file" 2>/dev/null | grep -E -i -q -- "$ERROR_PATTERN"
}

echo "=== launch attempt $(date -Is) ===" >> "$LOG"

if [ "$NO_PROBE" != "1" ] && [ -n "$PROBE_CMD" ]; then
  PROBE_OUTPUT=$(timeout "$PROBE_TIMEOUT" bash -c "$PROBE_CMD" 2>&1)
  PROBE_RC=$?
  echo "--- probe tail ---" >> "$LOG"
  printf "%s\n" "$PROBE_OUTPUT" | tail -n 5 >> "$LOG"
  PROBE_MATCHED=0
  if [ -n "$ERROR_PATTERN" ] && printf "%s" "$PROBE_OUTPUT" | grep -E -i -q -- "$ERROR_PATTERN"; then
    PROBE_MATCHED=1
  fi
  if [ "$PROBE_RC" -ne 0 ] || [ "$PROBE_MATCHED" -eq 1 ]; then
    echo "PROBE_FAIL $(date -Is)" >> "$LOG"
    echo "END_REASON:probe_fail" >> "$LOG"
    echo "EXIT:42" >> "$LOG"
    echo "=== run_batch.sh end $(date -Is) ===" >> "$LOG"
    exit 42
  fi
  echo "PROBE_OK $(date -Is)" >> "$LOG"
else
  echo "PROBE_SKIP $(date -Is)" >> "$LOG"
fi

BATCH_LOG_OFFSET=$(wc -c < "$LOG" | tr -d ' ')
if [ ${#CUSTOM_CMD[@]} -gt 0 ]; then
  "${CUSTOM_CMD[@]}" >> "$LOG" 2>&1 &
else
  bash -c "$CMD" >> "$LOG" 2>&1 &
fi
BATCH_PID=$!
echo "BATCH_STARTED pid=$BATCH_PID $(date -Is)" >> "$LOG"

END_REASON=""
EXIT_CODE=""

while kill -0 "$BATCH_PID" 2>/dev/null; do
  slept=0
  while [ "$slept" -lt "$POLL_INTERVAL" ] && kill -0 "$BATCH_PID" 2>/dev/null; do
    sleep 1
    slept=$((slept + 1))
  done

  if _has_error_pattern "$LOG" "$BATCH_LOG_OFFSET"; then
    echo "WATCHDOG_QUOTA: error pattern detected in run.log $(date -Is)" >> "$LOG"
    _terminate_child "$BATCH_PID" "$KILL_GRACE"
    END_REASON="quota"
    EXIT_CODE=43
    break
  fi

  if ! kill -0 "$BATCH_PID" 2>/dev/null; then
    break
  fi

  NOW=$(date +%s)
  MT=$(stat -c %Y "$LOG" 2>/dev/null || echo "$NOW")
  if [ $((NOW - MT)) -ge "$IDLE_TIMEOUT" ]; then
    echo "WATCHDOG_KILL: run.log silent over ${IDLE_TIMEOUT}s $(date -Is)" >> "$LOG"
    _terminate_child "$BATCH_PID" "$KILL_GRACE"
    END_REASON="idle_timeout"
    EXIT_CODE=124
    break
  fi
done

wait "$BATCH_PID" 2>/dev/null
RAW_EXIT=$?

if [ -z "$END_REASON" ]; then
  if _has_error_pattern "$LOG" "$BATCH_LOG_OFFSET"; then
    END_REASON="quota"
    EXIT_CODE=43
  elif [ "$RAW_EXIT" -eq 0 ]; then
    END_REASON="ok"
    EXIT_CODE=0
  else
    END_REASON="cmd_fail"
    EXIT_CODE="$RAW_EXIT"
  fi
fi

echo "END_REASON:$END_REASON" >> "$LOG"
echo "EXIT:$EXIT_CODE" >> "$LOG"
echo "=== run_batch.sh end $(date -Is) ===" >> "$LOG"
exit "$EXIT_CODE"
