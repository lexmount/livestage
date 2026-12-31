# Lex-Freefall evaluation settings

The Freefall comparison includes Skydive, Lex-Freefall and Glide. Lexmount tunes Lex-Freefall
(`lex-freefall`) from [Freefall 0.4.0](https://github.com/walidboulanouar/freefall/tree/e2644207c196d70f737a4a4260e30a34baefe470).
The legacy key `freefall` identifies historical evidence. Its version and
model settings stay with each result. The [pilot manifest](next-run.json)
records both configurations of the same participant. The selected planner
is GPT-6.1 Terra with GPT-6 Luna for Decisions. DeepSeek Flash remains in
the manifest to reproduce the selection comparison.

## Shared limits for the next comparison

Every method gets the same task revision, starting state, input channel,
network access, deadline and grader within a benchmark. Start the desktop
clock when the instruction and first usable frame reach the agent. Count
planning, model latency, actions and verification across all phases. Exclude
guest provisioning and grading. Stop at the first applicable limit.
Keep the first valid result, including zeroes and timeouts.

| Benchmark | Shared time limit and inputs |
| --- | --- |
| OSWorld v2.1 | 108 tasks, 30 minutes and 500 inputs per isolated Ubuntu guest. Questions count as inputs. Refreshes do not. Use the same simulator, judge and original programmatic checks. |
| MacArena | 49 MacPaw tasks, 30 minutes per fresh macOS guest. Report both original and corrected checks. |
| MiniWoB++ | 65 seconds per episode, seed 1. Report 130 typed and 130 audio trials separately. |
| Game Bench | English, seed 1, one continuous session of up to 4 hours. Levels 1–20 get 180 seconds each, 29–40 get 300, level 50 gets 600 and all others get 240. |
| Cekura and Full-Duplex-Bench actions | 84 and 498 clips. Wait up to 10 seconds after the start cue for activity, play the clip at its assigned offset and observe through 6 seconds after playback. |
| Full-Duplex-Bench audio | 400 clips at original speed plus 3 seconds of observation. Measure stops using 250 ms of continuous silence. |

LiveStage counts individual OSWorld inputs. The [OSWorld paper](https://arxiv.org/abs/2606.29537)
counts steps and allows multiple tool calls per step in batched runs.
The [v2.1 guide](https://github.com/xlang-ai/OSWorld-V2/blob/3d778a3c9a34a079316f70df023b166700445792/docs/PUBLIC_EVALUATION_GUIDELINE_v2.1.md#L280-L322)
shows examples with 200 and 500 steps. The 30-minute deadline belongs
to this LiveStage comparison.

Methods may choose their model, prompt, memory, self-checks and lower
internal limits. Count turns and actions separately. A model turn can issue
several inputs. Do not treat model turns as interchangeable across methods.
For GUI comparisons, restrict agents to the guest display and input devices.
Report programmatic access separately. Never use a changed task budget to
relabel an earlier score.

## MacArena pilot

Use the three MacPaw task IDs in `benchmarks.macarena.pilot` for archive
extraction, a Notes checklist and a Contacts entry. Each task gets a fresh
isolated macOS guest and 1,800 seconds. Use `--all-macpaw` for the full 49-task run after input
verification. Its four published harness results keep their original models.
Build the [Lex-Freefall adapter](../scripts/macarena/README.md#lex-freefall-pilot)
for the 1920 × 1200 guest. It uses the selected planner and decider, with
60 turns and up to 4,096 output tokens per planning request.

## OSWorld v2.1 selection

Start with 013. The 12 locked tasks cover earlier successes, partial scores,
timeouts and empty replies. Tasks 009, 033 and 095 use the online policy.
The other nine use only local services during the trial. Each trial boots a
new KVM guest from the read-only image. Task 048 applies guest egress
restrictions before setup removes sudo access. Other tasks finish provisioning
before applying these restrictions. The agent receives screenshots, the instruction and replies
to its own questions. It controls only the guest GUI.

| Role | B | A |
| --- | --- | --- |
| Planner and actions | DeepSeek Flash, thinking enabled, high | GPT-6.1 Terra, Token VA Responses |
| Decisions | GPT-6 Luna, Token VA Decisions | Same |
| User simulator | DeepSeek Flash, high | Same |
| Model judge, when required | DeepSeek Flash, low | Same |

Token VA requests use the `lex-openai/` prefix. To use OpenAI directly,
pass `--official-openai` to either pilot command and set `OPENAI_API_KEY`
on the controller in place of the two Token VA variables. This route sends
Terra and Luna requests to `https://api.openai.com/v1` without the prefix.
It ignores `OPENAI_BASE_URL` and has a separate cache key. DeepSeek requests go to
its official Chat Completions endpoint. The upstream task grades the guest.
No model substitutes for a programmatic check. For model checks and simulated
replies, the API allowance includes hidden reasoning. The adapter reserves at
least 4,096 total tokens and rejects answers over the original visible limit.

The original selection runs used one full frame per turn. The new pilot
samples at 4 Hz and gives the planner up to three recent 1280 × 720 frames
plus requested crops. The latest full frame sets the coordinates. The planner
sees the remaining time and input budget. Up to 3,000 characters from 15
earlier notes supplement the last five notes for the active task. Chrome
exposes keyboard focus through the guest accessibility service. The runner
checks the focused control again before dispatch and withholds the key if
the target changed.

Each phase starts with a checklist from the same planner. When the planner
first reports completion and has time and turns left, it gets another turn
to check the result and correct omissions. Planning and review count toward
the same 500 turns and 1,800 seconds across phases. The limits remain 500
input receipts and 4,096 output tokens per request. The selection summary counts completed turns
from the hashed turn log. It also reports planning attempts, including plans
cancelled before execution. Requests without usage data contribute no tokens
to the recorded subtotal and are counted separately. A denied key stays
blocked. Two consecutive focus failures allow replanning. A successful
input turn resets the count. Luna checks have a 30-second deadline.

The full run uses the selected planner with direct OpenAI access. Run
`python -I scripts/lex-pilot.py A 002 --host HOST --official-openai`
with each ID from 001 through 108. Task 050 uses action snapshots only.
Report the 12 selection tasks separately from the other 96. Earlier
one-hour trials have a different cache key.

### Reproduce the pilot

Prepare the [Ubuntu host](osworld.md) and check out both repositories there.
Run `bash scripts/setup-lex-pilot.sh /path/to/freefall` once in the LiveStage
checkout. Use a clean pilot directory. Keep completed trials when replacing
the worker. Use the same LiveStage revision on the controller. Export
`TOKEN_VA_BASE_URL`, `TOKEN_VA_API_KEY` and `DEEPSEEK_API_KEY` on the controller
only. SSH carries a temporary relay credential. No product API key goes to
the guest.

```sh
uv venv --python 3.13 .venv/pilot
uv pip install --python .venv/pilot/bin/python . httpx==0.29.0
P=.venv/pilot/bin/python
"$P" -I scripts/lex-pilot.py B 013 --host "$HOST"
"$P" -I scripts/lex-selection.py --host "$HOST" --output "$PRIVATE" --pairs 1
"$P" -I scripts/lex-selection.py --host "$HOST" --output "$PRIVATE" --pairs 12
```

Review the first trial before expanding. Rerun the same command to resume.
For a separate batch, use a new output directory. For example,
`--start-pair 6 --pairs 12` runs pairs 6 through 12. Partial batches have
no winner. Combine their trial rows only after verifying both candidates
used the same protocol for each task.
The worker checks saved evidence before requesting a model. It preserves
zeroes and stores interrupted traces separately. Compare the complete groups
by mean score, then full-credit rate. A tie leaves selection open. Only
the winning group's first valid trials qualify for reuse. Report the other
96 tasks separately as a holdout. The voice candidates are GPT-Realtime 2.1
and GPT-4o mini Transcribe. Neither runs in this pilot.

Compare mean partial credit and full credit separately on all 108 tasks.
The [CUA report](https://github.com/lexmount/lexmount-CUA/blob/605fff0d197c0a747cd721871f56b1f5f0d7d8c6/docs/eval_reports/2e4f752-eval-report.md)
reports 75.16% mean credit and 37.96% full credit with upstream graders.
Its 76.58% mean includes changes to three graders. Use the upstream score as
the reference. Disclose judge and simulator models, network access, allowed
tools and the unit behind each step count.

Before a full run, verify the task and asset hashes, guest image, instruction
delivery, application dependencies, simulator, network policy (82 offline and
26 online) and grader revisions. Check both successful and failed fixtures.
Verify the 30-minute deadline across phases. Count planner turns and delivered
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
