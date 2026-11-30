#!/usr/bin/env bash
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
foreign_game=""
cleanup() {
  [ -z "$foreign_game" ] || kill "$foreign_game" 2>/dev/null || true
  rm -rf "$TMP"
}
trap cleanup EXIT
mkdir -p "$TMP/repo/scripts" "$TMP/repo/evals/fixtures" "$TMP/play" "$TMP/bin"
cp "$REPO/scripts/fixture_arms.sh" "$REPO/scripts/fixture-runtime.py" "$REPO/scripts/fixture-stats.py" "$REPO/scripts/practice-decisions.py" "$TMP/repo/scripts/"
printf '{"turn":42}' > "$TMP/repo/evals/fixtures/sample.json"
cat > "$TMP/bin/wineserver" <<'EOF'
#!/usr/bin/env bash
printf '%s %s\n' "$WINEPREFIX" "$1" >> "$FIXTURE_EVENTS"
EOF
cat > "$TMP/repo/scripts/play-thinker.sh" <<'EOF'
#!/usr/bin/env bash
[ -z "$NA_AUTO_TURN" ] || exit 2
printf 'game-timeout:%s\n' "$NA_TIMEOUT" >> "$FIXTURE_EVENTS"
exec python3 - "$SMAC_PLAY_DIR" <<'PY'
import json, os, signal, sys, time
from pathlib import Path
play = Path(sys.argv[1])
def stop(*_):
    with open(os.environ['FIXTURE_EVENTS'], 'a') as stream: stream.write('game-term\n')
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
turn = 42
answers = 0
while True:
    command = play / 'na-command'
    if command.exists():
        raw = command.read_text()
        name = raw.split(' ', 1)[0]
        with open(os.environ['FIXTURE_EVENTS'], 'a') as stream: stream.write(raw + '\n')
        command.unlink()
        answers += 1
        if (play / 'driver-started').exists(): turn += 1
        # Like the real game: the channel answers at the menu and on the autoload's placeholder
        # world (turn 0, halted) before the fixture itself is in.
        loading = answers <= 3
        result = {'command': name, 'ok': True, 'turn': 0 if loading else turn,
                  'halted': 1 if loading else 0,
                  'detail': ('halted=1 turn=0' if loading else f'halted=0 turn={turn}') + ' pod=1'}
        if name == 'faction-metrics': result['detail'] = 'faction=1 energy_reserves=42'
        if name == 'reseed':
            result['ok'] = not os.environ.get('RESEED_REFUSE')
            result['detail'] = 'unknown command' if not result['ok'] else 'reseed=' + raw.split()[1]
        temp = play / 'result.tmp'
        temp.write_text(json.dumps(result))
        temp.replace(play / 'na-command-result')
    time.sleep(.005)
PY
EOF
cat > "$TMP/repo/scripts/drive-unattended.py" <<'PY'
import os, signal, sys, time
from pathlib import Path
Path(sys.argv[1], 'driver-started').touch()
Path(sys.argv[1], 'na-practice-decisions.jsonl').write_text('')
with open(os.environ['FIXTURE_EVENTS'], 'a') as stream:
    stream.write('driver-start\n')
    stream.write('driver-timeout:' + sys.argv[3] + '\n')
def stop(*_):
    with open(os.environ['FIXTURE_EVENTS'], 'a') as stream: stream.write('driver-term\n')
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
while True: time.sleep(.01)
PY
chmod +x "$TMP/bin/wineserver" "$TMP/repo/scripts/play-thinker.sh"
events="$TMP/events"
run_fixture() {
  PATH="$TMP/bin:$PATH" FIXTURE_EVENTS="$events" THINKER_DIR="$TMP/thinker" \
    FIXTURE_TURN_DELAY=.1 FIXTURE_SIGNAL_DELAY=.02 FIXTURE_CLEANUP_DELAY=.1 \
    FIXTURE_COMMAND_WAIT_ATTEMPTS=20 FIXTURE_COMMAND_WAIT_DELAY=.01 \
    "$TMP/repo/scripts/fixture_arms.sh" sample "$TMP/play" 2 "$@"
}
run_fixture 'owned:' > "$TMP/output"
grep -q 'start_turn=42' "$TMP/output"
grep -q 'turn=42' "$TMP/output"
grep -q '^game-term$' "$events"
grep -q '^driver-term$' "$events"
grep -q ' -k$' "$events"
grep -q ' -w$' "$events"
grep -q '^game-timeout:900$' "$events"
grep -q '^driver-timeout:900$' "$events"
# Practice reseeds after the baseline and before setup or driver; plain arms do neither.
! grep -q '^reseed' "$events"
! grep -q 'reseed=' "$TMP/output"
rm -f "$TMP/play/driver-started"
: > "$events"
printf '[thinker]\nskip_faction=0\nskip_faction=1\nllm_factions=2\nllm_endpoint=http://127.0.0.1:8000\n' > "$TMP/play/thinker.ini"
NA_PRACTICE_SKILL=candidate NA_PRACTICE_FACTION=1 NA_FIXTURE_RNG_SEED=1 \
  run_fixture 'practice:setup-test' > "$TMP/practice"
grep -q '^    reseed=1$' "$TMP/practice"
python3 - "$events" <<'PYTEST'
import sys
from pathlib import Path
lines = Path(sys.argv[1]).read_text().splitlines()
assert lines.index('faction-metrics 1') < lines.index('reseed 1') < lines.index('setup-test') < lines.index('driver-start')
PYTEST
rm -f "$TMP/play/driver-started"
: > "$events"
if NA_PRACTICE_SKILL=candidate NA_PRACTICE_FACTION=1 RESEED_REFUSE=1 \
    run_fixture 'refused:' > "$TMP/reseed-refused" 2>&1; then
  echo 'refused reseed was accepted' >&2; exit 1
fi
grep -q 'arm reseed refused: unknown command' "$TMP/reseed-refused"
! grep -q '^driver-start$' "$events"
# A copied game can route the wrong faction or another orchestrator. Refuse before
# any cleanup, game, driver or Wine command, rather than returning vacuous evidence.
for setting in 'llm_factions=128' 'llm_factions=254' 'llm_factions=oops' 'llm_endpoint=http://127.0.0.1:8095'; do
  printf '[thinker]\nllm_factions=2\nllm_endpoint=http://127.0.0.1:8000\n' > "$TMP/play/thinker.ini"
  key="${setting%%=*}"
  sed -i "s|^$key=.*|$setting|" "$TMP/play/thinker.ini"
  : > "$events"
  if NA_PRACTICE_SKILL=candidate NA_PRACTICE_FACTION=1 run_fixture 'invalid:' > "$TMP/routing" 2>&1; then
    echo 'invalid practice routing was accepted' >&2; exit 1
  fi
  grep -q 'practice routing refused' "$TMP/routing"
  [ ! -s "$events" ]
done
printf '[thinker]\nllm_factions=2\nllm_factions=128\nllm_endpoint=http://127.0.0.1:8000\n' > "$TMP/play/thinker.ini"
: > "$events"
if NA_PRACTICE_SKILL=candidate NA_PRACTICE_FACTION=1 run_fixture 'invalid:' > "$TMP/routing" 2>&1; then
  echo 'ambiguous practice routing was accepted' >&2; exit 1
fi
grep -q 'duplicate llm_factions' "$TMP/routing"
[ ! -s "$events" ]
rm "$TMP/play/thinker.ini"
: > "$events"
if NA_PRACTICE_SKILL=candidate NA_PRACTICE_FACTION=1 run_fixture 'invalid:' > "$TMP/routing" 2>&1; then
  echo 'missing practice routing was accepted' >&2; exit 1
fi
grep -q 'practice routing refused' "$TMP/routing"
[ ! -s "$events" ]
# A game in the SAME prefix is refused, while a foreign prefix survives cleanup.
WINEPREFIX="$TMP/../lad1/wine" bash -c 'exec -a terranx.exe sleep 30' & foreign_game=$!
sleep .05
if run_fixture 'refused:' > "$TMP/refused" 2>&1; then
  echo 'live same-prefix game was not refused' >&2; exit 1
fi
kill -0 "$foreign_game"
grep -q 'already live' "$TMP/refused"
kill "$foreign_game"; wait "$foreign_game" 2>/dev/null || true; foreign_game=""
# A stale result alone is not treated as a live game; an answering command is.
rm -f "$TMP/play/driver-started"
FIXTURE_ARM_TIMEOUT_SECONDS=2340 run_fixture 'again:' >/dev/null
grep -q '^game-timeout:2340$' "$events"
grep -q '^driver-timeout:2340$' "$events"
for bad in 0 -1 infinite 1.5; do
  : > "$events"
  if FIXTURE_ARM_TIMEOUT_SECONDS="$bad" run_fixture 'invalid:' > "$TMP/invalid" 2>&1; then
    echo 'invalid arm timeout was accepted' >&2; exit 1
  fi
  grep -q 'must be a positive whole number' "$TMP/invalid"
  [ ! -s "$events" ] # refusal precedes any game/driver/wineserver command
done
printf 'fixture arms baseline, owned prefix reap and live-game refusal: ok\n'
