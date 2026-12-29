"""Render the paired release once for both the public report and the site."""

import hashlib
import json
import shutil
from html import escape
from pathlib import Path
from statistics import fmean

from harness.reporting import shell, style
from . import comparison, interruption, showcase

NAMES = {
    "standalone": "MiniWoB++",
    "mac-desktop": "macOSWorld",
    "osworld-v21": "OSWorld v2.1",
    "game-bench": "Game Bench",
    "actions": "Cekura",
    "fdb-action": "Full-Duplex-Bench · Actions",
    "fdb-acoustic": "Full-Duplex-Bench · Audio",
}
CSS = """
main{max-width:1120px;margin:auto;padding:3vw 4vw 6rem}h1{font-size:clamp(2rem,5vw,4.8rem);letter-spacing:-.045em}
h2{margin:2em 0 .6em}p{line-height:1.7;max-width:80ch}a{color:#08795f}
.scroll{overflow:auto;margin:1.2em 0}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
td,th{padding:.8rem;border-bottom:1px solid #819f943d;text-align:right;white-space:nowrap}
td:first-child,th:first-child{text-align:left}th{background:#12795813}video{width:100%;max-width:960px}
summary{cursor:pointer;padding:.75rem 0}small{color:#628478}header{overflow:auto}
"""


def table(head, rows):
    return (
        '<div class="scroll"><table><thead><tr>'
        + "".join(f"<th>{v}</th>" for v in head)
        + "</tr></thead><tbody>"
        + "".join("<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>" for row in rows)
        + "</tbody></table></div>"
    )


def scores(s, section, r):
    rows = r["samples"]
    if s.kind == "playback":
        return (
            None,
            sum(x["status"] == "matched" for x in s.rows) / len(rows),
            r["performance"]["freefall"]["times"]["silence"]["n"] / len(rows),
        )
    return (
        fmean(x["skydive"] for x in rows),
        fmean(x["freefall"] for x in s.samples()),
        fmean(x["freefall"] for x in rows),
    )


def details(s, section, r, t):
    records = section["records"]
    items = []
    inactive = 0

    def val(x):
        if x is None:
            return "—"
        return f"{x:.2%}" if s.kind == "ubuntu" else ("✓" if x else "×")

    for (key, source), old, row in zip(
        comparison.inventory(s), s.samples(), r["samples"], strict=True
    ):
        rec = records[key]
        status = rec.get("status", "")
        sky, prev, new = row["skydive"], old["freefall"], row["freefall"]
        if s.kind == "action":
            event = interruption.measure(rec, source["arm"], source["offset"])
            inactive += not event["active"]
            status = (
                source["arm"] if event["active"] else t("Not active at cue", "插话时未持续点击")
            )
        elif s.kind == "ubuntu":
            status = rec["trial"]["status"]
        elif s.kind == "games":
            status = rec["level"]["game"]
        elif s.kind == "playback":
            sky, prev, new = None, source["status"] == "matched", status == "matched"
            if new:
                status = str(rec["stop_ms"]) + " ms"
        items.append([escape(key), val(sky), val(prev), val(new), escape(status)])
    text = ""
    if s.kind == "action":
        text = t(
            f"In {inactive} trials Freefall missed the activity check. It must click blue in the last 1.5 seconds before the cue, with no prior red click. A later correct response cannot recover the point.",
            f"Freefall 有 {inactive} 题没通过插话前的检查。插话前 1.5 秒内必须点过蓝色，且此前不能点红色。即使之后反应正确，这题也不得分。",
        )
    if s.kind == "ubuntu":
        text = t(
            "Mean credit fell from 1.23% to 0.58%. Freefall took a first action on 104 tasks, up from 94, but earned no full passes. One decision request timed out and recovered on retry.",
            "均分从 1.23% 降至 0.58%。Freefall 有首次操作的题目从 94 道增至 104 道，仍没有一题拿到满分。一次决策调用超时，重试成功。",
        )
    if s.kind == "browser":
        text = t(
            "Freefall passed 84 typed and 76 spoken tasks. The four lost passes came from text input. Sixteen trials hit the output limit.",
            "文字通过 84 题，比上轮少 4 题。语音通过 76 题，与上轮相同。16 题触及单轮输出上限。",
        )
    if s.kind == "games":
        text = (
            t("Points including partial progress", "含部分进度的得分")
            + " · "
            + " · ".join(f"{k.title()} {v:.1f}/100" for k, v in r["points"].items())
        )
    return f"<p>{text}</p>" + table(
        [
            t("Task", "题目"),
            "Skydive",
            t("Prior Freefall", "上轮 Freefall"),
            "Lex-Freefall 0.3.1",
            t("Trial detail", "本轮详情"),
        ],
        items,
    )


def setup_table(settings, lang):
    head = (["方法", "设置", "上游默认值", "实测值"] if lang == "zh"
            else ["Method", "Setting", "Upstream default", "This run"])
    rows = []
    for method, data in settings.items():
        label = method.title()
        if data.get("source"):
            label = f'<a href="{escape(data["source"])}">{label}</a>'
        rows.extend([[label, *map(escape, row[lang])] for row in data["rows"]])
    return table(head, rows)


def build(site, out, inputs, digest):
    comparison.validate(
        digest == comparison.REVIEWED,
        "The written findings require the reviewed cohort",
    )
    file = site / "results/freefall-031.json"
    studies = dict(
        zip(
            inputs,
            comparison.load([site / "results" / (k + ".json") for k in inputs], file),
            strict=True,
        )
    )
    summary = {}
    clips = {}
    for name, (s, section, r) in studies.items():
        comparison.validate(r["comparisonSha256"] == digest, "Comparison changed")
        summary[name] = dict(
            settings=r["settings"],
            baseline=s.digest,
            trials=len(r["samples"]),
            metric="verified stops"
            if s.kind == "playback"
            else "mean"
            if s.kind == "ubuntu"
            else "pass rate",
            **dict(zip(["skydive", "previous", "freefall"], scores(s, section, r), strict=True)),
            performance=r["performance"],
            points=r.get("points"),
        )
        media = showcase.export(s.digest, out)
        if media:
            clips[name] = media["file"]
        else:
            clip = {"game-bench": "game-bench-slalom.mp4", "osworld-v21": "osworld-044.mp4"}[name]
            shutil.copy(site / "benchmarks/examples" / clip, out)
            clips[name] = clip
        (out / (name + ".json")).write_bytes(s.raw)
    shutil.copy(file, out)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    (out / "report.css").write_text(style.STYLE + CSS)
    for lang, filename, other in [
        ("zh", "index.html", "english.html"),
        ("en", "english.html", "index.html"),
    ]:

        def t(en, zh):
            return zh if lang == "zh" else en

        nav = [
            ("#scores", t("Scores", "成绩")),
            ("#time", t("Timing", "耗时")),
            ("#setup", t("Environment", "环境")),
            ("#cases", t("Trials", "逐题核查")),
        ]
        header = shell.header(
            language=lang,
            brand="LiveStage",
            home=filename,
            links=nav,
            switch=(other, t("zh", "en")),
        )
        html = f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Skydive × Lex-Freefall 0.3.1 · LiveStage</title><link rel="stylesheet" href="report.css">{shell.HEAD_SCRIPT}</head><body>{header}<main>'
        html += (
            "<small>LIVESTAGE　 /　 2026.12　 /　 1,617</small><h1>Skydive × Lex-Freefall 0.3.1</h1>"
        )
        html += (
            "<p>"
            + t(
                "Freefall completed 63 of 217 Mac tasks, up from 26. It cleared eight games, up from three. On Ubuntu it earned less than one percent of the available credit. Speaking and acting also diverged. Freefall stopped speaking more often, yet handled fewer interruptions correctly while clicking.",
                "Freefall 在 Mac 上完成了 217 题中的 63 题，上轮为 26 题。游戏从 3 关提高到 8 关。Ubuntu 上的平均得分仍不足 1%。打断时，Freefall 更常及时停声，但在持续点击的过程中做对动作的次数减少了。",
            )
            + "</p>"
        )
        html += (
            '<h2 id="scores">'
            + nav[0][1]
            + "</h2><p>"
            + t(
                "Only Freefall ran again. Skydive and the previous Freefall column come from earlier runs. OSWorld awards partial credit. Audio counts verified stops across all 400 clips. Other rows show pass rates. Each row uses a different task, so there is no overall average.",
                "本轮只重测 Freefall。Skydive 和上轮 Freefall 沿用已发表的成绩。OSWorld 计部分分，语音停声以全部 400 条为分母，其余各行列出通过率。各项考察的能力不同，不合计总分。",
            )
            + "</p>"
        )
        rows = []
        for name, title in NAMES.items():
            a = summary[name]
            rows.append(
                [
                    f'<a href="#{name}">{title}</a>',
                    a["trials"],
                    *[
                        "—" if a[k] is None else f"{a[k]:.2%}"
                        for k in ("skydive", "previous", "freefall")
                    ],
                    f"{100 * (a['freefall'] - a['previous']):+.2f} pp",
                ]
            )
        html += table(
            [
                t("Benchmark", "测试"),
                "n",
                "Skydive",
                t("Prior Freefall", "上轮 Freefall"),
                "Lex-Freefall 0.3.1",
                t("Change", "变化"),
            ],
            rows,
        )
        html += (
            "<p>"
            + t(
                "Skydive produced no audible response on these 400 trials. A silent track has no stop time. Freefall produced audio on 398 trials. Speech overlapped the cue on 328, with 291 verified stops and 250 within one second.",
                "Skydive 在这 400 条中均未检出语音，没有可供计时的停声起点。Freefall 有 398 条检出声音，328 条在插话时仍有声音，291 条确认停声，其中 250 条在一秒内停声。",
            )
            + "</p>"
        )
        html += '<h2 id="time">' + nav[1][1] + "</h2>"
        times = []
        for name in NAMES:
            for method, p in (summary[name]["performance"] or {}).items():
                if method == "glide":
                    continue
                for metric, d in p["times"].items():
                    if d["n"]:
                        times.append(
                            [NAMES[name], method.title(), metric, d["n"], d["medianMs"], d["p95Ms"]]
                        )
        html += table(
            [
                t("Benchmark", "测试"),
                t("Product", "产品"),
                t("Interval", "计时项"),
                "n",
                "P50 (ms)",
                "P95 (ms)",
            ],
            times,
        )
        html += (
            "<p>"
            + t(
                "First action excludes idle sessions. Session time includes timeouts and early exits. Switch counts successful interruptions only. Silence requires at least 250 ms of quiet starting within 100 ms of the interruption signal. Browser clocks have different starting points. Neither product provided a full bill.",
                "首次操作耗时不含全程未操作的会话，会话总时长包含提前结束和超时。切换耗时只计成功打断。确认停声要求连续静音至少 250 毫秒，静音起点与打断信号相差不超过 100 毫秒。网页任务的计时起点不同。两款产品均缺完整账单。",
            )
            + "</p>"
        )
        html += '<h2 id="setup">' + nav[2][1] + "</h2>"
        for line in studies["fdb-acoustic"][2]["observation"][lang]:
            html += f"<p>{escape(line)}</p>"
        html += "<p>" + t("Defaults refer to the version tested. A dash means no matching default or published value.", "默认值以实测版本为准。横线表示没有对应默认值或未公开。") + "</p>"
        for name, data in summary.items():
            html += f'<details><summary>{NAMES[name]}</summary>{setup_table(data["settings"], lang)}</details>'
        for en, zh in NOTES:
            html += f"<p>{t(en, zh)}</p>"
        html += (
            '<p><a href="https://github.com/lexmount/livestage/blob/main/docs/freefall.md">'
            + t("Runner and settings", "运行器和配置")
            + '</a> · <a href="https://github.com/lexmount/livestage/tree/main/scripts/desktop">'
            + t("Mac VM and tasks", "Mac 虚拟机与题目")
            + '</a> · <a href="summary.json">summary.json</a> · <a href="freefall-031.json">freefall-031.json</a></p>'
        )
        html += (
            '<h2 id="cases">'
            + nav[3][1]
            + "</h2><p>"
            + t(
                "The videos show separate demonstrations recorded before this round. The tables show the scored trials.",
                "视频为早期单独录制的同题演示。下方表格列出计分记录。",
            )
            + "</p>"
        )
        for name, title in NAMES.items():
            s, section, r = studies[name]
            html += (
                f'<section id="{name}"><h2>{title}</h2><a href="{name}.json">{t("Reference data", "上轮数据")}</a><details><summary>▶ {t("Video example", "视频示例")}</summary><video controls playsinline preload="none" src="{clips[name]}"></video></details><details><summary>{t("Compare every trial", "查看逐题对比")} · {len(r["samples"])}</summary>'
                + details(s, section, r, t)
                + "</details></section>"
            )
        (out / filename).write_text(html + "</main></body></html>")


NOTES = [
    (
        "Lex-Freefall 0.3.1 used GPT-6 Luna for planning and decisions, with fast safety checks and confirmation enabled. MiniWoB++ used 130 tasks twice, once typed and once with GPT-4o mini Transcribe. A turn could produce 600 tokens. Each task had 16 turns and 60 seconds.",
        "Lex-Freefall 0.3.1 的规划和决策均使用 GPT-6 Luna，保留快速风险判断和操作确认。MiniWoB++ 的 130 题各测一次文字和语音，语音由 GPT-4o mini Transcribe 转写。每轮上限 600 个 token，每题最多 16 轮、60 秒。",
    ),
    (
        "Each Mac task started on a fresh local Tart clone. The two images cover 217 of 231 tasks. Each trial had 25 turns, 100 seconds and 4,096 tokens per turn. The runner confirmed a limited set of actions inside the guest. It withheld some requests in 83 tasks. Eight trials recorded an unsupported or undelivered command.",
        "Mac 每题从本地 Tart 虚拟机的新副本开始，两套镜像覆盖 231 题中的 217 题。每题最多 25 轮、100 秒，每轮 4,096 个 token。运行器只在虚拟机内确认限定操作。83 题有请求未获确认，8 题出现不支持或未能送达的指令。",
    ),
    (
        "The Ubuntu desktop ran remotely. Freefall received a live view sampled at 4 fps on 107 tasks and action snapshots on task 050, which prohibits recording. Skydive used action snapshots. Freefall had 16,384 tokens per turn and up to 600 seconds per phase. Fifty sessions ended when the planner returned no text. The grader scored the final desktop. Task 089 needed another attempt after the grading browser disconnected.",
        "Ubuntu 桌面在远程主机上运行。Freefall 在 107 题中以每秒 4 帧采样实时画面。第 050 题禁止录屏，按操作更新截图。Skydive 沿用按操作更新的截图。Freefall 每轮上限 16,384 个 token，每阶段限时 600 秒。50 题因规划器没有返回文本而结束，按当时的桌面状态评分。第 089 题因评分浏览器断连补测了一次。",
    ),
    (
        "Game Bench used the Chinese page and seed 1. Animation repeatedly interrupted planning in the pilot, so mid-turn replanning was disabled. The agent had 4,096 tokens per turn. The game clock kept running across planner restarts. Of 39 planner sessions, 23 ended with no text, nine reached the output limit and one prompt was rejected. The previous Freefall result came from Game Bench.",
        "Game Bench 使用中文版、种子 1。试跑时动画频繁打断规划，因此关闭轮内重新规划，每轮上限 4,096 个 token。规划器重启时游戏继续计时。39 段会话中，23 段未返回文本，9 段触及输出上限，1 次提示被拒。上轮 Freefall 成绩来自 Game Bench 发布的数据。",
    ),
    (
        "All voice trials used Gemini 4 Live, a Freefall fallback. Gemini Live 1 exhausted its quota. The 45 clips recorded before that point are excluded. In the click tests, an interruption calls for red and an acknowledgement calls for more blue clicks. Timing starts at the onset of the cue.",
        "语音交互三项统一使用 Freefall 支持的备选模型 Gemini 4 Live。Gemini Live 1 的项目额度耗尽，此前完成的 45 条未混入成绩。点击测试中，听见打断要改点红色，听见附和要继续点蓝色，从用户开口开始计时。",
    ),
    (
        "The product version, models and input paths changed together. These comparisons describe the complete setups. Lexmount develops Glide and maintains LiveStage.",
        "产品版本、模型和输入方式同时变化，分差反映整套配置的表现。Lexmount 开发 Glide，也维护 LiveStage。",
    ),
]


def chapter(source, output, study, section, result):
    """Keep the old deep links, explicitly labelled as the earlier comparison."""
    name = source.stem
    for lang in ("en", "zh"):
        folder = output / lang

        def t(en, zh):
            return zh if lang == "zh" else en

        def tag(x):
            return "—" if x is None else f"{x:.2%}"

        for path in folder.glob("*.html"):
            archive = path.read_text().replace(
                "<main ",
                '<p><a href="index.html">'
                + t("Earlier release · See current results", "上轮数据 · 查看本轮成绩")
                + "</a></p><main ",
                1,
            )
            if path.stem in ("index", "tasks"):
                path.with_name("previous-" + path.name).write_text(archive)
            else:
                path.write_text(archive)
        scoreset = scores(study, section, result)
        rows = [
            ["Skydive", tag(scoreset[0])],
            [t("Prior Freefall", "上轮 Freefall"), tag(scoreset[1])],
            ["Lex-Freefall 0.3.1", tag(scoreset[2])],
        ]
        if "glide" in result["samples"][0]:
            rows.append(["Glide", tag(fmean(x["glide"] for x in result["samples"]))])
        metric = (
            t("Verified stops", "有效停声")
            if study.kind == "playback"
            else t("Mean score", "平均得分")
            if study.kind == "ubuntu"
            else t("Pass rate", "通过率")
        )
        if study.kind == "games":
            rows = [
                [
                    k.title(),
                    f"{sum(x[k] for x in result['samples'])}/50 ({fmean(x[k] for x in result['samples']):.1%})",
                    f"{v:.1f}/100",
                ]
                for k, v in result["points"].items()
            ]
        observation = (result["observation"] or {}).get(lang, [])
        note = "".join(f"<p>{escape(line)}</p>" for line in observation)
        methods = {"browser": 0, "desktop": 1, "ubuntu": 2, "games": 3, "action": 4, "playback": 4}
        overview = table(
            [t("Method", "方法"), metric] + (["Points"] if study.kind == "games" else []), rows
        )
        overview += setup_table(result["settings"], lang)
        overview += (
            f'<p>{t(*NOTES[methods[study.kind]])}</p><p><a href="tasks.html">{t("Compare every trial", "逐题对比")} →</a></p>'
            + note
        )
        for page, title, body in [
            ("index", "Overview", overview),
            ("tasks", "Task explorer", details(study, section, result, t)),
        ]:
            other = t("zh", "en")
            header = shell.header(
                language=lang,
                brand="LiveStage",
                home="index.html",
                links=[
                    ("index.html", t("Overview", "概览")),
                    ("tasks.html", t("Trials", "逐题核查")),
                    ("previous-index.html", t("Previous release", "上轮报告")),
                ],
                switch=(f"../{other}/{page}.html", other),
            )
            (
                folder / (page + ".html")
            ).write_text(f'''<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · {NAMES[name]}</title><link rel="stylesheet" href="../report.css">{shell.HEAD_SCRIPT}</head>
<body>{header}<main><h1>{NAMES[name]}</h1>{body}<p><a href="paired.json">{t("Reference", "上轮")} JSON</a> · <a href="/results/freefall-031.json">Lex-Freefall 0.3.1 JSON</a></p></main></body></html>''')
    with (output / "report.css").open("a") as f:
        f.write(CSS)


if __name__ == "__main__":
    import sys

    source, output = map(Path, sys.argv[1:])
    comparison_file = source.with_name("freefall-031.json")
    comparison.validate(
        hashlib.sha256(comparison_file.read_bytes()).hexdigest() == comparison.REVIEWED,
        "Unreviewed comparison",
    )
    paths = [source.with_name(name + ".json") for name in comparison.FILES]
    for path, args in zip(paths, comparison.load(paths, comparison_file), strict=True):
        if path == source:
            chapter(source, output, *args)
            break
    else:
        raise ValueError("Unknown benchmark")
