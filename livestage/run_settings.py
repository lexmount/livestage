"""Settings attached to the reviewed Freefall 0.3.1 comparison only."""

from .freefall_profile import LEGACY_REV

SOURCE = f"https://github.com/walidboulanouar/freefall/blob/{LEGACY_REV}/src/freefall/config.py"
BUILDS = {
    "standalone": "1002552",
    "mac-desktop": "1002552 / 1002610",
    "osworld-v21": "1002633",
    "actions": "1002552",
    "fdb-action": "1002610",
    "fdb-acoustic": "1002610",
    "game-bench": "—",
}
BUDGETS = {
    "standalone": ("600", "16 turns · 60 s", "16 轮 · 60 秒"),
    "mac-desktop": ("4096", "25 turns · 100 s", "25 轮 · 100 秒"),
    "osworld-v21": ("16384", "600 s per phase", "每阶段 600 秒"),
    "game-bench": ("4096", "Game clock", "游戏计时"),
}


def settings_for(name, glide=None, game=None):
    def row(en, zh, default, used, cn=None):
        return dict(en=[en, default, used], zh=[zh, default, cn or used])

    def build(value):
        return [
            row(
                "Build",
                "构建版本",
                "—",
                value if value != "—" else "Undisclosed",
                value if value != "—" else "未公开",
            ),
            row("Model", "模型", "—", "Undisclosed", "未公开"),
        ]

    free = [row("Version", "版本", "0.3.1", "0.3.1")]
    sky = build(BUILDS[name])
    if name in BUDGETS:
        tokens, en, zh = BUDGETS[name]
        free.extend(
            [
                row("Planner", "规划模型", "Claude Haiku 5.5 (OpenRouter)", "GPT-6 Luna (OpenAI)"),
                row("Decider", "决策模型", "GPT-6 Luna", "GPT-6 Luna"),
                row("Output tokens per turn", "单轮输出上限", "600", tokens),
                row("Task budget", "任务预算", "—", en, zh),
            ]
        )
        if name == "standalone":
            free.append(
                row("Speech input", "语音输入", "GPT-4o mini Transcribe", "GPT-4o mini Transcribe")
            )
        if name == "osworld-v21":
            free.append(
                row(
                    "Remote display",
                    "远程画面",
                    "4 FPS",
                    "4 FPS except 050 (snapshots)",
                    "4 FPS，第 050 题按操作截图",
                )
            )
            sky.append(row("Remote display", "远程画面", "—", "Action snapshots", "按操作截图"))
        if name == "mac-desktop":
            free.append(
                row(
                    "Confirmations",
                    "操作确认",
                    "On",
                    "Selected guest actions only",
                    "仅确认部分虚拟机内操作",
                )
            )
        if name == "game-bench":
            free.append(row("Mid-turn replanning", "轮内重新规划", "—", "Off", "关闭"))
            sky.append(
                row(
                    "Source",
                    "来源",
                    "—",
                    "Publisher · Chinese · seed 1",
                    "官方成绩 · 中文 · 种子 1",
                )
            )
    else:
        free.append(row("Live voice", "实时语音", "Gemini Live 1", "Gemini 4 Live"))
    profiles = {"freefall": dict(rows=free, source=SOURCE), "skydive": dict(rows=sky)}
    if glide:
        profiles["glide"] = dict(rows=build(glide))
    if game:
        profiles["glide"] = dict(
            rows=[
                row("Build", "构建版本", "—", game["version"]),
                row("Models", "模型", "—", game["model"]),
                row("Language", "语言", "—", game["language"]),
            ]
        )
    return profiles
