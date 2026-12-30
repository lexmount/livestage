# Contributing to LiveStage

Use the [runner repository](https://github.com/lexmount/livestage) for tasks, adapters and scoring. Submit leaderboard results, evidence links and dashboard changes to [livestage-site](https://github.com/lexmount/livestage-site#for-agents).

## Choose a contribution

A category groups tracks. Each track contains benchmarks with a common goal. A method can compete on several benchmarks. Each result identifies the method, benchmark and version.

| Change | Where to start and what to include |
| --- | --- |
| Category | Reuse an existing category when possible. For a new one, open a website issue with the audience, question and tracks it covers. |
| Track | Explain why existing tracks cannot compare these methods fairly. Define the environment, input, output, timing and common metrics. Describe the protocol in [TRACKS.md](TRACKS.md) and supply the command to prepare, run and grade it. |
| Benchmark | Follow [AGENTS.md](AGENTS.md). Pin the inventory, hashes and scorer. Test clean setup, restart and invalid input. Nominate one shareable example ID and its exact input before testing, or explain why none can be shared. |
| Method | Provide a standalone adapter or reproducible configuration, version, permissions and reset steps. Exercise a bounded live case before publishing. |
| Result or update | Use the [livestage-site submission guide](https://github.com/lexmount/livestage-site#for-agents). Include the method build, dataset and scorer revisions, configuration, counts, failures and evidence. Identify what changed since the previous run. |

### Record the same example

We strongly recommend one optional screen recording per method on each benchmark, including reruns. Before running, find the benchmark in the [website catalog](https://github.com/lexmount/livestage-site/blob/main/benchmarks/catalog.json). Use `example.taskId` or the designated `demoTaskId` when there is no example. If neither exists, propose a task before recording. Keep the same input, mode, seed and reset state across methods. Never pick a better-looking attempt after scoring.

Show the prompt, actions and final state at normal speed, including failures. For a CLI or API, show a sanitized terminal. Keep recording outside the timed path. Label a separate replay and exclude it from scores. Keep raw files private. Only share a reviewed, redacted clip with explicit permission for public release. Include the task ID, method, result edition and whether this was the measured attempt or a replay. Refresh the link on updates or omit it. A missing demo never blocks a result or replaces required evidence.

## Check a change

Use Python 3.13 and Node.js 22. Follow the [installation steps](README.md#reproduce-the-published-comparison) first. From the repository root, run:

```sh
.venv/controller/bin/python -m unittest discover
.venv/controller/bin/python -m unittest discover -s workflow_tests
node --test scripts/desktop/remote.test.mjs
```

For a scoring change, include a small example that would give the wrong score before the fix. Rebuild the [published comparison](README.md#reproduce-the-published-comparison) in a fresh directory and explain any changed counts. An offline replay cannot establish how a new agent performs.

For a new live task, include a command that prepares the inputs, runs the agent and grades the result. Document the app version, permissions and reset steps. Follow the [evaluation requirements](AGENTS.md) and credit the [upstream sources](NOTICE).

## Open a pull request

Use a short title such as `fix: count a spoken interruption once`. Describe what a user can reproduce, which checks you ran and any effect on existing results. Remove account details and private recordings before sharing evidence. Follow the [security policy](SECURITY.md) for sensitive reports.

## Comparing results

Before a first run or refresh, note the intended case count and check the
relevant item below. Save outcomes as you go, including timeouts and failures.

- Game Bench: record the effective per-game clock, seed and early stops.
  Mention locale or outer time limits if they changed play.
- Full-Duplex Audio: distinguish speaking from stopping. With no speech,
  stopping is inapplicable.
- OSWorld: record the task subset and use partial credit consistently.

For each new or updated method, put the final count against the expected
count and an evidence link in the PR's `## Comparability` section. Group
methods with identical coverage. For example,
“Both methods covered 50/50 tasks across two shifts, including two timeouts.”
Explain exclusions, retries or scoring changes that could affect the order.
A different operator, build or dataset label alone needs no investigation.

The [reviewer and maintainer](docs/references/review-guidelines.md#result-comparability)
check the comparison. Apply these checks on the next run. Leave older rows
alone unless there is evidence of a material problem.
