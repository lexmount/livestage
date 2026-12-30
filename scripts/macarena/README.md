# MacArena (49 native macOS tasks)

Evaluate computer-use agents on the 49 MIT-licensed native macOS tasks from [MacPaw/MacArena](https://github.com/MacPaw/MacArena/tree/dcdc7d366da12641578ab90f085d69db91651c58/evaluation_examples/macarena) (`dcdc7d3`). Every trial binds to the validated UUID of a stopped macOS Sequoia UTM template (`1920 × 1200`, isolated Shared NAT without host shares or external storage), boots and validates a fresh APFS clone, runs official setup over guest port `5000`, loads an in-guest `pf` firewall blocking guest-originated host and LAN connections while provisioning a per-trial `root` SSH grading key and revoking `admin` privilege escalation, invokes the selected agent adapter in a default-deny macOS Seatbelt sandbox, grades the final guest state through the independent `root` SSH channel from a non-writable working directory, and destroys the disposable VM.

[Browse all 49 tasks, categories, overrides and SHA-256 digests](tasks.csv).

## Offline score verification and report generation

No VM, macOS guest image or provider API key is needed to verify the published 49-task cohort and rebuild the bilingual report:

```sh
livestage snapshot ../livestage-site/results/macarena.json
livestage report ../livestage-site/results/macarena.json out/macarena-report
```

Open `out/macarena-report/en/index.html` or `out/macarena-report/zh/index.html`. Every task page shows the prompt, per-harness pass/fail outcome, unmodified upstream grader result, turn count, desktop call count, elapsed time, token breakdown and trial evidence SHA-256.

## Pinned task inventory and reviewed overrides

| Category | Tasks | Scope |
| --- | ---: | --- |
| `productivity` | 14 | Notes, Calendar, Reminders, Obsidian, Pages, Numbers, Keynote |
| `system_apps` | 12 | Contacts, Clock, Calculator, Finder, Preview, Shortcuts |
| `advanced_apps` | 9 | VS Code, Jupyter Notebook, Terminal workflows, developer tools |
| `system_and_interface` | 8 | System Settings, Automator batch actions, appearance and PDF assembly |
| `file_management` | 6 | Archive management, PDF page manipulation, folder organization |

Before launching any VM, `livestage macarena-plan` verifies a clean `MacPaw/MacArena` checkout at `dcdc7d366da12641578ab90f085d69db91651c58` and matches every file in `evaluation_examples/macarena/*/*.json` against [`livestage/macarena.tsv`](../../livestage/macarena.tsv).

Five upstream tasks contain confirmed setup or grader bugs documented in [`livestage/macarena_overrides.json`](../../livestage/macarena_overrides.json):

- `450f6f33-bf2c-43bf-a349-4363e9b75740` (`system_apps`): upstream evaluator pasted a multiline `def` script into a single semicolon-joined `python3 -c` one-liner (`SyntaxError`).
- `5649b5ef-5592-4c35-bed0-631809292b61` (`productivity`): Obsidian installs community plugins under `<vault>/.obsidian/plugins/<id>`, whereas the upstream check looked under `<vault>/<id>`.
- `7b655b3b-5c21-41cb-a7ba-52cfe076e92f` (`file_management`): upstream `pre_command` ran `rm -f ~/Documents/PreviewTasks/proposal_draft.pdf` after `DesktopEnv` uploaded `proposal_draft.pdf`.
- `881123b1-c858-4eef-96bf-0fa6c2394b83` (`system_and_interface`): upstream `pre_command` and evaluator were copy-pasted from a `~/Pictures/To Convert` task instead of `~/Desktop/Images` (`600 px` width).
- `d2b53cf2-aa18-44aa-a8d5-84194a7791d0` (`advanced_apps`): instruction and `pre_command` target `~/Desktop/Data_Exploration.ipynb`, whereas the upstream evaluator checked `~/Documents/Data_Exploration.ipynb`.

The runner executes both the unmodified upstream check (`upstream_score`) and the verified override (`score`) and records both values on every trial.

## Provision the Apple Silicon host and UTM template

Use an Apple Silicon Mac on APFS with UTM (`utmctl` in `/Applications/UTM.app/Contents/MacOS`), Python 3.13, `uv` and a licensed macOS Sequoia guest prepared per the [upstream MacArena VM guide](https://github.com/MacPaw/MacArena/tree/dcdc7d366da12641578ab90f085d69db91651c58). Apple's Virtualization framework permits at most two concurrent macOS guests per host.

Run template setup from a macOS Terminal window that has Automation permission to control UTM:

```sh
git clone https://github.com/MacPaw/MacArena.git out/MacArena
git -C out/MacArena checkout dcdc7d366da12641578ab90f085d69db91651c58
.venv/bin/livestage macarena-plan out/MacArena

sh scripts/macarena/make_template.sh /path/to/MacArena.utm out/macarena-work /path/to/ui-harness
# Inside the booted guest, enable Accessibility and Screen Recording for Terminal and the guest helper, then seal:
sh scripts/macarena/make_template.sh finish out/macarena-work
```

`make_template.sh` creates an APFS copy at `out/macarena-work/templates/LiveStageMacArena.utm` with a fresh UUID and MAC address, `ClipboardSharing=false`, `DynamicResolution=false` (`1920 × 1200`), and a dedicated `out/macarena-work/guest_key`. Keep the sealed template stopped during evaluation.

## Lex-Freefall pilot

Use a clean Freefall checkout at `e2644207c196d70f737a4a4260e30a34baefe470`.
Keep the adapter runtime, runner checkout, MacArena checkout, template and results
in separate directories. The runtime contains a 1920 × 1200 guest helper and
an isolated Python 3.13 environment. Only the guest runs the Swift helper.

```sh
bash scripts/macarena/setup-lex.sh "$FREEFALL" "$RUNTIME"
export LEX_MAC_GUEST="$RUNTIME/livestage-macarena-guest"
sh scripts/macarena/make_template.sh "$SOURCE_VM" "$WORK"
```

Authorize the guest key and grant Accessibility and Screen Recording to
`~/livestage-macarena-guest` inside the guest. Seal the template as above.
Set `TOKEN_VA_BASE_URL` and `TOKEN_VA_API_KEY` on the controller only. The
sandbox receives a temporary loopback token. The controller accepts only
GPT-6.1 Terra Responses and GPT-6 Luna Decisions at the pinned TLS service.

```sh
.venv/bin/python -I scripts/macarena/run.py "$MACARENA" "$WORK" "$RESULTS" \
  --product lex-freefall --adapter-cmd "$RUNTIME/adapter" \
  --ids dcd13aac-8c9a-4bff-b182-b5e2045b4d39
```

Start with the archive task. After verifying the first trial, omit `--ids`
to resume the three-task pilot. For the complete inventory, replace the
`--ids` option and its value with `--all-macpaw`. This schedules all 49
MacPaw tasks and reuses valid results in the same output directory.
Each task has 1,800 seconds. Lex-Freefall stops after at most 60 turns.

## Tested harness configurations

In the published `macarena-1` comparison, all four harnesses used `deepseek-v4.1-flash-1214` (`reasoning_effort="high"`), up to `60` model turns and `1800` seconds per task:

| Product ID | Name | Pinned revision | Source |
| --- | --- | --- | --- |
| `lexmount-cua` | Lexmount CUA | `9740f6499b20` | Lexmount internal repository |
| `openjiuwen` | openJiuwen | `41f28a149430` | [`openJiuwen-ai/computer-use`](https://github.com/openJiuwen-ai/computer-use/tree/41f28a14943074793dea3c267b9be704c22058ad) |
| `deepseek-harness` | deepseek-harness | `351da92bc9ee` | [`deepseek-ai/deepseek-harness`](https://github.com/deepseek-ai/deepseek-harness/tree/351da92bc9ee8242a98d36f9aca8101055655d46) |
| `nvidia-noca` | NVIDIA NOCA | `0807956d52a0` | [`NVIDIA/NOCA`](https://github.com/NVIDIA/NOCA/tree/0807956d52a0da2664259973ceb5d1e9122dd00f) |

An adapter executable must reside in its own directory outside the `livestage`, `MacArena`, `work` and `output` trees. It receives two arguments (`<request.json>` and `<result.json>`) inside a default-deny macOS Seatbelt sandbox (`/usr/bin/sandbox-exec`) with a dedicated per-trial temporary `HOME`, `TMPDIR`, staged guest SSH key and runner-managed loopback network forwarders (`guest_ssh_port`, `guest_server_url`, optional `guest_cdp_url` and authenticated `LIVESTAGE_MODEL_BASE_URL` requiring the per-trial bearer token placed in `LIVESTAGE_MODEL_API_KEY` / `OPENAI_API_KEY`). Each runner invocation holds an exclusive lifetime lock on the run directory across reconciliation, trial execution and VM cleanup so concurrent invocations fail closed without disturbing active clones. The sandbox blocks host AppleEvents/IPC, blocks all writes outside the trial staging directory, blocks reads outside system and declared runtime directories (`--adapter-root /path/to/runtime`), and blocks direct connections to unrelated host-local ports or external hosts. The adapter writes `status`, `turns`, `actions`, `elapsed_ms`, `input_tokens`, `cache_read_tokens` and `output_tokens` to `<result.json>`.

## Run live trials and export a cohort

```sh
export LIVESTAGE_MODEL_API_KEY="..."
export LIVESTAGE_MODEL_BASE_URL="https://api.deepseek.com/v1"

# New runs use deepseek-flash at high effort. Existing profiles retain their recorded model.
.venv/bin/python -I scripts/macarena/run.py out/MacArena out/macarena-work out/macarena-runs \
  --product openjiuwen \
  --product-name "openJiuwen" \
  --product-revision 41f28a14943074793dea3c267b9be704c22058ad \
  --product-repo https://github.com/openJiuwen-ai/computer-use \
  --adapter-cmd /path/to/openjiuwen-adapter \
  --ids dcd13aac-8c9a-4bff-b182-b5e2045b4d39

# Full 49-task run (resumes missing or infra_failed cases only; preserves completed failures):
.venv/bin/python -I scripts/macarena/run.py out/MacArena out/macarena-work out/macarena-runs \
  --product openjiuwen \
  --adapter-cmd /path/to/openjiuwen-adapter

# Verify all saved evidence offline and export macarena.json:
.venv/bin/python -I scripts/macarena/run.py out/MacArena out/macarena-work out/macarena-runs \
  --offline --export out/macarena.json
.venv/bin/livestage report out/macarena.json out/macarena-report
```

Rerunning the same command skips every graded trial (including `0`-point failures) and retries only unrun tasks or `infra_failed` VM bootstrap errors. Changing a task file, result digest or adapter profile stops the export with a validation error. Keep raw guest screenshots and model call logs outside Git.
