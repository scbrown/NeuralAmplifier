#!/usr/bin/env bash
#
# One command: build our Thinker fork, install it over a real SMAC install, and
# launch the game with the Neural Amplifier gate enabled.
#
#   scripts/play-thinker.sh              # launch on your current display
#   scripts/play-thinker.sh headless     # launch on a virtual display (Xvfb)
#   scripts/play-thinker.sh build        # build and install, don't launch
#   scripts/play-thinker.sh restore      # put the stock Thinker build back
#
# Run scripts/setup-host.sh once first for the toolchain.
#
# For an UNATTENDED run, two knobs, and neither is optional in practice:
#
#   NA_AUTO_TURN=<secs> end our own turn after this long with no turn change
#   NA_EXIT_TURN=<n>    stop AT ABSOLUTE TURN n (docs/headless-harness.md §3.2)
#   NA_TIMEOUT=<secs>   kill the run if it has not stopped by then (§3.3)
#   NA_XVFB_SCREEN=WxHxD headless only: Xvfb screen (default: thinker.ini window size)
#
# NA_AUTO_TURN is what makes the other two mean anything. A loaded save resumes
# at the PLAYER's turn and the engine then waits for the player, so without it an
# unattended run advances no turns — and since mod_turn_upkeep is only reached by
# ending a turn, NA_EXIT_TURN never fires either and NA_TIMEOUT is what stops the
# run. NA_EXIT_TURN is an absolute turn number, not a count: resuming a save at
# turn 44 and asking for 2 means "already past", not "two more turns".
#
# They are not redundant, which is why both exist. NA_EXIT_TURN is the game
# ending itself on a condition it can observe; NA_TIMEOUT is this script ending a
# game that can no longer observe anything. The second is what covers the failure
# NA_EXIT_TURN cannot: a run that hangs before the turn counter ever moves again.
# Under Xvfb both failures look identical from outside — a live process drawing
# nothing — so "treat a hung run as a failure, not a flake" needs a clock that is
# not the game's.
#
# Two things this is careful about, because both are easy to get wrong and
# expensive to debug:
#
#   1. **It never touches Steam's Proton prefix.** It creates its own Wine prefix,
#      so the game you launch from Steam and the game this launches stay
#      independent. A prefix upgraded by a different Wine version is not
#      reversible.
#
#   2. **It backs up the stock Thinker build before overwriting it, once.** The
#      backup is the *original* files, never a previous run's output — so
#      `restore` always gets you back to upstream, however many times you rebuild.
#
set -euo pipefail

log()  { printf '\033[1m== %s\033[0m\n' "$1"; }
warn() { printf '\033[33m!! %s\033[0m\n' "$1" >&2; }
die()  { printf '\033[31mxx %s\033[0m\n' "$1" >&2; exit 1; }

cmd="${1:-launch}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
THINKER_DIR="${THINKER_DIR:-$REPO_ROOT/../thinker}"
WINEPREFIX="${NA_WINEPREFIX:-$HOME/.local/share/na-wine}"
BACKUP_SUBDIR="na-backup-stock"

# ── Find the game ───────────────────────────────────────────────────────────
#
# This is the *play* directory: a real install with the mod on top. Deliberately
# distinct from $SMAC_DIR, the pristine fixture — mixing them is what
# contaminates the canonical alphax.txt (docs/headless-harness.md §2.4).
find_play_dir() {
    if [ -n "${SMAC_PLAY_DIR:-}" ]; then
        printf '%s' "$SMAC_PLAY_DIR"; return
    fi
    local candidates=(
        "$HOME/.steam/steam/steamapps/common/Sid Meier's Alpha Centauri"
        "$HOME/.local/share/Steam/steamapps/common/Sid Meier's Alpha Centauri"
        "$HOME/.steam/root/steamapps/common/Sid Meier's Alpha Centauri"
    )
    # Any additional Steam library folders the user has configured.
    local vdf="$HOME/.steam/steam/steamapps/libraryfolders.vdf"
    if [ -f "$vdf" ]; then
        while read -r p; do
            candidates+=("$p/steamapps/common/Sid Meier's Alpha Centauri")
        done < <(grep -oP '"path"\s*"\K[^"]+' "$vdf" 2>/dev/null || true)
    fi
    for d in "${candidates[@]}"; do
        [ -f "$d/terranx.exe" ] && { printf '%s' "$d"; return; }
    done
    return 1
}

PLAY_DIR="$(find_play_dir)" || die "no SMAC install found — set SMAC_PLAY_DIR to the directory holding terranx.exe"
log "game:    $PLAY_DIR"
log "fork:    $THINKER_DIR"
log "prefix:  $WINEPREFIX"

# ── restore ─────────────────────────────────────────────────────────────────
if [ "$cmd" = "restore" ]; then
    B="$PLAY_DIR/$BACKUP_SUBDIR"
    [ -d "$B" ] || die "no backup at $B — nothing to restore"
    for f in thinker.dll thinker.exe thinker.ini modmenu.txt; do
        [ -f "$B/$f" ] && cp -p "$B/$f" "$PLAY_DIR/$f" && echo "  restored $f"
    done
    log "stock Thinker restored"
    exit 0
fi

# ── Build ───────────────────────────────────────────────────────────────────
[ -d "$THINKER_DIR/src" ] || die "no Thinker checkout at $THINKER_DIR (clone your fork, or set THINKER_DIR)"
command -v i686-w64-mingw32-g++ >/dev/null || die "cross-compiler missing — run scripts/setup-host.sh"

# ── Refuse a stale source tree ──────────────────────────────────────────────
#
# assert_flag_in_dll (below) checks the ARTIFACT for a flag's literal, which
# catches a stale build only when the missing change ADDED A STRING. It is blind
# to the more common kind: a change that alters a VALUE.
#
# Measured 2026-08-02. thinker 0722b7b makes metrics.energy_income net rather
# than gross (na-s4e). It adds no flag and no new string — its one new sentence
# is inside a C++ comment, so it never reaches the binary. The checkout this
# script defaults to sat one commit behind that fix while the INSTALLED DLL had
# it, because the DLL had been built from a worktree. A `launch` from the
# default THINKER_DIR would rebuild from the older tree and `cp` it over the
# newer one at line ~143, silently reverting the deployed game to the optimistic
# setback_turns arithmetic — with assert_flag_in_dll still passing, because the
# -na-* flags are present in both builds.
#
# So: check the SOURCE for currency and the ARTIFACT for capability. Neither
# subsumes the other. This one runs BEFORE the build, so a refusal costs no
# compile time and, more importantly, leaves the good installed DLL untouched.
assert_thinker_current() {
    git -C "$THINKER_DIR" rev-parse --git-dir >/dev/null 2>&1 || {
        warn "$THINKER_DIR is not a git checkout — cannot check it is current."
        return 0
    }
    # Fetch first. A checkout's own remote-tracking ref is not evidence of
    # currency: it reports "0 behind" whenever the ref itself is stale, which is
    # the failure this check exists to catch. A fetch that cannot reach the
    # remote is not fatal — we fall through and say the comparison is weaker.
    local fetched=yes
    timeout 30 git -C "$THINKER_DIR" fetch --quiet 2>/dev/null || fetched=no

    local up
    up="$(git -C "$THINKER_DIR" rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null)" \
        || up="$(git -C "$THINKER_DIR" rev-parse --verify --quiet origin/master >/dev/null && echo origin/master)"
    [ -n "$up" ] || { warn "$THINKER_DIR has no upstream — cannot check it is current."; return 0; }

    local behind
    behind="$(git -C "$THINKER_DIR" rev-list --count "HEAD..$up" 2>/dev/null || echo 0)"
    [ "$behind" -gt 0 ] 2>/dev/null || return 0

    local msg
    msg="$(printf '%s\n' \
        "$THINKER_DIR is $behind commit(s) behind $up." \
        "  building:  $(git -C "$THINKER_DIR" log --oneline -1 2>/dev/null)" \
        "  missing:" \
        "$(git -C "$THINKER_DIR" log --oneline --reverse "HEAD..$up" 2>/dev/null | sed 's/^/    /')" \
        "  fix:       cd $THINKER_DIR && git merge --ff-only $up   # then re-run" \
        "$([ "$fetched" = no ] && echo '  NOTE: git fetch failed, so this compares against a possibly-stale ref — it may be further behind.')")"

    if [ -n "${NA_ALLOW_STALE_THINKER:-}" ]; then
        warn "NA_ALLOW_STALE_THINKER set — building from a stale tree anyway."
        printf '%s\n' "$msg" >&2
        return 0
    fi
    die "$(printf '%s\n' "$msg" \
        "This is a refusal, not a warning: the build is about to be installed over" \
        "the running game's DLL, so a stale tree does not merely fail to add something" \
        "— it REMOVES fixes that are already deployed, and every other check still passes." \
        "Set NA_ALLOW_STALE_THINKER=1 to build an older tree deliberately.")"
}
assert_thinker_current

# A dirty tree is normal mid-development, so this is a note rather than a gate —
# but it is worth saying, because the commit line printed after the build then
# does not fully describe what was built.
[ -z "$(git -C "$THINKER_DIR" status --porcelain 2>/dev/null)" ] \
    || warn "$THINKER_DIR has uncommitted changes — the sha logged below is not the whole story."

log "building thinker (release)"
# `cmake --preset` resolves CMakePresets.json relative to the working directory,
# not to -S, so this has to run from inside the checkout.
( cd "$THINKER_DIR" && cmake --preset release >/dev/null \
    && cmake --build --preset release --parallel "$(nproc)" >/dev/null )

BUILT_DLL="$THINKER_DIR/build/release/thinker.dll"
BUILT_EXE="$THINKER_DIR/build/release/thinker.exe"
BUILT_MENU="$THINKER_DIR/build/release/modmenu.txt"
[ -f "$BUILT_DLL" ] || die "build produced no thinker.dll"

# Confirm we cross-compiled rather than accidentally building a host binary —
# CMakeLists sets the compiler after project(), which is fragile enough to check.
case "$(file -b "$BUILT_DLL")" in
    *"PE32"*"80386"*|*"PE32"*"Intel i386"*) : ;;
    *) die "built thinker.dll is not a 32-bit Windows DLL: $(file -b "$BUILT_DLL")" ;;
esac
echo "  $(cd "$THINKER_DIR" && git log --oneline -1)"

# ── Install, backing up the stock build exactly once ────────────────────────
B="$PLAY_DIR/$BACKUP_SUBDIR"
mkdir -p "$B"
built_dll_sha="$(sha1sum "$BUILT_DLL" | cut -d' ' -f1)"
for f in thinker.dll thinker.exe thinker.ini; do
    if [ ! -f "$B/$f" ] && [ -f "$PLAY_DIR/$f" ]; then
        # Refuse to record one of our own builds as "stock". Without this, a build
        # installed by hand before the first scripted run gets frozen in as the
        # restore point, and `restore` then silently restores our DLL forever.
        if [ "$f" = "thinker.dll" ] \
        && [ "$(sha1sum "$PLAY_DIR/$f" | cut -d' ' -f1)" = "$built_dll_sha" ]; then
            warn "installed thinker.dll is already our build — not recording it as stock."
            warn "Reinstall upstream Thinker into $B/ if you want a working 'restore'."
            break
        fi
        cp -p "$PLAY_DIR/$f" "$B/$f"
        echo "  backed up stock $f"
    fi
done
cp "$BUILT_DLL" "$PLAY_DIR/thinker.dll"
[ -f "$BUILT_EXE" ] && cp "$BUILT_EXE" "$PLAY_DIR/thinker.exe"

# ── The menu definitions are part of the build, not part of the install ─────
#
# Since the v5.5 merge, top_menu is OUR code and it builds the main menu by asking
# Popup_start for the #TOPMENU section of modmenu.txt. That section did not exist before
# v5.5, because the engine drew its own menu. A play directory carrying an older
# modmenu.txt therefore has a DLL asking for a section that is not there — and the engine's
# answer is to die on the splash screen with
#
#     Unable to allocate draw-buffer; terminating program.
#
# which names neither the file nor the section, and sends everyone to video settings. It
# cost a night's play and a 25-commit bisect (na-nnn) before anyone read modmenu.txt.
#
# This script updated thinker.dll and left the data the DLL depends on alone, which is the
# whole bug: the two must move together or not at all. They now do.
if [ -f "$BUILT_MENU" ]; then
    cp "$BUILT_MENU" "$PLAY_DIR/modmenu.txt"
else
    warn "no modmenu.txt in the build — an older Thinker checkout, or CMake did not stage it."
    warn "If the game dies at the splash with a draw-buffer error, this is why (na-nnn)."
fi
log "installed our build"

# Check the ARTIFACT, not the intent — the same rule as assert_flag_in_dll above. The copy
# can be right and the file still wrong: a play directory whose modmenu.txt is read-only, a
# build from a checkout predating the section, a hand-edited local menu.
if ! grep -q '^#TOPMENU' "$PLAY_DIR/modmenu.txt" 2>/dev/null; then
    # Two details here, both measured, both of which made this check quietly useless before:
    #
    # 1. Plain `strings`, NOT `strings -el`. assert_flag_in_dll above uses -el because the
    #    command-line flags it checks are wchar_t literals (L"-na-autoload"); "TOPMENU" is an
    #    ordinary char literal and lives in the DLL as 8-bit text. Copying the -el from there
    #    found nothing and passed.
    # 2. `grep -c` into a variable, NOT `grep -q` in a pipeline. This script runs under
    #    `set -o pipefail`, and `-q` makes grep exit the instant it matches — which SIGPIPEs
    #    `strings` mid-write, so the PIPELINE reports failure even though the match succeeded.
    #    Measured 5/5 against this DLL: the `-q` form said "not present" every time while the
    #    string was there. It is a function of how much the producer still has to write, so
    #    it is invisible on small output and reliable on large — `strings -el` emits 13 lines
    #    here and `strings` emits 14246, which is exactly why assert_flag_in_dll has never
    #    shown the fault and this check failed on its first run.
    menu_in_dll="$(strings "$PLAY_DIR/thinker.dll" 2>/dev/null | grep -cxF "TOPMENU" || true)"
    if [ "${menu_in_dll:-0}" -gt 0 ]; then
        die "$(printf '%s\n' \
            "the installed thinker.dll builds its main menu from #TOPMENU in modmenu.txt," \
            "and $PLAY_DIR/modmenu.txt does not contain that section." \
            "  The game would die on the splash screen with:" \
            "    Unable to allocate draw-buffer; terminating program." \
            "  fix: $THINKER_DIR/docs/modmenu.txt is the source; rebuild so CMake stages it." \
            "This is a refusal, not a warning: launching would waste a run on a fatal that" \
            "names the wrong subsystem (na-nnn).")"
    fi
fi

# ── Configure the gate ──────────────────────────────────────────────────────
#
# Without llm_factions the build behaves exactly like stock Thinker, so an
# unconfigured ini means "nothing to see" rather than an error. Add it if absent
# and leave any existing value alone — the operator's choice wins.
INI="$PLAY_DIR/thinker.ini"

# A [seats] table in na.toml (aegis-8fye.3) DERIVES llm_factions: the seated faction
# ids are the bitmask. Written when absent; a different hand-set value is a refusal,
# because two sources disagreeing about who the LLM plays is not something to guess
# at. No [seats] table prints nothing, and everything below is unchanged.
# The grep is only a cheap gate so a legacy run never needs uv; config.py is the parser.
_na_toml="${NA_CONFIG:-$REPO_ROOT/na.toml}"
_seat_mask=""
if [ -f "$_na_toml" ] && grep -q '^[[:space:]]*\[seats' "$_na_toml"; then
    _seat_mask="$(_abs="$(realpath "$_na_toml")" && cd "$REPO_ROOT/orchestrator" && NA_CONFIG="$_abs" uv run --quiet python -m neural_amplifier.config llm-factions)" \
        || die "$_na_toml did not load, so its [seats] table cannot be read (see above)"
fi
if [ -n "$_seat_mask" ] && [ -f "$INI" ]; then
    _ini_mask="$(sed -n 's/^llm_factions[[:space:]]*=[[:space:]]*\([0-9]*\).*/\1/p' "$INI" | head -n1)"
    if [ -z "$_ini_mask" ] && ! grep -q '^llm_factions' "$INI"; then
        printf '\n; ****** Neural Amplifier ******\n; Bitmask of faction ids routed to the LLM orchestrator (bit N = faction N).\n; Derived from na.toml [seats].\nllm_factions=%s\nllm_endpoint=http://127.0.0.1:8000\n' "$_seat_mask" >> "$INI"
        log "added llm_factions=$_seat_mask to thinker.ini (from na.toml [seats])"
    elif [ "$_ini_mask" != "$_seat_mask" ]; then
        die "$(printf '%s\n' \
            "thinker.ini sets $(grep -m1 '^llm_factions' "$INI"), but na.toml [seats] derives llm_factions=$_seat_mask." \
            "  Two sources disagree about which factions the LLM plays." \
            "  fix: remove llm_factions from $INI to let [seats] write it, or edit [seats] to match.")"
    fi
fi

if [ -f "$INI" ] && ! grep -q '^llm_factions' "$INI"; then
    printf '\n; ****** Neural Amplifier ******\n; Bitmask of faction ids routed to the LLM orchestrator (bit N = faction N).\nllm_factions=254\nllm_endpoint=http://127.0.0.1:8000\n' >> "$INI"
    log "added llm_factions=254 to thinker.ini"
fi

# ── The DLL's feature flags must move WITH the DLL (na-4lr / aegis-9fvnb) ───
#
# This is the modmenu.txt bug again, in a different file, and it cost two deep ladder
# rows before anyone read the ini.
#
# Every `na_*` feature in src/na_config.h DEFAULTS TO 0. So installing a DLL that gained
# `na_dialog_route` while leaving the play directory's ini alone ships the feature
# DISARMED — the code is present, the flag is absent, and the engine silently uses 0.
# On 2026-08-24 that wedged a 250-turn row at the Planetary Council: the popup was never
# intercepted, `council.vote` never raised a decision, and the run burned ~20 minutes
# looking perfectly healthy — heartbeat fresh, orchestrators 200, game answering
# `halted=0` — while a correctly-placed click returned `ok:true` and changed nothing.
# Synthetic input cannot drive that modal; in-process interception is the only door, and
# it was switched off by omission.
#
# Measured on the wedged run: 21 `na_` keys in the template, ONE in the play ini, and an
# ini five hours OLDER than the DLL beside it.
#
# Missing keys are added from the template the DLL was built from. An existing value is
# LEFT ALONE — same rule as llm_factions above: the operator's choice wins.
TEMPLATE_INI="$THINKER_DIR/docs/thinker.ini"
if [ -f "$INI" ] && [ -f "$TEMPLATE_INI" ]; then
    _added=0
    while IFS= read -r _line; do
        _key="${_line%%=*}"
        case "$_key" in na_*) ;; *) continue ;; esac
        if ! grep -q "^${_key}=" "$INI"; then
            if [ "$_added" -eq 0 ]; then
                printf '\n; ****** Neural Amplifier: feature flags staged from the build ******\n' >> "$INI"
                printf '; Every na_* default is 0, so an absent key silently DISABLES the feature.\n' >> "$INI"
            fi
            printf '%s\n' "$_line" >> "$INI"
            _added=$((_added + 1))
        fi
    done < <(grep -E '^na_[a-z_]+=' "$TEMPLATE_INI")
    [ "$_added" -gt 0 ] && log "staged $_added na_* flag(s) into thinker.ini from $TEMPLATE_INI"
fi

# Then CHECK THE ARTIFACT, not the staging — the same rule as assert_flag_in_dll.
#
# Refuses only on ABSENCE, never on an explicit 0. That distinction is the whole point:
# `na_dialog_route=0` is a decision somebody made and can defend, while a missing key is
# silence being read as "off" by a default nobody chose. Silence must not flatter.
assert_ini_flag_armed() {
    local key="$1" why="$2"
    grep -q "^${key}=" "$INI" && return 0
    command -v strings >/dev/null || return 0
    # Only a DLL that actually knows the key can be disarmed by its absence.
    [ "$(strings "$PLAY_DIR/thinker.dll" 2>/dev/null | grep -cxF -- "$key" || true)" -gt 0 ] || return 0
    die "$(printf '%s\n' \
        "'$key' is ABSENT from $INI, but the installed thinker.dll implements it." \
        "  Every na_* flag defaults to 0, so the feature is DISARMED and silent." \
        "  needed for: $why" \
        "  template:   $TEMPLATE_INI" \
        "  fix:        add '$key=1' to the ini, or '$key=0' to say you meant off." \
        "This is a refusal, not a warning: the run would look healthy and advance nothing" \
        "— exactly how aegis-9fvnb wedged two deep rows at the Planetary Council.")"
}
assert_ini_flag_armed na_dialog_route "routing an intercepted dialog to the brain"
assert_ini_flag_armed na_dialog_entry_hook "hooking Popup_start's entry point (na-4lr)"

# ── The adapter's half of invariant 9's agent exception (na-t3h) ────────────
#
# AGENTS.md invariant 9 carves out ONE exception: with NA_BRAIN=agent the game
# *does* wait, "the fallback is not removed, only made explicit: set
# NA_AGENT_TIMEOUT (and `llm_timeout_ms` on the adapter)". NOTHING SET IT. Before
# this, `llm_timeout_ms` appeared only in docs, comments and tests — never in a
# file the engine reads — so every agent run inherited main.h's default of 2500ms.
#
# 2500 is not a bug in itself: main.h picks it "to cover a Haiku call on a warm
# connection", which is right for the LLM tier and keeps the game from stalling on
# a dead orchestrator. It is wrong for the ONE brain the exception exists for. No
# attached agent answers in 2.5s, so an agent run could never win the race — and
# na-t3h measured what that looks like from outside: the adapter correctly logged
# `fallback_reason="orchestrator unreachable or slow"` while the orchestrator wrote
# a second, contradictory record marking the same decision tier=llm, applied,
# degraded=false. Silent, and flattering, which is the worst combination.
#
# So the timeout FOLLOWS THE BRAIN, which is the coupling AGENTS.md already
# requires ("the two waits are coupled, and must stay coupled"). Export NA_BRAIN
# the same way `just play` does and the adapter's deadline matches the orchestrator
# that is actually serving.
#
# Finite, not 0. `timeout_ms <= 0` means wait indefinitely, and an unattended run
# that hangs forever is the exact failure NA_TIMEOUT exists to catch (na-ie9) — a
# hung game and a working one are indistinguishable under Xvfb. 300000 is long
# enough for a human or an agent to think and short enough that the run still ends.
if [ -f "$INI" ] && ! grep -q '^llm_timeout_ms' "$INI"; then
    if [ -n "${NA_LLM_TIMEOUT_MS:-}" ]; then
        _timeout_ms="$NA_LLM_TIMEOUT_MS"; _why="NA_LLM_TIMEOUT_MS"
    elif [ "${NA_BRAIN:-}" = "agent" ]; then
        _timeout_ms=300000; _why="NA_BRAIN=agent"
    else
        _timeout_ms=2500; _why="default brain (main.h)"
    fi
    printf '; How long a decision may wait on the orchestrator before the engine applies its own\n; answer (invariant 9). Follows the brain: 2500 suits a fast model, an attached agent needs\n; minutes. Written explicitly because inheriting the built-in default silently broke agent\n; play (na-t3h).\nllm_timeout_ms=%s\n' "$_timeout_ms" >> "$INI"
    log "set llm_timeout_ms=$_timeout_ms in thinker.ini ($_why)"
    if [ "$_timeout_ms" = "2500" ] && [ -z "${NA_BRAIN:-}" ]; then
        warn "llm_timeout_ms=2500 suits a fast model, NOT an attached agent."
        warn "For agent play export NA_BRAIN=agent (as \`just play\` does) or set"
        warn "NA_LLM_TIMEOUT_MS — otherwise every decision degrades to Thinker while"
        warn "the orchestrator still reports it as an applied LLM-tier decision (na-t3h)."
    fi
else
    [ -f "$INI" ] && log "llm_timeout_ms already set in thinker.ini — leaving it ($(grep -m1 '^llm_timeout_ms' "$INI"))"
fi

# ── Resolution sanity ───────────────────────────────────────────────────────
#
# video_mode=0 is fullscreen at the native desktop resolution. On a 4K display
# that renders SMAC's fixed-size UI at a quarter of its intended scale — legible
# in a screenshot, unusable to play. The game is not wrong and neither is the
# setting; they just combine badly, so say so rather than let it surprise someone.
if [ -f "$INI" ] && grep -q '^video_mode=0' "$INI"; then
    width=""
    if command -v xrandr >/dev/null 2>&1 && [ -n "${DISPLAY:-}" ]; then
        width="$(DISPLAY="$DISPLAY" xrandr 2>/dev/null \
            | grep -oP '\bconnected primary \K[0-9]+' | head -1)"
    fi
    if [ -n "$width" ] && [ "$width" -gt 2560 ]; then
        warn "video_mode=0 (fullscreen at native ${width}px) will render the UI very small."
        warn "For a playable window, set in $INI:"
        warn "    video_mode=2      # borderless windowed"
        warn "    window_width=2560"
        warn "    window_height=1440"
    fi
fi

[ "$cmd" = "build" ] && { log "built and installed; not launching"; exit 0; }

# ── Launch ──────────────────────────────────────────────────────────────────
export WINEPREFIX
export WINEDEBUG="${WINEDEBUG:--all}"
command -v wine >/dev/null || die "wine missing — run scripts/setup-host.sh"

if [ ! -d "$WINEPREFIX" ]; then
    log "creating wine prefix (first run, takes a moment)"
    wineboot -u >/dev/null 2>&1 || warn "wineboot reported an error; continuing"
fi

# ── Wine virtual desktop ────────────────────────────────────────────────────
#
# Without this, borderless windowed mode gives a window at the game's resolution
# while Wine maps pointer coordinates against the full desktop — so on a 4K screen
# running the game at 2560x1440 the cursor lands "waaay off" from where you click.
# Measured on the gaming host.
#
# A Wine virtual desktop at exactly the game's resolution makes Wine own the
# window and the coordinate space together, and the pointer lines up. It also
# keeps the game windowed, which is what you want if you're watching the decision
# log while playing.
if [ "$cmd" != "headless" ]; then
    res="$(grep -oP '^window_width=\K[0-9]+' "$INI" 2>/dev/null || true)x$(grep -oP '^window_height=\K[0-9]+' "$INI" 2>/dev/null || true)"
    if [ "$res" != "x" ] && [ -n "${NA_VIRTUAL_DESKTOP:-1}" ]; then
        wine reg add 'HKEY_CURRENT_USER\Software\Wine\Explorer' \
            /v Desktop /t REG_SZ /d Default /f >/dev/null 2>&1 || true
        wine reg add 'HKEY_CURRENT_USER\Software\Wine\Explorer\Desktops' \
            /v Default /t REG_SZ /d "$res" /f >/dev/null 2>&1 || true
        log "wine virtual desktop $res (set NA_VIRTUAL_DESKTOP= to disable)"
    fi
fi

OBS="$PLAY_DIR/na-observations.jsonl"
before=0
[ -f "$OBS" ] && before="$(wc -l < "$OBS")"

# ── Resume where you left off ───────────────────────────────────────────────
#
# The point of this is iteration: rebuilding the DLL means restarting the game, and
# restarting should not cost you your position. Thinker autosaves every turn when
# autosave_interval=1, so the newest saves/auto/Autosave_<year>.sav is the last
# completed turn — that is what we hand to -na-autoload.
#
# Newest by mtime, not by the year in the filename: a restarted or reloaded game can
# write a lower year than one already on disk, and mtime is what "where I left off"
# actually means. NA_RESUME=0 opts out and boots to the menu.
# ── Silence ─────────────────────────────────────────────────────────────────
#
# An unattended run has nobody to listen to it, and on a shared desktop it is somebody else's
# problem: Stiwi asked for the sound off while a headless run was audible on his machine.
#
# Done at the WINE PREFIX rather than in the game's own settings, because the prefix is ours and
# the game's settings file is part of the install we restore. An empty Audio driver means wine
# loads none at all, which is also one less subsystem for a headless run to fail in.
#
# NA_SOUND=1 opts back in.
if [ "${NA_SOUND:-0}" = "0" ] && [ -d "$WINEPREFIX" ]; then
    WINEDEBUG=-all wine reg add 'HKCU\Software\Wine\Drivers' /v Audio /d "" /f >/dev/null 2>&1 \
        && log "sound disabled for this prefix (NA_SOUND=1 to re-enable)" \
        || warn "could not disable sound — harmless, but the run will make noise"
fi

resume_args=()
if [ -n "${NA_SAVE:-}" ] && [ -n "${NA_SEED:-}" ]; then
    die "NA_SAVE and NA_SEED are mutually exclusive: a run cannot both load a save state and generate a fresh map"
fi
# NA_SEED starts a NEW seeded game instead of resuming (na-px5) — what the win ladder needs.
# Mutually exclusive with resuming by construction: a run cannot both continue a save and start
# a fresh map, and quietly preferring one would make a "seeded" ladder replay somebody's save.
if [ -n "${NA_SAVE:-}" ]; then
    # A NAMED SAVE STATE, not "whatever is newest" (Stiwi, 2026-08-23: "you should be able to load
    # up specific save states to test specific things. evals can work in this same way").
    #
    # NA_RESUME picks the newest autosave by mtime, which is right for continuing a run and wrong
    # for an experiment: it makes the thing under test depend on what else has written to the
    # directory. A fixture is addressed by name, and the same save can be loaded a hundred times
    # to give a hundred runs one identical starting state — which is what turns a 15-minute
    # guess-and-wait loop into a controlled comparison.
    [ -f "$NA_SAVE" ] || die "NA_SAVE=$NA_SAVE does not exist"
    na_save_abs="$(cd "$(dirname "$NA_SAVE")" && pwd)/$(basename "$NA_SAVE")"
    mkdir -p "$PLAY_DIR/saves/fixture"
    cp -f "$na_save_abs" "$PLAY_DIR/saves/fixture/loaded.sav"
    resume_args=(-na-autoload "saves/fixture/loaded.sav")
    log "loading save state $NA_SAVE (md5 $(md5sum "$na_save_abs" | cut -c1-12))"
elif [ -n "${NA_SEED:-}" ]; then
    case "$NA_SEED" in
        ''|*[!0-9]*) die "NA_SEED must be a positive integer, got '$NA_SEED'" ;;
    esac
    [ "$NA_SEED" -gt 0 ] || die "NA_SEED must be a positive integer (0 means 'no new game')"
    resume_args=(-na-new-game "$NA_SEED")
    log "starting a NEW game on seed $NA_SEED (not resuming)"
elif [ "${NA_RESUME:-1}" != "0" ]; then
    latest_save="$(ls -t "$PLAY_DIR"/saves/auto/*.sav 2>/dev/null | head -1 || true)"
    if [ -n "$latest_save" ]; then
        # The game resolves this relative to its own directory.
        rel="saves/auto/$(basename "$latest_save")"
        resume_args=(-na-autoload "$rel")
        log "resuming $rel ($(date -r "$latest_save" +%H:%M:%S))"
    else
        warn "no autosave found — booting to the main menu"
    fi
fi

# ── Bound the run ───────────────────────────────────────────────────────────
#
# NA_EXIT_TURN is forwarded, not inferred. It is deliberately NOT implied by
# `headless`: a headless run is one nobody is watching, which is not the same
# claim as one that should stop at a fixed turn, and an unattended run of
# indefinite length is a legitimate thing to ask for.
#
# The flag is also NOT part of what makes the DLL suppress error dialogs — that
# follows from -na-headless / -na-autoload alone (thinker src/neural.cpp
# na_headless). So a bounded run still shows its errors to whoever is sitting there.
exit_args=()
if [ -n "${NA_EXIT_TURN:-}" ]; then
    case "$NA_EXIT_TURN" in
        ''|*[!0-9]*) die "NA_EXIT_TURN must be a positive integer, got '$NA_EXIT_TURN'" ;;
    esac
    [ "$NA_EXIT_TURN" -gt 0 ] || die "NA_EXIT_TURN must be a positive integer, got '$NA_EXIT_TURN'"
    exit_args=(-na-exit-turn "$NA_EXIT_TURN")
    log "run stops at absolute turn $NA_EXIT_TURN"
fi
if [ -n "${NA_AUTO_TURN:-}" ]; then
    case "$NA_AUTO_TURN" in
        ''|*[!0-9]*) die "NA_AUTO_TURN must be a positive integer (seconds), got '$NA_AUTO_TURN'" ;;
    esac
    [ "$NA_AUTO_TURN" -gt 0 ] || die "NA_AUTO_TURN must be a positive integer (seconds), got '$NA_AUTO_TURN'"
    exit_args+=(-na-auto-turn "$NA_AUTO_TURN")
    log "ending own turn after ${NA_AUTO_TURN}s with no turn change"
elif [ -n "${NA_EXIT_TURN:-}" ]; then
    # Worth saying out loud rather than letting the run time out looking healthy:
    # a bounded run that cannot advance a turn can never reach its bound.
    warn "NA_EXIT_TURN set without NA_AUTO_TURN — nothing will end a turn, so the"
    warn "limit can only be reached if something else is driving the game."
fi

# ── Every flag we pass must exist in the DLL we just installed ──────────────
#
# A flag terranx does not recognise is IGNORED IN SILENCE — argv parsing is a
# wcscmp chain (thinker src/main.cpp) with no else-branch, so an unknown -na-*
# token produces no error, no log line, and no exit code. Meanwhile this script
# has already announced it: "ending own turn after 120s with no turn change".
# The banner describes the INTENT; the binary decides the BEHAVIOUR; and when
# THINKER_DIR is stale those two disagree with nothing to say so.
#
# Measured 2026-08-02, and it cost 90 minutes of wall clock: THINKER_DIR
# defaulted to a checkout 7 commits behind origin/master, in which
# `grep -c na_auto_turn src/neural.cpp` was 0 against 4 on origin. The run
# announced auto-turn, loaded turn 4, advanced ZERO turns, and died to
# NA_TIMEOUT — which is indistinguishable from a wedged game, and was diagnosed
# as one twice before the DLL was suspected.
#
# So check the ARTIFACT, not the source: this greps the installed thinker.dll
# for the flag's own UTF-16LE literal. Building from the right tree is what we
# INTEND; the string being in the shipped binary is what we can OBSERVE. Those
# come apart whenever the build silently no-ops or installs elsewhere, and the
# whole point of this check is to catch the case where intent and artifact
# diverge.
assert_flag_in_dll() {
    local flag="$1" why="$2" dll="$PLAY_DIR/thinker.dll"
    if ! command -v strings >/dev/null; then
        warn "strings(1) missing — cannot verify '$flag' is in the installed DLL."
        warn "A stale build would ignore it silently. Install binutils to get this check."
        return 0
    fi
    # Counted rather than `grep -q`-ed, for the pipefail/SIGPIPE reason documented at the
    # modmenu check below. Today this one is safe by accident — `strings -el` emits ~13 lines,
    # so grep consumes all of them before exiting and nothing is SIGPIPEd (verified 5/5) — but
    # "safe because the producer is small" is not a property anyone will re-check when a few
    # more wide literals land in the DLL, and the failure mode here is a REFUSAL TO LAUNCH
    # over a flag that is present.
    if [ "$(strings -el "$dll" 2>/dev/null | grep -cxF -- "$flag" || true)" -gt 0 ]; then
        return 0
    fi
    die "$(printf '%s\n' \
        "'$flag' is NOT in the installed thinker.dll — it would be ignored in silence." \
        "  set by:  $why" \
        "  built:   $THINKER_DIR @ $(git -C "$THINKER_DIR" rev-parse --short HEAD 2>/dev/null || echo '?')" \
        "  fix:     cd $THINKER_DIR && git merge --ff-only origin/master   # then re-run" \
        "This is a refusal, not a warning: the run would look healthy and advance nothing.")"
}

for _i in "${!resume_args[@]}"; do
    case "${resume_args[$_i]}" in
        -na-*) assert_flag_in_dll "${resume_args[$_i]}" "NA_RESUME (autoload)" ;;
    esac
done
for _i in "${!exit_args[@]}"; do
    case "${exit_args[$_i]}" in
        -na-exit-turn) assert_flag_in_dll "-na-exit-turn" "NA_EXIT_TURN=$NA_EXIT_TURN" ;;
        -na-auto-turn) assert_flag_in_dll "-na-auto-turn" "NA_AUTO_TURN=$NA_AUTO_TURN" ;;
    esac
done

# The timeout is the outer bound and applies to every mode. `timeout` sends TERM,
# then KILL after a grace period, because a wine process that is wedged in the way
# this exists to catch is exactly the kind that ignores TERM.
#
# Default off for an attended launch — a human at the keyboard is the timeout —
# and on for headless, where nobody will notice a hang. Set NA_TIMEOUT= to disable
# it explicitly even in headless.
run_timeout="${NA_TIMEOUT-}"
if [ -z "${NA_TIMEOUT+set}" ] && [ "$cmd" = "headless" ]; then
    run_timeout=1800
fi
timeout_args=()
if [ -n "$run_timeout" ]; then
    command -v timeout >/dev/null || die "timeout(1) missing — coreutils required for NA_TIMEOUT"
    timeout_args=(timeout --kill-after=30s "${run_timeout}s")
    log "hard timeout ${run_timeout}s (set NA_TIMEOUT= to disable)"
fi

# A practice arm owns its orchestrator. Inherited NA_PRACTICE_SKILL reaches this
# child unchanged; an already occupied port or invalid candidate refuses startup.
if [ "${NA_PRACTICE_SKILL+x}" = x ]; then
    if curl -sS --max-time 1 http://127.0.0.1:8000/health >/dev/null 2>&1; then
        die "practice requires its own orchestrator; port 8000 is already occupied"
    fi
    export NA_PRACTICE_DECISIONS="$PLAY_DIR/na-practice-decisions.jsonl"
    : > "$NA_PRACTICE_DECISIONS"
    practice_log="$(mktemp)"
    (cd "$REPO_ROOT/orchestrator" && exec uv run --extra skills neural-amplifier serve) >"$practice_log" 2>&1 &
    practice_pid=$!
    trap 'kill "$practice_pid" 2>/dev/null || true; wait "$practice_pid" 2>/dev/null || true; rm -f "$practice_log"' EXIT
    practice_ready=0
    for _ in $(seq 1 100); do
        if ! kill -0 "$practice_pid" 2>/dev/null; then
            cat "$practice_log" >&2
            die "practice orchestrator refused startup"
        fi
        if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
            practice_ready=1
            break
        fi
        sleep 0.1
    done
    [ "$practice_ready" = 1 ] || die "practice orchestrator did not become ready"
fi

# ── Wait for the GAME, not the launcher ─────────────────────────────────────
#
# thinker.exe is an injector, not a supervisor. It CreateProcess-es terranx.exe
# suspended, injects thinker.dll, resumes the thread, and `return 0` — see the
# fork's src/launch.cpp:110-118. It never calls WaitForSingleObject on the game,
# so it exits within a couple of seconds of a run that has barely started.
#
# Measured 2026-08-01, and this was silently breaking the headless lane outright:
#
#   timeout 120 xvfb-run -a … wine thinker.exe -na-autoload … -na-exit-turn 2
#   -> LAUNCHER rc=0 elapsed=3s
#      XIO: fatal IO error 2 on X server ":99" … explicit kill or server shutdown
#
# xvfb-run tears the display down as soon as ITS command returns, so the game died
# ~3s in, and na-observations.jsonl gained nothing. The autoload state machine
# waits 12s for engine startup to FINISH before it does anything, so it had not
# yet taken its first action. Every `play-thinker.sh headless` run was a
# three-second no-op that reported "no new observations" and looked like a
# configuration problem.
#
# Attended mode hid this: with no xvfb-run to kill the display the game survives
# as an orphan and plays on, so only the script's report was premature. That is
# why the bug reached here — the mode a human watches is the mode that works.
#
# `wineserver -w` blocks until every process in the prefix has exited, which is
# the wait thinker.exe declines to do. It is correct here specifically because the
# prefix is ours and holds nothing else (NA_WINEPREFIX, §3.0).
#
# The game's exit code is NOT recoverable this way — thinker.exe discarded it
# before we could see it, and wineserver reports on the prefix, not on a process.
# So NA_EXIT_TURN_LIMIT vs NA_EXIT_UNANSWERABLE has to be read from the run's own
# records in na-observations.jsonl, which is where the report below looks. The one
# outcome this layer CAN state by itself is the timeout, and that is the one the
# game cannot report about itself.
cd "$PLAY_DIR"
# `set -e` would exit here before the report runs, and the report is the point of
# the run. Capture the status instead and decide below.
rc=0
if [ "$cmd" = "headless" ]; then
    command -v xvfb-run >/dev/null || die "xvfb-run missing — run scripts/setup-host.sh"
    # Size the virtual screen from the game's own window, never a fixed 1280x1024. A copy staged
    # from an attended install keeps window_width/height=2560x1440, and a prefix that was ever
    # used attended keeps a Wine virtual desktop at that size; either one on a smaller Xvfb
    # screen dies at X_CreateWindow with BadWindow before the main menu (aegis-8fye.1).
    xw="$(grep -oP '^window_width=\K[0-9]+' "$INI" 2>/dev/null || true)"
    xh="$(grep -oP '^window_height=\K[0-9]+' "$INI" 2>/dev/null || true)"
    screen="${NA_XVFB_SCREEN:-${xw:-1280}x${xh:-1024}x24}"
    log "launching on a virtual display (Xvfb $screen)"
    "${timeout_args[@]}" xvfb-run -a --server-args="-screen 0 $screen" \
        bash -c 'wine thinker.exe "$@" && wineserver -w' _ \
        "${resume_args[@]}" "${exit_args[@]}" || rc=$?
else
    log "launching on display ${DISPLAY:-<none>}"
    "${timeout_args[@]}" bash -c 'wine thinker.exe "$@" && wineserver -w' _ \
        "${resume_args[@]}" "${exit_args[@]}" || rc=$?
fi

# timeout(1) reports 124 when it fired, 137 when the KILL escalation was needed.
# Both mean the same thing to a harness: the run did not stop on its own.
timed_out=0
case "$rc" in 124|137) timed_out=1 ;; esac

# ── Report ──────────────────────────────────────────────────────────────────
after=0
[ -f "$OBS" ] && after="$(wc -l < "$OBS")"
new=$(( after - before ))
echo

# How the run ENDED is a separate question from what it produced, and reporting
# only the second is what let a three-second no-op read as a configuration
# problem for as long as it did. So say the ending first, and say it from
# evidence: the timeout is ours to know, and the turn limit is the DLL's, written
# to the log by na_exit_turn_check at the moment it decided to stop.
if [ "$timed_out" = "1" ]; then
    warn "run did NOT stop on its own — killed by the ${run_timeout}s timeout"
    warn "Treat this as a failure, not a flake (docs/headless-harness.md §3.3)."
    warn "Artifacts produced before the kill are kept; they are the diagnosis."
elif [ -n "${NA_EXIT_TURN:-}" ] \
  && [ -f "$OBS" ] && tail -n 40 "$OBS" 2>/dev/null | grep -q '"surface_id":"na.exit_turn"'; then
    log "run stopped itself at the turn limit"
    tail -n 40 "$OBS" | grep '"surface_id":"na.exit_turn"' | tail -1
elif [ -n "${NA_EXIT_TURN:-}" ]; then
    warn "run ended without reaching -na-exit-turn $NA_EXIT_TURN"
    warn "It stopped for some other reason — check the tail of $OBS."
fi

# A suppressed dialog is the other way an unattended run ends early, and it is
# invisible unless looked for: na_message_box writes the record and returns, and
# the caller's own next statement decides whether the process dies.
if [ -f "$OBS" ] && tail -n 40 "$OBS" 2>/dev/null | grep -q '"surface_id":"na.headless"'; then
    warn "a dialog was suppressed during this run:"
    tail -n 40 "$OBS" | grep '"surface_id":"na.headless"' | tail -3
fi

if [ "$new" -gt 0 ]; then
    log "$new new observation(s) in $OBS"
    tail -n 3 "$OBS"
else
    warn "no new observations in $OBS"
    cat <<'EOF'
   The gate only fires at a real decision point, so a session that never got
   past the main menu produces nothing. Start or load a game and end a turn.
   If you did play a turn, check that llm_factions in thinker.ini covers the
   faction you were playing, and that manage_player_bases=1.
EOF
fi
