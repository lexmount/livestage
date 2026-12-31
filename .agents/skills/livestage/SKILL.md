---
name: livestage
description: Evaluate spoken computer-use agents and audit paired evidence for LiveStage reports.
---

Before starting or resuming a run, [check the benchmark notes](https://github.com/lexmount/livestage/blob/main/CONTRIBUTING.md#comparing-results).
Record the expected total and metric. In `## Comparability`, give the final
count against that total per method, link evidence and explain material
differences in the scored population or metric. Count a retried task once.
Keep partial runs unranked.

Use the [shared benchmark report skill](https://github.com/lexmount/webstone/blob/v0.12.0/.agents/skills/benchmark-report/SKILL.md) and its evaluation design, audit, presentation and release references. The local entry point below covers computer-use inputs. Webstone's browser CLI has no native Mac adapter.

Before the first run or a refresh, check the [contribution guide](https://github.com/lexmount/livestage/blob/main/CONTRIBUTING.md#choose-a-contribution) and [site catalog](https://github.com/lexmount/livestage-site/blob/main/benchmarks/catalog.json). Strongly recommend an optional screen recording of the same `example.taskId` or `demoTaskId` for each method. Match the input, mode and seed. Keep raw captures private. Record the task, method, edition and measured or replay status for handoff. Refresh the demo with new results or omit it. Never reuse an earlier clip as current, include replays in scores or publish without explicit permission. Missing demos do not block results.

1. Identify the measurement. A transcript, endpoint, live reply, screen observation and graded application state answer different questions. Read TRACKS.md. Freeze the edition, split, ordered case IDs, input hashes, product versions, resources, timing window, repetition count and permitted actions.
2. Check one bounded sample per product with matched inputs. Keep native sessions on isolated desktops. Disable real transactions and outgoing messages. Keep videos, simulations and third-party reproductions outside product scores.
3. For independent recordings use livestage.batch.replay. Use one worker for a shared device. Change output directories when the input, adapter or profile changes. Save raw evidence outside Git.
4. Compare the observed cases to the frozen inventory by ID and digest, including all failures. Use the suite's grader. Report unrun cases separately and withhold a paired comparison until both products cover the same inventory and protocol.
5. Use `livestage snapshot FILE` and `livestage report FILE DIR` for paired studies. Add input definitions in the catalog. Attach one-off observations by evidence SHA-256. Never fork a page for a run or hardcode its totals. Validate every rendered route against the shared template. Keep speech transcripts private unless the release permits redistribution. Run the checks in [CONTRIBUTING.md](../../../CONTRIBUTING.md).

For each live run, follow the repository's [reproducibility requirements](../../../AGENTS.md). Use the installed commands from the [live evaluation guide](../../../docs/running.md) and preserve their versioned outputs. A session-assisted trial cannot fill a missing case in a standalone cohort.
