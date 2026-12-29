# Which settings produced a score?

The [published comparison](https://yours.lexmount.cn/artifact-site/s/yIKQMdPi634m)
uses Freefall 0.3.1. Its [source defaults](https://github.com/walidboulanouar/freefall/blob/88520b21c6afdb85ad616d3486ca6cf988a40eeb/src/freefall/config.py)
select Haiku 5.5 for planning and Luna for structured decisions. LiveStage used
Luna for both. The account ran out of Gemini Live 1 quota before the voice
tests finished. All three published voice scores use Gemini 4 Live.

Run `livestage reproduce PATH_TO_SITE EMPTY_OUTPUT_PATH` with the installed
controller. Each entry in `summary.json` contains the settings for that
benchmark. The report and dashboard use the same data. The comparison file's
SHA-256 binds this description to the reviewed results. An older result or a
new revision cannot inherit it by sharing the same product name.

## Which results carry over?

| Evidence | Use |
| --- | --- |
| Published Skydive and Freefall scores | Keep the original reports. Reuse Skydive on unchanged protocols with the original build label. |
| OSWorld v2.1 | Retain the 108 tasks and grading inputs. A local Ubuntu controller, new time budget or new display path requires a separate result. Skydive saw action snapshots in the published run. |
| macOSWorld | Archive the 217 results. MacArena has different tasks and grading. |
| Game Bench | The publisher's Chinese run cannot stand in for an English run. Match edition, language, seed and controls. |
| Lex-Freefall 0.3.2 | The 84 Cekura and 498 action trials used GPT-Realtime 2.1. The 400 audio trials used Gemini 4 Live. Keep the latter separate from any Realtime comparison. |
| New Freefall builds | Reuse task lists, clips and verified assets. Score each changed profile separately. A failed task alone never warrants a retry. |

## Proposed comparison

[Machine-readable settings](next-run.json) describe a proposed experiment.
The existing 0.3.1 and 0.3.2 commands still run their pinned workers. The
[0.4.0 defaults](https://github.com/walidboulanouar/freefall/blob/e2644207c196d70f737a4a4260e30a34baefe470/src/freefall/config.py)
apply before the shared overrides, the method overrides and finally the
benchmark budgets. Only Lex-Freefall gets the per-task planning token changes.
The 4,096 ceiling gives desktop plans more room while keeping the short web
task budget fixed. It is a candidate to test on independent calibration tasks.
A voice session uses one live model throughout. Transcription is for spoken
web instructions. Decisions answer structured questions about risk and progress.

The benchmark runs actions in disposable guests. Both variants keep fast
risk checks and disable interactive confirmation there. These are LiveStage
settings. The vendor ships with dry run and confirmations enabled. Do not
apply these overrides to a personal desktop.

Before scoring, pin the Skydive build, integrate the 0.4.0 worker, and verify
each route separately using a non-scored fixture. A successful Responses
request cannot validate Decisions, transcription or Realtime. Keep credentials
separate. Check the resolved model, nonempty output, audio playback, guest
input and grading. Stop the affected lane on a failed probe. For MacArena,
use the reviewed runner and verify all three adapters against one pristine
guest. Count elapsed task time across phases. Record the actual build and
effective overrides alongside each result and start a separate output directory
whenever these change.

## Capture

Live OSWorld phases keep initial, action and terminal frames, timing and hashes.
On errors the runner saves the last available frame. Task 050 stays on its
restricted path. Select examples with `OSWORLD_RECORD_VIDEO=1` and explicit
task IDs in a separate output directory. The Game Bench CLI accepts
`--record-video` for a session. Skydive saves each terminal game banner.
Freefall saves the session end screen. The speech stop test still requires
audio evidence. Keep raw recordings and screenshots private.
