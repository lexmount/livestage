# LiveStage releases

## 0.6.1 (patch)

Freefall records when each Live tool batch starts and finishes relative to
the interruption. Desktop lock conflicts invalidate the trial. OSWorld
can recover once from a completed planner turn with no text. Published
scores stay unchanged. See [the diagnostic cases](docs/freefall.md#diagnostic-cases).

## 0.6.0 (minor)

Run Freefall 0.3.1 across seven studies and compare the results with earlier
trials. The offline report covers both languages and links each score to its
task records. See [Freefall settings and commands](docs/freefall.md).

## 0.5.2 (patch)

Live OSWorld trials wait for the Ubuntu desktop before handing control to the
agent. Task 061 can resume a broken Flatpak download in the same VM.
A stalled Freefall decision request can retry once within the original
deadline. Task reports identify runs with live video and direct keyboard input.

## 0.5.1 (patch)

Freefall can now type and use keyboard shortcuts in the OSWorld guest.
The runner uses Freefall’s OpenAI decision service to check for screen changes
that call for a new plan. Existing scores and recordings stay on disk.

## 0.5.0 (minor)

Stream selected OSWorld 2.1 desktops while agents work. Record the guest display
and use `livestage osworld-compare` to view matched runs side by side, with
optional scores from the original screenshot trials.

## 0.4.0 (minor)

Run OSWorld v2.1 with Skydive and Freefall on separate Ubuntu desktops.
Use `livestage osworld-plan` to check the task inventory and
`livestage osworld-export` to build a bilingual report input from both sets
of graded trials.

## 0.3.0 (minor)

Run Game Bench with `livestage games`. Check the browser without an agent,
practice with Skydive or record and score a full session. Existing results
remain reproducible offline.
