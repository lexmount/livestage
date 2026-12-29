# Freefall and lex-freefall

See [published and proposed settings](run-settings.md) for version-specific defaults, evidence and reuse.

## Runner profiles

The full schedule covers 1,617 trials across seven benchmark rows. A trial can end
without a successful action. Missing provider responses caused by transport
or quota errors have no score. A complete model response that hits its
output limit stays in the results.

| Benchmark | Trials | Input and budget |
| --- | ---: | --- |
| MiniWoB++ | 260 | 130 tasks each with text and speech, 600 output tokens per turn, 16 turns, 60 seconds |
| macOSWorld | 217 | One clean clone per task, 4,096 tokens, 25 turns, 100 seconds |
| OSWorld v2.1 | 108 | Linux target, 16,384 tokens, 500 model turns and 3,600 seconds per task |
| Game Bench | 50 | Chinese page, seed 1, upstream 4,096-token budget and game clock |
| Cekura | 84 | GPT-Realtime 2.1, 39 interruptions and 45 acknowledgements |
| Full-Duplex-Bench actions | 498 | GPT-Realtime 2.1, 400 interruptions and 98 acknowledgements |
| Full-Duplex-Bench audio | 400 | GPT-Realtime 2.1, recorded loopback and provider events |

The table describes **lex-freefall** on [Freefall 0.3.2](https://github.com/walidboulanouar/freefall/releases/tag/v0.3.2).
Both desktop models use GPT-6 Luna. The new schedule selects GPT-Realtime 2.1 for all three voice tests. The archived 0.3.2 stop test used Gemini 4 Live.
The click tests
also honor requested waits and run with exclusive desktop access.
These changes affect the whole configuration. They do not isolate a model effect.

**Freefall** in the comparison is the [0.3.1 profile](https://github.com/lexmount/livestage/blob/v0.6.1/docs/freefall.md)
with Gemini 4 Live across all three voice tests. To repeat it, check out
LiveStage v0.6.1 in a separate directory. LiveStage measured both releases.
The initial Lexmount settings appear in the report as the first lex-freefall
configuration. The historical Game Bench result came from the benchmark publisher.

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

```bash
set -e
round() {
  "$C" -I scripts/freefall-round.py "$1" "$INPUTS" "$OUT" --worker "$W" "${@:2}"
}
round web
round mac --tart "$TART" --machines "$MACHINES" --base "$BASE" --office "$OFFICE" --ssh "$SSH_HELPER"
# Copy the local Ubuntu run directory into "$OUT/ubuntu" before export.
round actions --route openai-realtime:gpt-realtime-2.1
LIVESTAGE_FOREGROUND=1 round audio --route openai-realtime:gpt-realtime-2.1
round game
```

The macOS login window uses a separate console connection to the disposable
guest. Set LIVESTAGE_SCREEN_HELPER as described in the [guest setup](../scripts/desktop/README.md).
OSWorld 050 prohibits recording and uses snapshots after commands. Other
Ubuntu tasks use live video. Inspect the display_mode field when comparing
latencies. The game is one timed session. Its output directory blocks a
second launch, including after an interruption. Other suites verify saved
results and run missing trials. The logs directory records provider errors.
The latest `$OUT/<lane>-<pid>.json` shows whether the process is waiting
for the desktop, running a trial or backing off. It refreshes every 30 seconds.
Check the update time as well as the phase. A stale file can survive a reboot.
A live heartbeat alone does not establish trial progress. Check the game
clock, frame count, guest stage or number of saved trials. Desktop jobs
share a lock across output directories. Waits expire after 24 hours.
Three consecutive missing Mac or Ubuntu results stop the batch. A completed
trial with zero credit counts as a result. A failed batch exits nonzero.

To resume selected cases, append one or more `--case UUID` arguments to
`round mac` or `--case 038` style IDs to `round ubuntu`. Keep the original files and use a separate OUT when the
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
capture replaces the earlier one regardless of outcome. Ubuntu trials must all use the same local guest interface and budget. Reproduction uses
the evidence and checksum in the published site checkout.

## Pilot and component tests


Use these commands for a **new cohort**. Keep pilots in separate directories.
A pilot checks the product path and scoring on a few cases. It does not replace a leaderboard row.

[Freefall's own evaluation](https://github.com/walidboulanouar/freefall/blob/v0.3.1/BENCHMARKS.md)
does not identify a winning configuration for these seven tests. We use the
OpenAI onboarding option for both planning and decisions, with GPT-6 Luna
through Responses and Decisions. We leave reasoning and temperature to the
provider. [The release defaults](https://github.com/walidboulanouar/freefall/blob/v0.3.2/src/freefall/config.py)
supply the 600-token limit, fast risk checks, risk threshold
of 0.6, GPT-4o mini Transcribe and Gemini Live 1. Duplex is a separate
experiment. A failed provider call must never silently switch models.

The unattended profile sets Freefall’s `confirmations=False` in each test
worker, including delegated voice sessions. It leaves the installed app
unchanged. The product can still refuse an action. For a mandatory prompt
the adapter checks the target and answers within the trial. No operator or
chat session participates. Use a fresh output directory for this profile.

## Setup

Use a dedicated Mac with Chrome. Install the controller and a separate Python 3.13
worker in the same checkout. Set OPENAI_API_KEY in the environment and add
GEMINI_API_KEY only for the Gemini profile. Only use inputs cleared for the selected
providers. Keep recordings private. Run one desktop agent at a time.

```sh
uv sync --locked
uv venv --python 3.13 .venv/official
W="$PWD/.venv/official/bin/python"
C="$PWD/.venv/bin/python"
uv pip install --python "$W" -r freefall-032.txt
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
It can confirm forced text entry in a local document, but never in a secure field. A declined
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

Run Freefall on the [Ubuntu KVM host](osworld.md). Set HF_TOKEN for the two
gated repositories and OPENAI_API_KEY for the agent and judge. Use Python 3.13
through uv and install FFmpeg with libx264. Keep the output directory private.

```bash
bash scripts/setup-osworld.sh ubuntu
bash scripts/osworld-local.sh 031 "$PRIVATE" 006 017 038
bash scripts/osworld-local.sh 032 "$PRIVATE" 006 017 038
```

Omit the task IDs to run the full inventory. Each version has its own output
under `$PRIVATE`. For the tuned release copy `$PRIVATE/032/ubuntu` to
`$OUT/ubuntu`. Keep the original 0.3.1 panel results separate from this pilot.

The worker samples the 1920 × 1080 guest at 4 Hz and scales it to 1280 × 720.
It sends inputs directly to the disposable guest. The safety gate can confirm
ordinary guest interactions. If Freefall cannot tell whether a click would
submit a form, the guest checks its accessibility tree twice. Only a visible
tab, navigation button or address field in the browser toolbar can pass.
The guest rejects page content and cancels the click if the tree changes.
Named payment, credential and system prompts remain blocked. Task 050
permits action snapshots only. The local launcher sets a shared limit of 3,600 seconds and 500 model turns per task. A model turn may issue several desktop actions. Setup and grading time are excluded. Each turn allows up to 16,384 output tokens.
The tuned 0.3.2 worker also reminds the planner to keep notes, change strategy
when navigation repeats and verify the saved result. Both versions use GUI
controls. Neither receives a shell API, direct file access or grader feedback.
A timeout includes unfinished work and does not imply completion.

Review a partial run without replaying tasks with
`python scripts/osworld-progress.py "$PRIVATE" --local 032 --review`
from the installed environment. The review flags missing input receipts,
declined confirmations, empty replies, decision errors and long pauses.
It leaves the official scores unchanged.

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
page in isolated Chrome, saves the final screen and blocks external page requests. Pass `--record-video` to the game lane for a demonstration.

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
  were used only on this isolated test page. The earlier reference run used
  confirmations and risk checks.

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

Rebuild the worker and use a fresh output directory. The published 0.6.0
runs stopped on a blank reply. Version 0.6.1 retried once. With
`blank-feedback-v1`, the worker keeps the same screen and tells the planner
that no input reached the guest. It can ask twice more within the original
deadline. A completed reply with usage but no text qualifies, as does
`max_messages` before any text arrives. A refusal or a partial command
ends recovery. Check `blank_turns` for token counts and retry decisions.
