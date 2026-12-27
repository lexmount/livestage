# Freefall 0.3.1 evaluation profiles

## Full suite

This run covers 1,617 trials across seven benchmark rows. A trial can end
without a successful action. Missing provider responses caused by transport
or quota errors have no score. A complete model response that hits its
output limit stays in the results.

| Benchmark | Trials | Input and budget |
| --- | ---: | --- |
| MiniWoB++ | 260 | 130 tasks each with text and speech, 600 output tokens per turn, 16 turns, 60 seconds |
| macOSWorld | 217 | One clean clone per task, 4,096 tokens, 25 turns, 100 seconds |
| OSWorld v2.1 | 108 | Linux target, 16,384 tokens, 200 turns, 600 seconds per phase |
| Game Bench | 50 | Chinese page, seed 1, upstream 4,096-token budget and game clock |
| Cekura | 84 | Gemini 4 Live, 39 interruptions and 45 acknowledgements |
| Full-Duplex-Bench actions | 498 | Gemini 4 Live, 400 interruptions and 98 acknowledgements |
| Full-Duplex-Bench audio | 400 | Gemini 4 Live, recorded loopback and provider events |

All 982 live trials use one explicit [Freefall fallback](https://github.com/walidboulanouar/freefall/blob/v0.3.1/src/freefall/live/__init__.py).
Gemini Live 1 reached its project quota. The 45 clips from that attempt
are excluded. Keep separate output directories for different models.

The desktop budgets allow longer action sequences. Earlier runs hit the
600-token ceiling on both operating systems. In the timed game, animations
cancelled 19 of 20 plans before the agent could act. The game profile disables
mid-turn replanning and keeps safety checks on. These choices come from the
[pilot recordings](freefall-pilot.json). They do not establish a score gain.

Install the environments below. Set INPUTS to a directory containing mini,
wob, macosworld, benchmark_files, BenchmarkApp, fdb, realtime-action and game
as described in the linked benchmark instructions. Use one private OUT for
the whole cohort. Run the desktop commands in sequence. Use BlackHole 2ch for the audio
lane. The foreground flag opts into device access on a physical Mac. Run
audio alongside a desktop lane only if they have independent audio devices. Use the same API project on resume.

```sh
round() {
  "$C" -I scripts/freefall-round.py "$1" "$INPUTS" "$OUT" --worker "$W" "${@:2}"
}
round web
round mac --tart "$TART" --machines "$MACHINES" --base "$BASE" --office "$OFFICE" --ssh "$SSH_HELPER"
round ubuntu --host "$HOST" --plan "$PLAN" --checkout "$OSWORLD" --judge "$JUDGE" --ffmpeg "$FFMPEG"
round actions --route gemini-live:gemini-4-live
LIVESTAGE_FOREGROUND=1 round audio --route gemini-live:gemini-4-live
round game
```

The macOS login window uses a separate console connection to the disposable
guest. Set LIVESTAGE_SCREEN_HELPER as described in the [guest setup](../scripts/desktop/README.md).
OSWorld 050 prohibits recording and uses snapshots after commands. Other
Ubuntu tasks use live video. Inspect the display_mode field when comparing
latencies. The game is one timed session. Its output directory blocks a
second launch, including after an interruption. Other suites verify saved
results and run missing trials. The logs directory records provider errors.
For a Mac recovery, append one or more `--case UUID` arguments to the
`round mac` command. Keep the original files and use a separate OUT when the
adapter changes. A saved score never triggers a retry.

## Publication

Run the export once all seven inventories pass review. Supply a new file
path. The baseline files in SITE/results define task IDs and reference
scores. The export omits private recordings, prompts and provider messages.

```sh
"$C" -I scripts/export-freefall.py "$SITE" "$OUT" "$PLAN" "$NEW_FILE"
"$C" -I -m livestage.cli reproduce "$SITE" "$NEW_REPORT"
```

For a separate voice directory add `--voice DIR` to export. For a guest
adapter repair, add `--mac-recovery DIR` in chronological order. The latest
capture replaces the earlier one regardless of outcome. Reproduction uses
the evidence and checksum in the published site checkout.

## Pilot and component tests


Use these commands for a **new cohort**. Keep pilots in separate directories.
A pilot checks the product path and scoring on a few cases. It does not replace a leaderboard row.

[Freefall's own evaluation](https://github.com/walidboulanouar/freefall/blob/v0.3.1/BENCHMARKS.md)
does not identify a winning configuration for these seven tests. We use the
OpenAI onboarding option for both planning and decisions, with GPT-6 Luna
through Responses and Decisions. We leave reasoning and temperature to the
provider. [The release defaults](https://github.com/walidboulanouar/freefall/blob/v0.3.1/src/freefall/config.py)
supply the 600-token limit, fast risk checks, confirmation, risk threshold
of 0.6, GPT-4o mini Transcribe and Gemini Live 1. Duplex is a separate
experiment. A failed provider call must never silently switch models.

## Setup

Use a dedicated Mac with Chrome. Install the controller and a separate Python 3.13
worker in the same checkout. Set OPENAI_API_KEY in the environment and add
GEMINI_API_KEY for voice sessions. Only use inputs cleared for the selected
providers. Keep recordings private. Run one desktop agent at a time.

```sh
uv sync --locked
uv venv --python 3.13 .venv/official
W="$PWD/.venv/official/bin/python"
C="$PWD/.venv/bin/python"
uv pip install --python "$W" -r freefall-031.txt
uv pip install --python "$W" --no-deps .
"$W" -m playwright install ffmpeg
```

Reinstall both packages after a code change. Use the pinned inputs and device
setup in [Running evaluations](running.md). The variables below refer to those
local checkouts, fixture directories and a new private output directory OUT.

## Browser and desktop

Capture runs while the model thinks. The worker targets four samples per second,
keeps significant changes and a two-second heartbeat, and refreshes after actions.
The planner normally sees one frame per turn. A recording at ten frames per
second does not mean the provider receives ten images per second. Check grabs,
kept frames, the longest gap and the action trace together.

```sh
"$W" -I scripts/check-freefall.py "$MINIWOB"
"$C" -I -m livestage.browser_live "$MINIWOB" "$OUT/web" --worker "$W" --official --model gpt-6-luna --task drag-box
"$C" -I -m livestage.browser_live "$MINIWOB" "$OUT/web" --worker "$W" --official --model gpt-6-luna --audio "$WOB_AUDIO" --task click-tab-2-medium
```

The first command uses scripted input without a provider to check the actual
drop target in Chrome. The next two use live inference. MiniWoB++ uses seed 1,
16 turns and 60 seconds. The 450 × 300 viewport renders at 2× without changing
CSS layout. Spoken trials report transcription time separately.

Use a [disposable 1024 × 768 macOSWorld guest](../scripts/desktop/README.md).
The Calculator pilot covers logged-in guest input. Run one case per clone. The guest
accepts a limited set of keys and text. The adapter can confirm a short list of
navigation shortcuts, launches of known apps and edits in local text fields.
It declines forced confirmations and requests on secure fields. A declined
request ends the trial. Review the recorded app, operation and decision
alongside the score. An unsupported key indicates a guest adapter limitation.

```sh
"$W" -I scripts/desktop/fresh.py "$TART" "$MACHINES" "$BASE" "$SSH_HELPER" \
  "$W" -I scripts/desktop/remote.py "$MACOSWORLD" "$OUT/mac" freefall \
  --suite calculator --case 12fea1c8-55ec-f895-a1a4-89b79ec7b838 --official --ssh "$SSH_HELPER"
```

macOSWorld allows 25 turns and 100 seconds. The pilot used 600 output tokens per turn. The current command allows 4,096. A separate guest connection carries
screen frames while keys are being sent. The guest supplies the focused app and
role when available. This is not a full accessibility tree.

Prepare the [OSWorld host, checkout, judge and verified plan](osworld.md).
The Linux host runs the Ubuntu guest and its fixtures. The Mac runs Freefall
with the target OS set to Linux for planning and safety decisions. The agent
sees the 1100 × 800 control panel. The recording shows the 1920 × 1080 guest.

```sh
bash scripts/osworld-build.sh "$OUT/build"
"$W" -I scripts/osworld-client.py "$HOST" "$PLAN" "$OUT/ubuntu" 001 freefall \
  --launcher "$OUT/build/launcher" --checkout "$OSWORLD" --judge-python "$JUDGE" \
  --live "$FFMPEG" --official --confirm-guest
```

OSWorld allows 200 turns and 600 seconds per phase. Use a separate directory
for the controlled budget variant with `--tokens 16384`. Task 050 is excluded
from the recording pilot. Keep the individual scores for both budgets.
Only the isolated panel can receive confirmation. Forced confirmations stay blocked.

## Voice

```sh
LIVE=gemini-live:gemini-live-1
"$C" -I -m livestage.interruption "$CEKURA" "$OUT/cekura" freefall --suite cekura --case NB-21-x1-f-us --route "$LIVE" --worker "$W"
"$C" -I -m livestage.interruption "$FDB" "$OUT/actions" freefall --suite fdb --case synthetic_user_interruption-1 --route "$LIVE" --worker "$W"
"$C" -I -m livestage.playback run user_interruption "$OUT/audio" --ids 1 --worker "$W" --audio "$FDB" --route "$LIVE"
```

For offline grading, pass the same route to `playback score`. The scorer
checks the backend and Freefall revision on every clip. Omitting the route
selects the historical unversioned recordings only.

```sh
"$C" -I -m livestage.playback score user_interruption "$OUT/audio" --ids 1 --route "$LIVE"
```

Use `gemini-duplex:gemini-live-duplex-1` in separate directories for the
Duplex comparison. Both routes consume 24 kHz audio through LiveAgent.
Direct and delegated tasks share the same two-button page. Only single left clicks and waits can change the interaction. Target resolution uses button geometry first, then the configured Gemini 3.5 Flash Lite grounder. The trace counts actual calls.
A trial needs blue activity within 1.5 seconds before the caller speaks.
The playback test has no desktop. It needs a dedicated BlackHole 2ch loopback
on the test Mac. Acoustic stop measures the first 250 ms of sustained silence
after overlap. A verified stop also requires a matching interruption signal.

## Game Bench

Check out [Game Bench](https://github.com/waple0820/skydive-game-bench/tree/41527ffbd3991bb4e8936b626d0ff83b599c741d)
at the linked revision. The launcher checks both file hashes, runs the Chinese
page in isolated Chrome, records video and blocks external page requests.

```sh
"$W" -I scripts/freefall-games.py "$GAME" "$OUT/game" --pilot
"$W" -I scripts/freefall-games.py "$GAME" "$OUT/game-motion" --pilot --animated
```

The pilot samples a minute of play. The upstream runner streams every fourth
painted frame and can start another turn after an error. Check log.jsonl
for output limits, aborted plans, clicks and hits. The animated variant disables
mid-turn replanning on this page only. Risk checks remain enabled. The upstream
game budget of 4096 tokens is available separately with `--tokens 4096`.
Neither pilot produces a 50-game score.

## Pilot evidence

The [recording hashes](freefall-pilot.json) identify private videos for audit.
Game entries in order cover the default, animated and animated 4096-token
variants. All three ended with zero hits in the first game. The default
cancelled 19 of 20 turns to replan. Disabling mid-turn replanning let the
agent click more often, but did not improve the hit count.

Both task 017 recordings used the host platform prompt. The first stopped
at the output limit after two inputs. Allowing 16,384 tokens led to 195 inputs
and a timeout. Both received zero credit. Task 001 used the Linux prompt.
It delivered 12 inputs, including Ctrl+F and text, and received zero credit.
The first attempt on 001 ended without a grade after an empty model reply.
The runner now grades that terminal state and records the reason.
These tasks do not estimate a platform effect or a suite score.

## Diagnostic cases

The two Full-Duplex-Bench action scores cover the same 498 cues. They
measure whether the agent keeps working **and** whether it reacts correctly.
The agent must click Blue during the last 1.5 seconds before the cue,
without clicking Red early. The table separates those two requirements.

| Run | Active at cue | Correct when active | Passed overall | Median gap between Blue clicks before cue |
| --- | ---: | ---: | ---: | ---: |
| Earlier GPT-Realtime 2.1 adapter | 466 | 80.5% | 75.3% | 302 ms |
| Freefall 0.3.1 with Gemini 4 Live | 154 | 72.7% | 22.5% | 927 ms |

Of the 375 earlier passes, 262 missed the activity check on the second
run, 28 stayed active but responded incorrectly, and 85 passed again.
Another 27 cues changed from a failure to a pass. The gap statistic pools
all adjacent pre-cue Blue clicks within each trial.

Two changes affect this comparison.

* **Batch length.** In a recorded check on synthetic_user_interruption-1,
  Gemini sent four clicks alternating with four waits. Freefall completed
  all eight commands. The tool reported success 5.76 seconds before the
  interruption. Gemini issued no further command until after the cue.
  GPT-Realtime 2.1 sent two 12-line batches on the same fixture with the
  same Freefall 0.3.1 safety settings. Its last Blue click came 143 ms
  before the cue. The [Live agent](https://github.com/walidboulanouar/freefall/blob/v0.3.1/src/freefall/live/agent.py)
  runs the lines it receives. It has no timer that repeats the last click.
* **Execution time.** A separate control sent five identical Blue clicks,
  each followed by a 500 ms wait, directly to the Live tool. The first
  and fifth clicks were 1.24 seconds apart on the earlier adapter, which
  substituted 250 ms for every wait. With the requested waits and local
  decisions the gap was 2.27 seconds. With the configured cloud decider
  it was 3.90 seconds. Each click triggered a risk check. Local decisions
  were used only on this isolated test page. The official profile keeps
  confirmations and risk checks enabled.

The full runs changed both the Live model and the executor. The earlier
score includes the shorter waits. These controls cannot assign a percentage
of the overall change to either model. For a matched test use the same
worker and audio directory for both routes. Run the commands in sequence.

```sh
for route in gemini-live:gemini-4-live openai-realtime:gpt-realtime-2.1; do
  for id in synthetic_user_interruption-1 synthetic_user_interruption-10 synthetic_user_interruption-100 user_backchannel-46; do
    "$C" -I -m livestage.interruption "$FDB" "$OUT/check/${route%%:*}" freefall \
      --suite fdb --case "$id" --worker "$W" --route "$route"
  done
done
```

In each private result, `tool_outcomes` gives the start time relative to
the cue, elapsed milliseconds and command counts for completed tool calls.
Use the browser events to check actual clicks. A tool call can be cancelled
mid-batch. A desktop lock error invalidates a capture. A competing speech
response on an intact connection remains in the record under `conflicts`.

### OSWorld planner

Of 50 sessions that ended without planner text, 47 had already sent input.
The original logs omitted the raw response stream. In two fresh checks
(022 and 013), the API completed with 60 and 149 output tokens respectively.
Every output text field was empty. The [Responses adapter](https://github.com/walidboulanouar/freefall/blob/v0.3.1/src/freefall/providers/openai_responses.py)
forwards text deltas. The [planner loop](https://github.com/walidboulanouar/freefall/blob/v0.3.1/src/freefall/brain/loop.py)
stops when a turn contains no text. [Freefall 0.3.2](https://github.com/walidboulanouar/freefall/blob/v0.3.2/src/freefall/brain/loop.py#L2304-L2307)
still stops on that condition.

Starting with LiveStage 0.6.1, rebuild the Ubuntu worker and use a fresh
output directory. The Linux profile permits one retry of a completed blank
turn with reported usage, within the existing deadline and three-request
limit. It never resends a turn after non-whitespace output. Each entry in
`blank_turns` records output token usage and whether another request
was attempted. The published cohort used 0.6.0 without this recovery.
