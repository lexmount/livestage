# Freefall evaluation settings

LiveStage lists Freefall once per benchmark. A change to the model, budget or
adapter creates a new result version under the same method ID, `freefall`.
Choose the configuration before scoring and keep the entire run, including
failures. Never combine the best trials from different configurations.

## Next comparison

[Proposed settings](next-run.json) start from [Freefall 0.4.0](https://github.com/walidboulanouar/freefall/blob/e2644207c196d70f737a4a4260e30a34baefe470/src/freefall/config.py).
Apply the Freefall overrides first and then the benchmark budget.

| Setting | Upstream default | Selected for LiveStage |
| --- | --- | --- |
| Planner | GPT-6.1 Terra via OpenRouter | GPT-6.1 Terra via Token VA Responses |
| Structured decisions | GPT-6 Luna | GPT-6 Luna via OpenAI Decisions |
| Voice interaction | Gemini Live 1 | GPT-Realtime 2.1 on all three voice tests |
| Spoken web instructions | GPT-4o mini Transcribe | Same |
| Capture | 4 FPS, one frame per turn | Same, subject to task restrictions |
| Output per planning call | 600 tokens | 600 for MiniWoB++, 4,096 for OSWorld, MacArena and Game Bench |
| Execution | Dry run and confirmations on | Actions enabled in disposable guests, confirmations off, risk checks on |

These are proposed benchmark settings. The pinned 0.3.x launchers do not
implement the 0.4.0 profile. Check the resolved model and endpoint for every
role on a non-scored fixture. Use separate credentials for the planner and
Decisions. Verify actual audio output, guest input and grading before scoring.
Stop on a missing route, quota error or unexpected model. Keep the installed
personal app unchanged.

## OSWorld v2.1

Compare mean partial credit and full credit separately on all 108 tasks.
The [CUA report](https://github.com/lexmount/lexmount-CUA/blob/605fff0d197c0a747cd721871f56b1f5f0d7d8c6/docs/eval_reports/2e4f752-eval-report.md)
reports 75.16% mean credit and 37.96% full credit with upstream graders.
Its 76.58% mean includes changes to three graders. Use the upstream score as
the reference. Disclose judge and simulator models, network access, allowed
tools and the unit behind each step count.

Before a full run, verify the task and asset hashes, guest image, instruction
delivery, application dependencies, simulator, network policy (82 offline and
26 online) and grader revisions. Check both successful and failed fixtures.
Verify the one-hour deadline across phases. Count planner turns and delivered
actions separately. A turn can contain several actions. Freefall should run
on the Ubuntu host with direct guest input. Check live display delivery on
both products, except task 050. Record the Skydive build. A pass on a fixture
establishes that the adapter works, without predicting a product score.

## Evidence and reuse

Run `livestage reproduce PATH_TO_SITE NEW_OUTPUT_PATH` for the reviewed 0.3.1
comparison. The bilingual report and site read the same per-result settings.
The comparison digest ties these settings to the measured release.

Retain Skydive results with unchanged protocols and the recorded build.
Archive macOSWorld separately from MacArena. Keep Game Bench language, edition
and seed consistent. The 0.3.2 action trials used GPT-Realtime 2.1, while the
400 stop trials used Gemini 4 Live. Those sessions belong to their original
configurations. Reuse verified tasks, clips and assets across releases.
Resume missing cases only within the same configuration.

Live OSWorld phases retain grading images, terminal frames, timing and hashes.
On error the runner saves the last available frame. To record selected examples
set `OSWORLD_RECORD_VIDEO=1` and pass explicit IDs in a separate directory.
Game Bench accepts `--record-video` for a session. Keep audio for speech stop
measurement and keep private evidence off the public site.
