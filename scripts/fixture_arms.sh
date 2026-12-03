#!/usr/bin/env bash
# Run one save-state fixture under several configurations and print the pod's position series.
#
#   scripts/fixture_arms.sh <fixture-name> <play-dir> <turns> "arm-label:cmd" "arm-label:cmd" ...
#
# The whole point of a fixture: every arm starts byte-identical, so a difference between arms is
# the CONFIGURATION and not the map. Before this, two runs were never the same experiment.
set -euo pipefail
FIX="$1"; G="$2"; TURNS="${3:-8}"; shift 3
NA="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SP="$(dirname "$G")/.."
# The Thinker checkout to run the arms against. An env var with no default on purpose: this
# named one operator's worktree, which is both unusable on any other machine and an internal
# path in a PUBLIC repo. Unset is a loud failure below rather than a silent run against
# whatever the ambient environment happened to hold.
THINKER_DIR="${THINKER_DIR:-}"
if [ -z "$THINKER_DIR" ]; then
  echo "THINKER_DIR is unset — point it at your Thinker checkout, e.g." >&2
  echo "  THINKER_DIR=~/workspace/thinker $0 $*" >&2
  exit 2
fi

# The practice runner supplies its budget minus cleanup time. Plain arms retain
# the historical finite limit unless the caller explicitly chooses another one.
arm_timeout="${FIXTURE_ARM_TIMEOUT_SECONDS:-900}"
if [[ ! "$arm_timeout" =~ ^[1-9][0-9]*$ ]]; then
  echo "FIXTURE_ARM_TIMEOUT_SECONDS must be a positive whole number" >&2
  exit 2
fi

# Practice must select its faction before starting any game process.
stats_command=move-stats
if [ "${NA_PRACTICE_SKILL+x}" ]; then
  if [[ ! "${NA_PRACTICE_FACTION:-}" =~ ^[0-7]$ ]]; then
    echo "NA_PRACTICE_FACTION is required in a practice arm (0..7)" >&2
    exit 2
  fi
  python3 "$NA/scripts/fixture-runtime.py" practice-routing "$G/thinker.ini" "$NA_PRACTICE_FACTION"
  stats_command="faction-metrics $NA_PRACTICE_FACTION"
  rng_seed=$(python3 "$NA/scripts/fixture-runtime.py" rng-seed "$NA/evals/fixtures/$FIX.json")
fi

owned_groups=()
owned_prefix=""
arm_prefix="${NA_FIXTURE_WINEPREFIX:-$SP/lad1/wine}"
start_turn=$(python3 "$NA/scripts/fixture-runtime.py" start-turn "$NA/evals/fixtures/$FIX.json")

cleanup_owned() {
  local pgid
  local failed=0
  if [ -n "$owned_prefix" ]; then
    WINEPREFIX="$owned_prefix" wineserver -k || failed=1
    timeout 10 env WINEPREFIX="$owned_prefix" wineserver -w || failed=1
    owned_prefix=""
  fi
  for pgid in "${owned_groups[@]}"; do
    # Every command below starts a new session, so its PID is also its process-group id.
    # Addressing that group reaches children without ever consulting the host process table.
    kill -CONT -- "-$pgid" 2>/dev/null || true
    kill -TERM -- "-$pgid" 2>/dev/null || true
  done
  sleep "${FIXTURE_CLEANUP_DELAY:-3}"
  for pgid in "${owned_groups[@]}"; do
    kill -KILL -- "-$pgid" 2>/dev/null || true
    wait "$pgid" 2>/dev/null || true
  done
  owned_groups=()
  return "$failed"
}
trap cleanup_owned EXIT
trap 'exit 130' INT TERM

command_result() {
  rm -f "$G/na-command-result"
  printf '%s' "$1" > "$G/na-command"
  for ((j=0; j<${FIXTURE_COMMAND_WAIT_ATTEMPTS:-10}; j++)); do
    [ ! -f "$G/na-command-result" ] || return 0
    sleep "${FIXTURE_COMMAND_WAIT_DELAY:-1}"
  done
  return 1
}

sample() {
  if ! command_result "$stats_command"; then
    local wait_status=0
    python3 "$NA/scripts/fixture-runtime.py" wait-stats "$G" || wait_status=$?
    if [ "$wait_status" -ne 0 ]; then
      [ "$wait_status" -eq 2 ] || echo "fixture stats command unanswered" >&2
      return 1
    fi
  fi
  python3 "$NA/scripts/fixture-stats.py" "$G/na-command-result"
}

for arm in "$@"; do
  label="${arm%%:*}"; setup="${arm#*:}"
  cleanup_owned
  if python3 "$NA/scripts/fixture-runtime.py" live "$arm_prefix"; then
    echo "refusing arm: a game is already live in this Wine prefix" >&2; exit 1
  else
    probe_status=$?
    [ "$probe_status" -eq 1 ] || { echo "cannot establish Wine prefix readiness" >&2; exit 1; }
  fi
  if command_result game-state; then
    echo "refusing arm: a game already answers in this play directory" >&2; exit 1
  fi
  echo "=== ARM $label start_turn=$start_turn   setup: ${setup:-none}"
  owned_prefix="$arm_prefix"
  ( cd "$NA" && exec env SMAC_PLAY_DIR="$G" NA_WINEPREFIX="$arm_prefix" \
      THINKER_DIR="$THINKER_DIR" \
      NA_SAVE="evals/fixtures/$FIX.sav" NA_EXIT_TURN=999 NA_TIMEOUT="$arm_timeout" \
      NA_AUTO_TURN= \
      setsid ./scripts/play-thinker.sh headless ) > "/tmp/arm-$label.log" 2>&1 &
  game_pid=$!
  owned_groups+=("$game_pid")
  ready=false
  for ((attempt=0; attempt<${FIXTURE_READY_ATTEMPTS:-90}; attempt++)); do
    kill -0 "$game_pid" 2>/dev/null || { echo "game launcher exited before readiness" >&2; exit 1; }
    # Ready means the fixture itself is loaded at its own turn, not just that the channel
    # answers: it answers at the menu and on the autoload's placeholder world first.
    if command_result game-state \
      && python3 "$NA/scripts/fixture-runtime.py" loaded "$G/na-command-result" "$start_turn"; then
      ready=true; break
    fi
    sleep "${FIXTURE_READY_DELAY:-1}"
  done
  "$ready" || { echo "game did not become ready" >&2; exit 1; }
  # No auto-turn and no driver yet: capture the fixture before anything can end a turn.
  sample
  if [ "${NA_PRACTICE_SKILL+x}" ]; then
    command_result "reseed $rng_seed" || { echo "arm reseed refused: unanswered" >&2; exit 1; }
    if detail=$(python3 "$NA/scripts/fixture-runtime.py" reseeded "$G/na-command-result" "$rng_seed"); then
      echo "    reseed=$rng_seed"
    else
      echo "arm reseed refused: $detail" >&2; exit 1
    fi
  fi
  if [ -n "$setup" ]; then
    command_result "$setup" || { echo "arm setup unanswered" >&2; exit 1; }
    echo "    setup -> $(cat "$G/na-command-result" 2>/dev/null | head -c 120)"
  fi
  ( cd "$NA" && exec setsid python3 scripts/drive-unattended.py "$G" "/tmp/arm-$label-turns.log" "$arm_timeout" \
      --no-viability ) > /dev/null 2>&1 &
  driver_pid=$!
  owned_groups+=("$driver_pid")
  previous_turn="$start_turn"
  for ((i=1; i<TURNS; i++)); do
    advanced=false
    for ((attempt=0; attempt<${FIXTURE_TURN_WAIT_ATTEMPTS:-40}; attempt++)); do
    sleep "${FIXTURE_TURN_DELAY:-22}"
    kill -0 "$driver_pid" 2>/dev/null || break
    kill -STOP "$driver_pid"; sleep "${FIXTURE_SIGNAL_DELAY:-1}"
    stats_line=$(sample)
    current_turn=$(python3 "$NA/scripts/fixture-runtime.py" result-turn "$G/na-command-result")
    if [ "$current_turn" -gt "$previous_turn" ]; then
      printf '%s\n' "$stats_line"
      previous_turn="$current_turn"
      advanced=true
    fi
    kill -CONT "$driver_pid"
    "$advanced" && break
    done
    "$advanced" || { echo "fixture turn did not advance" >&2; exit 1; }
  done
  if [ "${NA_PRACTICE_SKILL+x}" ]; then
    # Stop producers before reading the complete arm evidence.
    cleanup_owned
    python3 "$NA/scripts/practice-decisions.py" "$G/na-practice-decisions.jsonl" --views
  fi
done
cleanup_owned
trap - EXIT
echo "=== done"
