"""Validate, export and render bilingual MacArena (49) evaluation studies."""

import argparse
import json
from collections import Counter
from html import escape as esc
from pathlib import Path

from .macarena import (
    EDITION,
    FAMILIES,
    REVISION,
    SOURCE,
    check_product_meta,
    check_trial,
    inventory,
    overrides,
    pending,
)


def read(data):
    """Validate a complete 49-task MacArena study JSON and return normalized rows."""
    required = {
        "edition",
        "source",
        "revision",
        "model",
        "reasoning_effort",
        "max_turns",
        "timeout_s",
        "products",
        "rows",
    }
    if not isinstance(data, dict) or set(data) != required:
        raise ValueError("Unexpected MacArena study fields")
    if (
        data["edition"] != EDITION
        or data["source"] != SOURCE
        or data["revision"] != REVISION
        or not isinstance(data["model"], str)
        or not data["model"].strip()
        or not isinstance(data["reasoning_effort"], str)
        or not data["reasoning_effort"].strip()
        or type(data["max_turns"]) is not int
        or data["max_turns"] <= 0
        or type(data["timeout_s"]) is not int
        or data["timeout_s"] <= 0
    ):
        raise ValueError("Invalid MacArena study header")
    prods = data["products"]
    if not isinstance(prods, dict) or not prods:
        raise ValueError("Missing MacArena products")
    for pid, meta in prods.items():
        check_product_meta(pid, meta)

    expected = inventory()
    raw_rows = data["rows"]
    if not isinstance(raw_rows, list) or len(raw_rows) != len(expected):
        raise ValueError("Expected the complete 49-task MacArena inventory")

    ov = overrides()
    prod_keys = list(prods)
    seen_traces = set()
    rows = []
    for item, row in zip(expected, raw_rows, strict=True):
        if (
            not isinstance(row, dict)
            or set(row) != {"id", "category", "task_sha256", "prompt", "runs"}
            or row["id"] != item["id"]
            or row["category"] != item["category"]
            or row["task_sha256"] != item["sha256"]
            or not isinstance(row["prompt"], str)
            or not row["prompt"].strip()
        ):
            raise ValueError(f"Mismatched MacArena task row for {item['id']}")
        runs = row["runs"]
        if not isinstance(runs, dict) or list(runs) != prod_keys:
            raise ValueError(f"Mismatched product runs on {item['id']}")
        for trial in runs.values():
            check_trial(trial, max_turns=data["max_turns"], timeout_s=data["timeout_s"])
            if trial["trace"] in seen_traces:
                raise ValueError(f"Reused trial evidence digest: {trial['trace']}")
            seen_traces.add(trial["trace"])
        rows.append(
            dict(
                id=item["id"],
                arm=item["category"],
                label=item["label"],
                url=item["url"],
                task_sha256=item["sha256"],
                prompt=row["prompt"],
                override=ov.get(item["id"]),
                products={pid: prods[pid]["name"] for pid in prod_keys},
                meta=prods,
                study_meta=dict(
                    model=data["model"],
                    reasoning_effort=data["reasoning_effort"],
                    max_turns=data["max_turns"],
                    timeout_s=data["timeout_s"],
                ),
                runs=runs,
            )
        )
    return rows


def products(rows):
    return list(rows[0]["products"])


def product_names(rows):
    return rows[0]["products"]


def export(
    directory,
    *,
    model="deepseek-v4.1-flash-1214",
    reasoning_effort="high",
    max_turns=60,
    timeout_s=1800,
):
    """Assemble and validate a complete MacArena cohort from a live run directory."""
    root = Path(directory)
    plan_data = json.loads((root / "plan.json").read_bytes())
    meta_file = root / "products.json"
    if not meta_file.is_file():
        raise ValueError("Missing products.json metadata in run directory")
    prods = json.loads(meta_file.read_bytes())
    if list(prods) != plan_data.get("products"):
        raise ValueError("products.json keys differ from plan.json products")
    for pid, meta in prods.items():
        check_product_meta(pid, meta)
    runs_root = root / "runs"
    for pid in prods:
        if pending(plan_data, runs_root, pid, max_turns=max_turns, timeout_s=timeout_s):
            raise ValueError(f"Incomplete MacArena cohort for {pid}")

    study_rows = []
    for trial_spec in plan_data["trials"]:
        uid = trial_spec["id"]
        runs_entry = {}
        for pid in prods:
            saved = json.loads((runs_root / pid / uid / "result.json").read_bytes())
            runs_entry[pid] = saved["trial"]
        study_rows.append(
            dict(
                id=uid,
                category=trial_spec["category"],
                task_sha256=trial_spec["sha256"],
                prompt=trial_spec["prompt"],
                runs=runs_entry,
            )
        )
    payload = dict(
        edition=EDITION,
        source=SOURCE,
        revision=REVISION,
        model=model,
        reasoning_effort=reasoning_effort,
        max_turns=max_turns,
        timeout_s=timeout_s,
        products=prods,
        rows=study_rows,
    )
    read(payload)
    return payload


def _rate(passed, total):
    return f"{passed}/{total} ({passed / total:.1%})"


def _std_cost_usd(trial):
    uncached = trial["input_tokens"] - trial["cache_read_tokens"]
    return (
        uncached * 0.30 + trial["cache_read_tokens"] * 0.006 + trial["output_tokens"] * 1.20
    ) / 1_000_000


def _task_explorer(rows, t):
    from harness.reporting import explorer

    from .paired import case_link

    names = product_names(rows)
    baseline = next(iter(names))
    labels = explorer.Labels(
        t("Compare the same 49 tasks", "逐题比较全部 49 道任务"),
        t(
            "Select a score to inspect every harness on that task. The default shows disagreements.",
            "点击得分查看四套系统在该题上的完整指标，默认展示结果存在差异的题目。",
        ),
        t("Task", "任务"),
        t("Baseline", "基准"),
        t("Compare", "对比"),
        t("Outcome", "结果"),
        t("All", "全部"),
        dict(
            zip(
                explorer.RELATIONS,
                [
                    t("Different", "结果不同"),
                    t("Baseline only", "仅基准通过"),
                    t("Comparison only", "仅对比方通过"),
                    t("Both", "双方通过"),
                    t("Neither", "均未通过"),
                ],
                strict=True,
            )
        ),
    )
    modes = [(key, t(*pair)) for key, pair in FAMILIES.items()]
    tasks = []
    for r in rows:
        cat_label = t(*FAMILIES[r["arm"]])
        outcomes = {
            pid: explorer.Outcome(
                "pass" if run["score"] == 1 else "fail",
                str(run["score"]),
                case_link(r),
            )
            for pid, run in r["runs"].items()
        }
        tasks.append(
            explorer.Task(
                f'<a href="{case_link(r)}">{esc(r["label"])}</a> · {esc(cat_label)}',
                outcomes,
                {"arm": r["arm"]},
                r["label"],
            )
        )
    return explorer.same_task_explorer(
        "macarena-pairs",
        [explorer.Participant(pid, label) for pid, label in names.items()],
        tasks,
        baseline=baseline,
        labels=labels,
        filters=[explorer.Filter("arm", t("Category", "类别"), [("", labels.any), *modes])],
    )


def detail(r, t):
    from .paired import table

    names = r["products"]
    cat = t(*FAMILIES[r["arm"]])
    rows = []
    for pid, name in names.items():
        run = r["runs"][pid]
        up = "—" if run["upstream_score"] is None else str(run["upstream_score"])
        rows.append(
            [
                esc(name),
                t("Pass", "通过") if run["score"] == 1 else t("Miss", "未通过"),
                up,
                run["turns"],
                run["actions"],
                f"{run['elapsed_ms'] / 1000:.1f} s",
                run["status"],
                f"${_std_cost_usd(run):.4f}",
            ]
        )
    notes = (
        "<h2>"
        + t("Evidence digests (SHA-256)", "单题证据摘要（SHA-256）")
        + "</h2>"
        + table(
            [
                t("System", "系统"),
                t("Input tokens", "输入 Token"),
                t("Cached tokens", "缓存命中 Token"),
                t("Output tokens", "输出 Token"),
                "Trace SHA-256",
            ],
            [
                [
                    esc(name),
                    f"{r['runs'][pid]['input_tokens']:,}",
                    f"{r['runs'][pid]['cache_read_tokens']:,}",
                    f"{r['runs'][pid]['output_tokens']:,}",
                    f"<code>{r['runs'][pid]['trace']}</code>",
                ]
                for pid, name in names.items()
            ],
        )
    )
    if ov := r["override"]:
        notes = (
            "<p><strong>"
            + t("Reviewed setup / grader override", "已复核初始化 / 评分修正")
            + f" ({esc(ov['override_type'])})</strong> · {esc(ov['upstream_bug'])}</p>"
            + notes
        )
    return dict(
        lead=(
            f'<a href="tasks.html">← {t("All tasks", "全部任务")}</a>'
            f"<h1>{esc(r['label'])}</h1>"
            f'<p><a href="{r["url"]}">{r["id"]}</a> · {esc(cat)} · '
            f"Task SHA-256 <code>{r['task_sha256']}</code></p>"
            f"<p>{esc(r['prompt'])}</p>"
        ),
        comparison=table(
            [
                t("System", "系统"),
                t("Result", "结果"),
                t("Upstream", "原脚本"),
                t("Turns", "回合"),
                t("Actions", "桌面调用"),
                t("Duration", "耗时"),
                t("End state", "结束状态"),
                t("List cost", "标准费用"),
            ],
            rows,
        ),
        notes=notes,
    )


def sections(rows, t, digest):
    from harness.reporting import charts

    from .paired import case_link, table

    names = product_names(rows)
    pids = list(names)
    total = len(rows)
    sm = rows[0]["study_meta"]
    meta = rows[0]["meta"]

    def heading(en, zh):
        return f"<h1>{t(en, zh)}</h1>"

    def link(r):
        return f'<a href="{case_link(r)}">{esc(r["label"])}</a>'

    overall_bars = charts.ranked_bars(
        [
            charts.Bar.rate(names[pid], sum(r["runs"][pid]["score"] for r in rows), total, "tasks.html")
            for pid in pids
        ],
        title=t("Full credit across 49 native macOS tasks", "49 道 macOS 原生任务满分通过率"),
        caption=f"{sm['model']} ({sm['reasoning_effort']}) · ≤{sm['max_turns']} " + t("turns", "回合"),
    )
    groups = [
        (key, t(*pair), [r for r in rows if r["arm"] == key]) for key, pair in FAMILIES.items()
    ]
    summary_rows = []
    for pid in pids:
        passed = sum(r["runs"][pid]["score"] for r in rows)
        up_passed = sum(1 for r in rows if r["runs"][pid]["upstream_score"] == 1)
        turns = sum(r["runs"][pid]["turns"] for r in rows) / total
        secs = sum(r["runs"][pid]["elapsed_ms"] for r in rows) / 1000 / total
        cost = sum(_std_cost_usd(r["runs"][pid]) for r in rows) / total
        summary_rows.append(
            [
                esc(names[pid]),
                _rate(passed, total),
                f"{up_passed}/{total}",
                f"{turns:.1f}",
                f"{secs:.1f} s",
                f"${cost:.4f}",
            ]
        )

    disclosure = (
        "<p>"
        + t(
            "All four computer-use harnesses ran with the same model "
            f"({sm['model']}, reasoning_effort={sm['reasoning_effort']}), up to {sm['max_turns']} "
            "turns and 1,800 seconds per task on fresh 1920 × 1200 macOS Sequoia UTM clones. "
            "Each harness used its native macOS Accessibility and GUI action tools, so scores are "
            "not directly comparable to the 15-step screenshot-only baseline in the MacArena paper. "
            "Lexmount develops Lexmount CUA and Glide and maintains LiveStage.",
            f"四套桌面智能体框架均锁定同一底座模型（{sm['model']}，reasoning_effort={sm['reasoning_effort']}）、"
            f"单题最多 {sm['max_turns']} 回合与 1,800 秒时限，每题运行在全新克隆的 1920 × 1200 macOS Sequoia "
            "UTM 虚拟机中。各系统均启用原生 macOS 辅助功能树与键鼠工具，因此不与 MacArena 原论文 15 步纯截图"
            "协议直接横向比较。Lexmount 开发 Lexmount CUA 与 Glide，也维护 LiveStage。",
        )
        + "</p>"
    )
    cat_table = table(
        [t("Category", "任务类别"), t("Tasks", "题数"), *[esc(names[p]) for p in pids]],
        [
            [
                f'<a href="data.html#{key}">{esc(label)}</a>',
                len(items),
                *[_rate(sum(r["runs"][p]["score"] for r in items), len(items)) for p in pids],
            ]
            for key, label, items in groups
        ]
        + [
            [
                t("Total", "合计"),
                total,
                *[_rate(sum(r["runs"][p]["score"] for r in rows), total) for p in pids],
            ]
        ],
    )

    yield {
        "lead": (
            "<small>LiveStage　/　MACARENA　/　49 TASKS</small>"
            + heading(
                "Four computer-use harnesses on 49 MacArena tasks",
                "四套桌面智能体框架的 MacArena 49 题实测对比",
            )
            + table(
                [
                    t("System", "系统"),
                    t("Pass rate", "通过率"),
                    t("Unmodified grader", "原评分脚本"),
                    t("Mean turns", "平均回合"),
                    t("Mean time", "平均耗时"),
                    t("Mean list cost", "单题标准成本"),
                ],
                summary_rows,
            )
        ),
        "core-comparison": charts.charts(overall_bars) + cat_table,
        "summary": disclosure,
        "findings": "",
    }

    yield {
        "lead": heading("Task explorer", "逐题对比"),
        "inventory": _task_explorer(rows, t),
    }

    budgets = (15, 30, 45, 60)
    curve_rows = [
        [
            f"≤ {cap} " + t("turns", "回合"),
            *[
                _rate(
                    sum(
                        1
                        for r in rows
                        if r["runs"][p]["score"] == 1 and r["runs"][p]["turns"] <= cap
                    ),
                    total,
                )
                for p in pids
            ],
        ]
        for cap in budgets
    ]
    yield {
        "lead": heading("Where the harnesses diverged", "不同框架的分差来源"),
        "summary": (
            "<h2>"
            + t("Pass rate by turn budget", "不同回合上限下的通过率")
            + "</h2>"
            + table([t("Turn cap", "回合上限"), *[esc(names[p]) for p in pids]], curve_rows)
        ),
        "findings": (
            "<p>"
            + t(
                "Lexmount CUA combines structured macOS Accessibility grounding, bounded image "
                "inspection and pre-delivery state verification, passing all 14 productivity tasks "
                "and all 8 system-interface tasks. openJiuwen's Rust and Swift driver passed all 9 "
                "advanced tasks at lower median latency, while losing points on multi-step Finder "
                "and Automator workflows without post-action state verification. deepseek-harness "
                "triggers recursive Accessibility tree walks that stall on complex document views. "
                "NVIDIA NOCA's PyObjC controller hits 10-second WebKit Accessibility IPC timeouts "
                "whenever Safari is open in the guest template.",
                "Lexmount CUA 结合原生 macOS 辅助功能定位、局部高清截图裁剪与交付前成品状态复核，在 14 道生产力"
                "任务和 8 道系统界面任务上全部满分通过。openJiuwen 的 Rust+Swift 驱动在 9 道高级应用题上全部通过且"
                "中位耗时更短，但在缺少交付复核的跨步访达与自动操作题上失分。deepseek-harness 在复杂文档视图中"
                "存在全树递归遍历耗时过长问题；NVIDIA NOCA 的 PyObjC 控制器在客机预开 Safari 时触发 WebKit "
                "辅助功能 10 秒 IPC 阻塞。",
            )
            + "</p>"
        ),
        "notes": disclosure,
    }

    yield {
        "lead": heading("MacArena task inventory", "MacArena 49 题完整题库"),
        "definition": (
            f'<p><a href="{SOURCE}">MacPaw/MacArena @ {REVISION[:7]}</a> (MIT) · '
            + t(
                "1 = full credit, 0 = miss. Select any task to inspect its instruction, per-system metrics and trace SHA-256.",
                "1 表示满分通过，0 表示未通过。点击任意题目可查看英文原题、四套系统逐项指标及证据 SHA-256。",
            )
            + "</p>"
        ),
        "inventory": "".join(
            f'<h2 id="{key}">{esc(label)} · {len(items)}</h2>'
            + table(
                [t("Task", "任务"), *[esc(names[p]) for p in pids]],
                [[link(r), *[r["runs"][p]["score"] for p in pids]] for r in items],
            )
            for key, label, items in groups
        ),
    }

    proto_rows = [
        [
            esc(meta[p]["name"]),
            f"<code>{meta[p]['revision'][:12]}</code>",
            (
                f'<a href="{esc(meta[p]["repository"])}">{esc(meta[p]["repository"].removeprefix("https://github.com/"))}</a>'
                if meta[p].get("repository")
                else t("Private repository (Lexmount)", "内部仓库（Lexmount）")
            ),
        ]
        for p in pids
    ]
    yield {
        "lead": heading("Controlled evaluation protocol", "受控评测方法与版本"),
        "protocol": table(
            [t("System", "系统"), t("Pinned commit", "固定提交"), t("Source", "源码仓库")],
            proto_rows,
        ),
        "notes": (
            "<p>"
            + t(
                f"Every trial boots a fresh APFS clone of the official MacArena Sequoia VM "
                f"(1920 × 1200, clipboard sharing disabled), runs official setup via guest port 5000, "
                f"routes all model calls to {sm['model']} ({sm['reasoning_effort']}) with a "
                f"{sm['max_turns']}-turn and {sm['timeout_s']}-second cap, and runs the grader "
                "inside the guest before destroying the clone.",
                f"每道题均从已关机的官方 MacArena Sequoia 模板克隆独立 APFS 虚拟机副本（1920 × 1200，关闭剪贴板"
                f"共享），经客机 5000 端口完成初始化后，将模型请求统一路由至 {sm['model']}（{sm['reasoning_effort']}），"
                f"限制最多 {sm['max_turns']} 回合与 {sm['timeout_s']} 秒，结束后在客机内执行判分并销毁克隆体。",
            )
            + "</p>"
            + disclosure
        ),
    }

    adj_rows = []
    for r in rows:
        if not r["override"]:
            continue
        for p in pids:
            up = r["runs"][p]["upstream_score"]
            sc = r["runs"][p]["score"]
            if up != sc:
                adj_rows.append(
                    [
                        link(r),
                        esc(names[p]),
                        "SyntaxError" if up is None else str(up),
                        str(sc),
                        esc(r["override"]["override_type"]),
                    ]
                )
    statuses = {p: Counter(r["runs"][p]["status"] for r in rows) for p in pids}
    all_st = sorted(set().union(*statuses.values()))
    status_table = table(
        [t("Exit status", "结束状态"), *[esc(names[p]) for p in pids]],
        [[st, *[statuses[p][st] for p in pids]] for st in all_st],
    )
    yield {
        "summary": (
            heading("Scoring audit and reviewed overrides", "评分核查与上游脚本缺陷修正")
            + "<p>"
            + t(
                "Five upstream MacArena tasks contain confirmed setup or grader bugs "
                "(a single-line Python SyntaxError in 450f6f33, an Obsidian plugin path typo in "
                "5649b5ef, a pre_command deleting its uploaded PDF in 7b655b3b, copy-pasted image "
                "paths from another task in 881123b1, and ~/Documents vs ~/Desktop in d2b53cf2). "
                "Every trial preserves both the unmodified upstream result and the verified score.",
                "上游 MacArena 49 题中有 5 道存在确证的初始化或评分脚本缺陷（450f6f33 单行 Python 语法错误、"
                "5649b5ef Obsidian 插件目录层级写错、7b655b3b 初始化误删刚上传的 PDF、881123b1 误粘贴另一题的"
                "图片路径、d2b53cf2 检查了文稿而非桌面路径）。每条记录同时保留原脚本结果与修正后得分。",
            )
            + "</p>"
            + status_table
        ),
        "notes": table(
            [
                t("Task", "任务"),
                t("System", "系统"),
                t("Unmodified", "原脚本"),
                t("Verified", "修正后"),
                t("Override", "修正类型"),
            ],
            adj_rows,
        ),
    }

    yield {
        "commands": (
            heading("Reproduce offline or run live", "离线复算与实机复现")
            + "<pre>livestage snapshot paired.json\n"
            "livestage report paired.json report\n"
            "livestage macarena-plan /path/to/MacArena\n"
            "python -I scripts/macarena/run.py /path/to/MacArena /path/to/work /path/to/out "
            "--product openjiuwen --adapter-cmd /path/to/adapter</pre>"
        ),
        "notes": (
            f'<p><a href="paired.json">paired.json</a> · SHA-256 <code>{digest}</code> · '
            '<a href="https://github.com/lexmount/livestage/tree/main/scripts/macarena">'
            + t("MacArena runner guide", "MacArena 复现指南")
            + "</a></p>"
        ),
    }

    yield {
        "history": (
            heading("Edition macarena-1", "版本 macarena-1")
            + "<p>"
            + t(
                f"Initial 49-task native macOS comparison across four harnesses on MacPaw/MacArena "
                f"commit {REVISION[:7]} with {sm['model']}.",
                f"基于 MacPaw/MacArena 提交 {REVISION[:7]} 与 {sm['model']} 的首版 49 题四框架受控评测。",
            )
            + "</p>"
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Completed MacArena run directory")
    parser.add_argument("--model", default="deepseek-v4.1-flash-1214")
    parser.add_argument("--reasoning-effort", default="high")
    parser.add_argument("--max-turns", type=int, default=60)
    parser.add_argument("--timeout-s", type=int, default=1800)
    args = parser.parse_args()
    try:
        payload = export(
            args.directory,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            max_turns=args.max_turns,
            timeout_s=args.timeout_s,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
