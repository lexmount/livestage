"""Verify the pinned 49-task MacArena inventory and per-trial evidence."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

EDITION = "macarena-1"
REVISION = "dcdc7d366da12641578ab90f085d69db91651c58"
SOURCE = f"https://github.com/MacPaw/MacArena/tree/{REVISION}/evaluation_examples/macarena"
BLOB = f"https://github.com/MacPaw/MacArena/blob/{REVISION}/"
FAMILIES = {
    "productivity": ("Productivity", "生产力"),
    "system_apps": ("Apps", "系统应用"),
    "advanced_apps": ("Advanced", "高级应用"),
    "system_and_interface": ("System", "系统与界面"),
    "file_management": ("Files", "文件管理"),
}
LABELS = {
    "lexmount-cua": "Lexmount CUA",
    "openjiuwen": "openJiuwen",
    "deepseek-harness": "deepseek-harness",
    "nvidia-noca": "NVIDIA NOCA",
}
STOPS = {"completed", "failed", "max_turns", "timeout", "stopped"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_PRODUCT_ID = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def inventory():
    """Return the frozen 49-task MacArena manifest from macarena.tsv."""
    raw = Path(__file__).with_name("macarena.tsv").read_text(encoding="utf-8")
    items = []
    seen = set()
    for line in raw.splitlines():
        cols = line.split("\t", 3)
        if len(cols) != 4:
            raise ValueError(f"Invalid macarena.tsv row: {line}")
        path, sha, label, raw_prompt = cols
        try:
            prompt = json.loads(raw_prompt)
        except ValueError as exc:
            raise ValueError(f"Invalid prompt encoding in macarena.tsv: {path}") from exc
        parts = path.split("/")
        if (
            len(parts) != 4
            or parts[:2] != ["evaluation_examples", "macarena"]
            or parts[2] not in FAMILIES
            or not parts[3].endswith(".json")
            or not _HEX64.fullmatch(sha)
            or not isinstance(prompt, str)
            or not prompt.strip()
        ):
            raise ValueError(f"Invalid macarena.tsv row: {line}")
        uid = parts[3][:-5]
        if uid in seen:
            raise ValueError(f"Duplicate MacArena task: {uid}")
        seen.add(uid)
        items.append(
            dict(
                id=uid,
                category=parts[2],
                path=path,
                sha256=sha,
                label=label,
                prompt=prompt,
                url=BLOB + path,
            )
        )
    if len(items) != 49:
        raise ValueError(f"Expected 49 MacArena tasks, found {len(items)}")
    return items


EXPECTED_OVERRIDE_IDS = frozenset(
    {
        "d2b53cf2-aa18-44aa-a8d5-84194a7791d0",
        "7b655b3b-5c21-41cb-a7ba-52cfe076e92f",
        "5649b5ef-5592-4c35-bed0-631809292b61",
        "881123b1-c858-4eef-96bf-0fa6c2394b83",
        "450f6f33-bf2c-43bf-a349-4363e9b75740",
    }
)
OVERRIDE_TYPES = {
    "evaluator_only": frozenset({"category", "override_type", "upstream_bug", "evaluator"}),
    "setup_only": frozenset({"category", "override_type", "upstream_bug", "pre_command"}),
    "setup_and_evaluator": frozenset(
        {"category", "override_type", "upstream_bug", "pre_command", "evaluator"}
    ),
}


def validate_overrides(data, *, inventory_items=None):
    """Validate that `data` matches the exact reviewed 5-task override set and schema."""
    inv_by_id = {item["id"]: item for item in (inventory_items or inventory())}
    if not isinstance(data, dict) or set(data) != EXPECTED_OVERRIDE_IDS:
        raise ValueError("Unexpected MacArena override set")
    for uid, entry in data.items():
        pinned = inv_by_id.get(uid)
        if pinned is None or not isinstance(entry, dict):
            raise ValueError(f"Invalid MacArena override entry for {uid}")
        ov_type = entry.get("override_type")
        expected_keys = OVERRIDE_TYPES.get(ov_type)
        if expected_keys is None or set(entry) != expected_keys:
            raise ValueError(f"Unexpected fields or override_type for {uid}")
        if entry.get("category") != pinned["category"]:
            raise ValueError(f"Override category mismatch for {uid}")
        bug = entry.get("upstream_bug")
        if not isinstance(bug, str) or not bug.strip():
            raise ValueError(f"Missing upstream_bug rationale for {uid}")
        if "pre_command" in expected_keys:
            pre_cmd = entry.get("pre_command")
            if not isinstance(pre_cmd, str) or not pre_cmd.strip():
                raise ValueError(f"Invalid override pre_command for {uid}")
        if "evaluator" in expected_keys:
            ev = entry.get("evaluator")
            if not isinstance(ev, list) or not ev:
                raise ValueError(f"Invalid override evaluator list for {uid}")
            for spec in ev:
                if (
                    not isinstance(spec, list)
                    or len(spec) != 2
                    or not isinstance(spec[0], str)
                    or not spec[0].strip()
                    or type(spec[1]) is not int
                    or spec[1] <= 0
                ):
                    raise ValueError(f"Malformed override evaluator clause for {uid}")
    return data


def overrides():
    """Return the five reviewed setup and grader defect overrides for MacArena."""
    path = Path(__file__).with_name("macarena_overrides.json")
    return validate_overrides(json.loads(path.read_bytes()))


def check_checkout(root):
    """Verify a clean MacPaw/MacArena checkout at the pinned revision and all 49 task files."""
    root = Path(root)

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    if git("rev-parse", "HEAD") != REVISION or git("status", "--porcelain", "-uno"):
        raise ValueError(f"Expected clean tracked files at {REVISION} in {root}")
    manifest_path = root / "evaluation_examples/machine_0_test.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Missing evaluation_examples/machine_0_test.json")
    listed = json.loads(manifest_path.read_bytes())
    if not isinstance(listed, dict):
        raise ValueError("Invalid MacArena task manifest")
    declared = set()
    for domain, ids in listed.items():
        if not isinstance(domain, str):
            raise ValueError("Invalid MacArena task manifest")
        if not domain.startswith("macarena/"):
            continue
        if not isinstance(ids, list) or not all(isinstance(uid, str) for uid in ids):
            raise ValueError("Invalid MacArena task manifest")
        declared.update((domain.split("/", 1)[1], uid) for uid in ids)
    expected = inventory()
    if declared != {(item["category"], item["id"]) for item in expected}:
        raise ValueError("MacArena task list differs from pinned inventory")
    prompts = {}
    for item in expected:
        file = root / item["path"]
        if file.is_symlink() or not file.is_file():
            raise ValueError(f"Not a regular task file: {item['path']}")
        raw = file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError(f"Task digest mismatch: {item['path']}")
        spec = json.loads(raw)
        if not isinstance(spec, dict) or not isinstance(spec.get("instruction"), str):
            raise ValueError(f"Malformed task definition: {item['path']}")
        prompt_text = spec["instruction"].strip()
        if spec.get("id") != item["id"] or not prompt_text:
            raise ValueError(f"Malformed task definition: {item['path']}")
        if prompt_text != item["prompt"]:
            raise ValueError(f"Task prompt mismatch: {item['path']}")
        prompts[item["id"]] = prompt_text
    return prompts


def check_product_id(product):
    if not isinstance(product, str) or not _PRODUCT_ID.fullmatch(product):
        raise ValueError(f"Invalid product identifier: {product!r}")


def check_product_meta(product, meta):
    check_product_id(product)
    if not isinstance(meta, dict):
        raise ValueError(f"Invalid product metadata for {product}")
    allowed = {"name", "revision", "repository"}
    if not {"name", "revision"}.issubset(meta) or not set(meta).issubset(allowed):
        raise ValueError(f"Unexpected product metadata fields for {product}")
    if not isinstance(meta["name"], str) or not meta["name"].strip():
        raise ValueError(f"Missing product name for {product}")
    if not isinstance(meta["revision"], str) or not _HEX40.fullmatch(meta["revision"]):
        raise ValueError(f"Expected a 40-character commit SHA for {product}")
    repo = meta.get("repository")
    if repo is not None and (not isinstance(repo, str) or not repo.startswith("https://")):
        raise ValueError(f"Expected an HTTPS repository URL for {product}")


def check_profile(profile):
    keys = {"model", "reasoning_effort", "max_turns", "timeout_s"}
    if not isinstance(profile, dict) or set(profile) != keys:
        raise ValueError("Invalid MacArena execution profile")
    if (
        not isinstance(profile["model"], str)
        or not profile["model"].strip()
        or not isinstance(profile["reasoning_effort"], str)
        or not profile["reasoning_effort"].strip()
        or type(profile["max_turns"]) is not int
        or profile["max_turns"] <= 0
        or type(profile["timeout_s"]) is not int
        or profile["timeout_s"] <= 0
    ):
        raise ValueError("Invalid MacArena execution profile values")
    return profile


def check_trial(record, *, max_turns=60, timeout_s=1800):
    keys = {
        "score",
        "upstream_score",
        "status",
        "turns",
        "actions",
        "elapsed_ms",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
        "trace",
    }
    if not isinstance(record, dict) or set(record) != keys:
        raise ValueError("Unexpected MacArena trial fields")
    if type(record["score"]) is not int or record["score"] not in (0, 1):
        raise ValueError("Score must be 0 or 1")
    up = record["upstream_score"]
    if up is not None and (type(up) is not int or up not in (0, 1)):
        raise ValueError("Upstream score must be 0, 1 or null")
    if not isinstance(record["status"], str) or record["status"] not in STOPS:
        raise ValueError(f"Unknown terminal status: {record['status']!r}")
    for field in (
        "turns",
        "actions",
        "elapsed_ms",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
    ):
        if type(record[field]) is not int or record[field] < 0:
            raise ValueError(f"Invalid integer field: {field}")
    if record["elapsed_ms"] <= 0:
        raise ValueError("Elapsed duration out of range")
    over_turns = record["turns"] > max_turns
    over_time = record["elapsed_ms"] > timeout_s * 1000
    if record["status"] == "timeout" or over_time:
        if (
            record["status"] != "timeout"
            or record["score"] != 0
            or record["upstream_score"] != 0
        ):
            raise ValueError("Timed-out trial cannot claim completion or task credit")
    if over_turns and (
        record["score"] != 0
        or record["upstream_score"] != 0
        or record["status"] not in ("max_turns", "failed", "timeout")
    ):
        raise ValueError("Over-turn-budget trial cannot claim completion or task credit")
    if record["status"] in ("failed", "stopped", "timeout") and (
        record["score"] != 0 or record["upstream_score"] != 0
    ):
        raise ValueError("Failed, stopped, or timed-out trial cannot claim task credit")
    if (
        record["status"] == "max_turns"
        and record["turns"] < max_turns
        and (record["score"] != 0 or record["upstream_score"] not in (0, None))
    ):
        raise ValueError("Turn-capped trial below max_turns cannot claim task credit")
    if record["cache_read_tokens"] > record["input_tokens"]:
        raise ValueError("Cached tokens cannot exceed input tokens")
    if not isinstance(record["trace"], str) or not _HEX64.fullmatch(record["trace"]):
        raise ValueError("Missing 64-character SHA-256 trace digest")


def reconcile_agent_evidence(
    agent_data,
    trial,
    *,
    product=None,
    task_id=None,
    trial_token=None,
    start_screenshot_sha256=None,
    final_screenshot_sha256=None,
    max_turns=60,
    timeout_s=1800,
):
    """Reconcile authenticated agent_result.json fields and trial identity with recorded trial."""
    if not isinstance(agent_data, dict):
        raise ValueError("Agent evidence must be a JSON object")
    if product is not None and agent_data.get("product") != product:
        raise ValueError("Agent evidence product identity mismatch")
    if task_id is not None and agent_data.get("task_id") != task_id:
        raise ValueError("Agent evidence task_id binding mismatch")
    rec_tok = agent_data.get("trial_token")
    if trial_token is not None and (
        not isinstance(rec_tok, str) or not rec_tok.strip() or rec_tok != trial_token
    ):
        raise ValueError("Agent evidence trial_token binding mismatch")
    if start_screenshot_sha256 is not None:
        rec_start = agent_data.get("start_screenshot_sha256")
        if (
            not isinstance(rec_start, str)
            or not _HEX64.fullmatch(rec_start)
            or rec_start != start_screenshot_sha256
        ):
            raise ValueError("Agent evidence start_screenshot_sha256 mismatch")
    if final_screenshot_sha256 is not None:
        rec_final = agent_data.get("final_screenshot_sha256")
        if (
            not isinstance(rec_final, str)
            or not _HEX64.fullmatch(rec_final)
            or rec_final != final_screenshot_sha256
        ):
            raise ValueError("Agent evidence final_screenshot_sha256 mismatch")
    for field in (
        "turns",
        "actions",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
    ):
        raw_val = agent_data.get(field)
        if raw_val is None:
            expected_val = 0
        elif type(raw_val) is int and raw_val >= 0:
            expected_val = raw_val
        else:
            raise ValueError(f"Invalid {field} in agent evidence")
        if trial[field] != expected_val:
            raise ValueError(f"Trial {field} differs from agent evidence")
    rep_ms = agent_data.get("elapsed_ms")
    if rep_ms is not None:
        if type(rep_ms) is not int or rep_ms <= 0:
            raise ValueError("Invalid elapsed_ms in agent evidence")
        if trial["elapsed_ms"] < rep_ms:
            raise ValueError("Trial elapsed_ms is shorter than agent evidence")
    raw_status = agent_data.get("status")
    agent_status = "completed" if raw_status is None or raw_status == "" else raw_status
    if not isinstance(agent_status, str) or agent_status not in STOPS:
        raise ValueError(f"Invalid status in agent evidence: {agent_status!r}")
    timed_out_flag = agent_data.get("timed_out")
    if timed_out_flag is not None and not isinstance(timed_out_flag, bool):
        raise ValueError("Invalid timed_out flag in agent evidence")
    over_time = (
        agent_status == "timeout"
        or bool(timed_out_flag)
        or (rep_ms is not None and rep_ms > timeout_s * 1000)
        or trial["elapsed_ms"] > timeout_s * 1000
    )
    over_turns = trial["turns"] > max_turns
    if over_time:
        if (
            trial["status"] != "timeout"
            or trial["score"] != 0
            or trial["upstream_score"] != 0
        ):
            raise ValueError(
                "Agent evidence records a timeout or over-budget run; trial cannot claim credit"
            )
    elif over_turns:
        if (
            trial["status"] not in ("max_turns", "failed", "timeout")
            or trial["score"] != 0
            or trial["upstream_score"] != 0
        ):
            raise ValueError(
                "Agent evidence exceeds turn budget; trial cannot claim completion or credit"
            )
    elif trial["status"] != agent_status:
        raise ValueError("Trial status differs from agent evidence")
    if trial["status"] in ("failed", "stopped", "timeout") and (
        trial["score"] != 0 or trial["upstream_score"] != 0
    ):
        raise ValueError("Failed, stopped, or timed-out trial cannot claim task credit")
    if (
        trial["status"] == "max_turns"
        and trial["turns"] < max_turns
        and (trial["score"] != 0 or trial["upstream_score"] not in (0, None))
    ):
        raise ValueError("Turn-capped trial below max_turns cannot claim task credit")


LEX_PLANNER = "lex-openai/gpt-6.1-terra"
LEX_DECIDER = "lex-openai/gpt-6-luna"
LEX_EFFORT = "provider-default"


def lex_route(path):
    return {"/v1/responses": LEX_PLANNER, "/v1/decisions": LEX_DECIDER}.get(path)


INFERENCE_ENDPOINTS = ("/chat/completions", "/responses", "/messages")


def classify_inference_endpoint(path, *, base_path=None):
    """Return canonical endpoint suffix if `path` is an allowed inference route, else None."""
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or "//" in path
        or "?" in path
        or "#" in path
        or "\\" in path
        or "\x00" in path
        or any(ch.isspace() for ch in path)
    ):
        return None
    segments = path.split("/")
    if "." in segments or ".." in segments:
        return None
    if base_path is not None:
        if not isinstance(base_path, str):
            return None
        clean_base = base_path.rstrip("/")
        if clean_base and not clean_base.startswith("/"):
            return None
        for ep in INFERENCE_ENDPOINTS:
            if clean_base.endswith(ep):
                return ep if path == clean_base else None
        if clean_base:
            allowed = {f"{clean_base}{ep}": ep for ep in INFERENCE_ENDPOINTS}
        else:
            allowed = {ep: ep for ep in INFERENCE_ENDPOINTS} | {
                f"/v1{ep}": ep for ep in INFERENCE_ENDPOINTS
            }
        return allowed.get(path)
    for ep in INFERENCE_ENDPOINTS:
        if path == ep or path.endswith(ep):
            prefix = path[: -len(ep)]
            if prefix == "" or (prefix.startswith("/") and not prefix.endswith("/")):
                return ep
    return None


def reconcile_provider_evidence(
    provider_data,
    agent_data,
    trial,
    *,
    provider_sha256,
    product,
    task_id,
    trial_token,
    profile,
    require_proxy=False,
):
    """Verify recorded gateway inference requests match the trial and execution profile."""
    if not isinstance(agent_data, dict):
        raise ValueError("Agent evidence must be a JSON object")
    rec_sha = agent_data.get("provider_requests_sha256")
    if (
        not isinstance(rec_sha, str)
        or not _HEX64.fullmatch(rec_sha)
        or rec_sha != provider_sha256
    ):
        raise ValueError("Agent evidence provider_requests_sha256 mismatch")
    if not isinstance(provider_data, dict):
        raise ValueError("Provider request evidence must be a JSON object")
    if (
        provider_data.get("product") != product
        or provider_data.get("task_id") != task_id
        or provider_data.get("trial_token") != trial_token
    ):
        raise ValueError("Provider request evidence trial identity mismatch")
    exp_model = profile["model"]
    exp_effort = profile["reasoning_effort"]
    if (
        provider_data.get("expected_model") != exp_model
        or provider_data.get("expected_reasoning_effort") != exp_effort
    ):
        raise ValueError("Provider request evidence differs from execution profile")
    proxy_cfg = provider_data.get("proxy_configured")
    if not isinstance(proxy_cfg, bool):
        raise ValueError("Invalid proxy_configured flag in provider request evidence")
    if require_proxy and not proxy_cfg:
        raise ValueError(
            f"Controlled-study export requires gateway-verified provider proxy for {product} {task_id}"
        )
    prov_base_path = provider_data.get("base_path")
    if proxy_cfg and not isinstance(prov_base_path, str):
        raise ValueError("Missing or invalid base_path in provider request evidence")
    if not proxy_cfg and prov_base_path is not None:
        raise ValueError("Unproxied provider request evidence cannot set base_path")
    acc_count = provider_data.get("accepted_count")
    rej_count = provider_data.get("rejected_count")
    up_err_count = provider_data.get("upstream_error_count", 0)
    trunc_rej = provider_data.get("truncated_rejected_count", 0)
    unauth_count = provider_data.get("unauthenticated_count", 0)
    reqs = provider_data.get("requests")
    if (
        type(acc_count) is not int
        or acc_count < 0
        or type(rej_count) is not int
        or rej_count < 0
        or type(up_err_count) is not int
        or up_err_count < 0
        or type(trunc_rej) is not int
        or trunc_rej < 0
        or trunc_rej > rej_count
        or type(unauth_count) is not int
        or unauth_count < 0
        or (not proxy_cfg and (unauth_count > 0 or up_err_count > 0))
        or not isinstance(reqs, list)
        or len(reqs) != acc_count + (rej_count - trunc_rej) + up_err_count
    ):
        raise ValueError("Inconsistent request counts in provider request evidence")
    lex = product == "lex-freefall" and exp_model == LEX_PLANNER
    if lex and (exp_effort != LEX_EFFORT or not proxy_cfg or prov_base_path != "/v1"):
        raise ValueError("Wrong Lex-Freefall gateway profile")
    actual_acc = 0
    actual_rej = 0
    actual_up_err = 0
    for idx, entry in enumerate(reqs, start=1):
        if (
            not isinstance(entry, dict)
            or type(entry.get("seq")) is not int
            or entry.get("seq") != idx
            or not isinstance(entry.get("accepted"), bool)
            or not isinstance(entry.get("method"), str)
            or not isinstance(entry.get("path"), str)
            or not isinstance(entry.get("body_sha256"), str)
            or not _HEX64.fullmatch(entry["body_sha256"])
            or type(entry.get("status_code")) is not int
        ):
            raise ValueError("Malformed entry in provider request evidence")
        route_model = lex_route(entry["path"]) if lex else exp_model
        endpoint = (
            route_model
            if lex
            else classify_inference_endpoint(entry["path"], base_path=prov_base_path)
        )
        raw_violation = entry.get("violation")
        if raw_violation is not None and not isinstance(raw_violation, bool):
            raise ValueError("Invalid violation flag in provider request evidence")
        is_violation = (not entry["accepted"]) if raw_violation is None else raw_violation
        if entry["accepted"]:
            if is_violation:
                raise ValueError(
                    f"Accepted provider request {idx} cannot set violation=True"
                )
            actual_acc += 1
            if (
                entry["method"] != "POST"
                or entry.get("model") != route_model
                or entry.get("reasoning_effort") != exp_effort
            ):
                raise ValueError(
                    f"Provider request {idx} model or reasoning_effort violates profile"
                )
            if endpoint is None:
                raise ValueError(
                    f"Provider request {idx} path {entry['path']!r} is not an allowed inference endpoint"
                )
            if (
                entry["status_code"] != 200
                or entry.get("response_valid") is not True
                or not isinstance(entry.get("response_sha256"), str)
                or not _HEX64.fullmatch(entry["response_sha256"])
            ):
                raise ValueError(
                    f"Provider request {idx} lacks a verified HTTP 200 inference response"
                )
        elif is_violation:
            actual_rej += 1
            if entry.get("response_valid") is True:
                raise ValueError(
                    f"Rejected provider request {idx} cannot mark response_valid=True"
                )
        else:
            actual_up_err += 1
            if (
                entry["method"] != "POST"
                or entry.get("model") != route_model
                or entry.get("reasoning_effort") != exp_effort
                or endpoint is None
            ):
                raise ValueError(
                    f"Upstream-failed provider request {idx} violates execution profile or endpoint"
                )
            if entry.get("response_valid") is not False:
                raise ValueError(
                    f"Upstream-failed provider request {idx} must mark response_valid=False"
                )
    if (
        actual_acc != acc_count
        or actual_rej + trunc_rej != rej_count
        or actual_up_err != up_err_count
    ):
        raise ValueError("Provider request tally mismatch")
    if not proxy_cfg and (acc_count > 0 or len(reqs) > 0):
        raise ValueError("Unproxied trial cannot record gateway requests")
    has_profile_failure = rej_count > 0 or bool(agent_data.get("profile_violation"))
    if has_profile_failure:
        if (
            trial["status"] not in ("failed", "timeout")
            or trial["score"] != 0
            or trial["upstream_score"] != 0
        ):
            raise ValueError(
                f"Profile-violating trial cannot claim completion or credit for {product} {task_id}"
            )
    claims_credit_or_done = (
        trial["status"] == "completed"
        or trial["score"] > 0
        or (trial["upstream_score"] or 0) > 0
    )
    claims_turns_or_tokens = (
        trial["turns"] > 0
        or trial["input_tokens"] > 0
        or trial["output_tokens"] > 0
    )
    if proxy_cfg and acc_count == 0:
        if claims_credit_or_done:
            raise ValueError(
                f"Trial claims completion or credit without verified provider requests for {product} {task_id}"
            )
        if claims_turns_or_tokens and not has_profile_failure:
            raise ValueError(
                f"Trial claims model execution without verified provider requests for {product} {task_id}"
            )


def reconcile_grader_evidence(
    grader_data,
    agent_data,
    trial,
    *,
    grader_sha256,
    product,
    task_id,
    trial_token,
    task_sha256,
    max_turns=60,
    timeout_s=1800,
    require_proxy=False,
):
    """Reconcile trial score and upstream_score against authenticated root-channel grader evidence."""
    if not isinstance(agent_data, dict):
        raise ValueError("Agent evidence must be a JSON object")
    rec_sha = agent_data.get("grader_result_sha256")
    if (
        not isinstance(rec_sha, str)
        or not _HEX64.fullmatch(rec_sha)
        or rec_sha != grader_sha256
    ):
        raise ValueError("Agent evidence grader_result_sha256 mismatch")
    if not isinstance(grader_data, dict):
        raise ValueError("Grader evidence must be a JSON object")
    if (
        grader_data.get("product") != product
        or grader_data.get("task_id") != task_id
        or grader_data.get("trial_token") != trial_token
        or grader_data.get("task_sha256") != task_sha256
    ):
        raise ValueError("Grader evidence trial identity mismatch")
    graded = grader_data.get("graded")
    forced_zero = grader_data.get("forced_zero")
    has_eval_ov = grader_data.get("has_evaluator_override")
    if (
        not isinstance(graded, bool)
        or not isinstance(forced_zero, bool)
        or not isinstance(has_eval_ov, bool)
        or graded == forced_zero
    ):
        raise ValueError("Invalid grading state flags in grader evidence")
    ov_type = grader_data.get("override_type")
    if ov_type is not None and ov_type not in OVERRIDE_TYPES:
        raise ValueError(f"Invalid override_type in grader evidence: {ov_type!r}")
    if require_proxy:
        pinned_ov = overrides().get(task_id)
        exp_ov_type = pinned_ov.get("override_type") if pinned_ov else None
        exp_has_eval_ov = bool(pinned_ov and "evaluator" in pinned_ov)
        if ov_type != exp_ov_type or has_eval_ov != exp_has_eval_ov:
            raise ValueError(f"Grader override metadata mismatch for {product} {task_id}")

    must_force_zero = (
        trial["status"] in ("failed", "stopped", "timeout")
        or trial["turns"] > max_turns
        or trial["elapsed_ms"] > timeout_s * 1000
        or (trial["status"] == "max_turns" and trial["turns"] < max_turns)
        or bool(agent_data.get("profile_violation"))
    )
    raw_up = grader_data.get("raw_upstream_score")
    raw_ver = grader_data.get("raw_verified_score")
    if must_force_zero:
        if not forced_zero or graded or raw_up is not None or raw_ver is not None:
            raise ValueError(
                f"Forced-zero trial cannot record raw grader credit for {product} {task_id}"
            )
        exp_score = 0
        exp_up = 0
    else:
        if forced_zero or not graded:
            raise ValueError(
                f"Completed within-budget trial missing grader execution for {product} {task_id}"
            )
        if type(raw_ver) is not int or raw_ver not in (0, 1):
            raise ValueError("Invalid raw_verified_score in grader evidence")
        if has_eval_ov:
            if raw_up is not None and (type(raw_up) is not int or raw_up not in (0, 1)):
                raise ValueError("Invalid raw_upstream_score in grader evidence")
            exp_score = raw_ver
            exp_up = raw_up
        else:
            if type(raw_up) is not int or raw_up not in (0, 1) or raw_ver != raw_up:
                raise ValueError(
                    "Non-overridden trial raw_verified_score must match raw_upstream_score"
                )
            exp_score = raw_up
            exp_up = raw_up

    if grader_data.get("score") != exp_score or grader_data.get("upstream_score") != exp_up:
        raise ValueError(f"Inconsistent grader outcome fields for {product} {task_id}")
    if trial["score"] != exp_score or trial["upstream_score"] != exp_up:
        raise ValueError(
            f"Trial score differs from verified grader evidence for {product} {task_id}"
        )


def check_clean_vm_state(runs_root):
    """Fail closed on symlinked task folders or unresolved clone/cleanup markers under `runs_root`."""
    root = Path(runs_root)
    if root.is_symlink():
        raise ValueError(f"Invalid symlinked runs directory: {root}")
    if not root.exists():
        return
    canon_root = root.resolve()
    for marker_name in ("cleanup_failed.json", "clone_in_progress.json"):
        root_marker = root / marker_name
        if root_marker.exists() or root_marker.is_symlink():
            raise ValueError(
                "Unresolved disposable VM cleanup failure in runs root; "
                "verify orphaned UTM clone removal before resuming or exporting"
            )
    for prod_dir in sorted(root.iterdir()):
        if prod_dir.is_symlink():
            raise ValueError(f"Invalid symlinked product directory: {prod_dir}")
        if not prod_dir.is_dir():
            continue
        if prod_dir.resolve().parent != canon_root:
            raise ValueError(f"Product directory escapes runs root: {prod_dir}")
        canon_prod = prod_dir.resolve()
        for marker_name in ("cleanup_failed.json", "clone_in_progress.json"):
            prod_marker = prod_dir / marker_name
            if prod_marker.exists() or prod_marker.is_symlink():
                raise ValueError(
                    f"Unresolved disposable VM cleanup failure in {prod_dir.name}; "
                    "verify orphaned UTM clone removal before resuming or exporting"
                )
        for task_dir in sorted(prod_dir.iterdir()):
            if task_dir.is_symlink():
                raise ValueError(f"Invalid symlinked task directory: {task_dir}")
            if not task_dir.is_dir():
                continue
            if task_dir.resolve().parent != canon_prod:
                raise ValueError(f"Task directory escapes product folder: {task_dir}")
            for marker_name in ("cleanup_failed.json", "clone_in_progress.json"):
                marker = task_dir / marker_name
                if marker.exists() or marker.is_symlink():
                    raise ValueError(
                        f"Unresolved disposable VM cleanup failure for {prod_dir.name} {task_dir.name}; "
                        "verify orphaned UTM clone removal before resuming or exporting"
                    )


def plan(checkout, products=tuple(LABELS)):
    if not products:
        raise ValueError("At least one product is required")
    for product in products:
        check_product_id(product)
    if len(set(products)) != len(products):
        raise ValueError("Duplicate product in plan")
    prompts = check_checkout(checkout)
    items = inventory()
    ov = overrides()
    return dict(
        release=EDITION,
        revision=REVISION,
        source=SOURCE,
        tasks_verified=True,
        products=list(products),
        overrides=sorted(ov),
        trials=[
            dict(
                id=item["id"],
                category=item["category"],
                path=item["path"],
                sha256=item["sha256"],
                prompt=prompts[item["id"]],
                override=ov.get(item["id"], {}).get("override_type"),
            )
            for item in items
        ],
    )


def pending(
    plan_data,
    runs_root,
    product,
    ids=None,
    *,
    profile=None,
    product_meta=None,
    max_turns=60,
    timeout_s=1800,
    require_proxy=False,
):
    """Return missing or infra-interrupted task IDs while preserving completed failures."""
    check_product_id(product)
    if profile is not None:
        check_profile(profile)
        max_turns = profile["max_turns"]
        timeout_s = profile["timeout_s"]
    if product_meta is not None:
        check_product_meta(product, product_meta)
    if not isinstance(plan_data, dict):
        raise ValueError("Unverified MacArena plan")
    if (
        plan_data.get("release") != EDITION
        or plan_data.get("revision") != REVISION
        or plan_data.get("tasks_verified") is not True
    ):
        raise ValueError("Unverified MacArena plan")
    plan_products = plan_data.get("products")
    if not isinstance(plan_products, list) or product not in plan_products:
        raise ValueError(f"Product {product!r} is not part of this plan")
    expected = inventory()
    trials = plan_data.get("trials")
    if not isinstance(trials, list) or len(trials) != len(expected):
        raise ValueError("Incomplete MacArena plan inventory")
    by_id = {}
    for item, trial in zip(expected, trials, strict=True):
        if not isinstance(trial, dict):
            raise ValueError("Plan inventory differs from pinned MacArena manifest")
        if (
            trial.get("id") != item["id"]
            or trial.get("category") != item["category"]
            or trial.get("sha256") != item["sha256"]
            or trial.get("prompt") != item["prompt"]
        ):
            raise ValueError("Plan inventory differs from pinned MacArena manifest")
        by_id[item["id"]] = trial

    selected = [item["id"] for item in expected] if ids is None else list(ids)
    if (
        not selected
        or not all(isinstance(uid, str) for uid in selected)
        or len(selected) != len(set(selected))
        or not set(selected).issubset(by_id)
    ):
        raise ValueError("Unknown or duplicate MacArena task ID")

    runs_root = Path(runs_root)
    check_clean_vm_state(runs_root)
    prod_folder = runs_root / product
    if prod_folder.is_symlink():
        raise ValueError(f"Invalid symlinked product directory: {prod_folder}")
    todo = []
    seen_traces = set()
    seen_tokens = set()
    for uid in selected:
        folder = prod_folder / uid
        if folder.is_symlink():
            raise ValueError(f"Invalid symlinked task directory for {product} {uid}")
        for marker_name in ("cleanup_failed.json", "clone_in_progress.json"):
            marker_file = folder / marker_name
            if marker_file.exists() or marker_file.is_symlink():
                raise ValueError(
                    f"Unresolved disposable VM cleanup failure for {product} {uid}; "
                    "verify orphaned UTM clone removal before resuming or exporting"
                )
        attempt_file = folder / "attempt.json"
        if attempt_file.exists() or attempt_file.is_symlink():
            raise ValueError(
                f"Unfinalized established attempt for {product} {uid}; refusing automatic retry"
            )
        file = folder / "result.json"
        if not file.exists():
            todo.append(uid)
            continue
        if file.is_symlink() or not file.is_file():
            raise ValueError(f"Invalid result file for {product} {uid}")
        saved = json.loads(file.read_bytes())
        if not isinstance(saved, dict):
            raise ValueError(f"Stale or mismatched trial metadata for {product} {uid}")
        if (
            saved.get("release") != EDITION
            or saved.get("product") != product
            or saved.get("id") != uid
            or saved.get("category") != by_id[uid]["category"]
            or saved.get("task_sha256") != by_id[uid]["sha256"]
        ):
            raise ValueError(f"Stale or mismatched trial metadata for {product} {uid}")
        top_status = saved.get("status")
        if top_status == "infra_failed":
            if "trial" in saved:
                raise ValueError(f"Conflicting infra_failed receipt for {product} {uid}")
            todo.append(uid)
            continue
        if top_status == "post_action_failed":
            raise ValueError(
                f"Post-action capture or grading failed for {product} {uid}; refusing automatic retry"
            )
        if top_status is not None and (
            not isinstance(top_status, str) or top_status not in STOPS
        ):
            raise ValueError(
                f"Unknown MacArena result status for {product} {uid}: {top_status!r}"
            )
        saved_profile = check_profile(saved.get("profile"))
        saved_meta = saved.get("product_meta")
        check_product_meta(product, saved_meta)
        if profile is not None and saved_profile != profile:
            raise ValueError(f"Execution profile mismatch for {product} {uid}")
        if product_meta is not None and saved_meta != product_meta:
            raise ValueError(f"Product metadata mismatch for {product} {uid}")
        if (
            saved_profile["max_turns"] != max_turns
            or saved_profile["timeout_s"] != timeout_s
        ):
            raise ValueError(f"Execution budget mismatch for {product} {uid}")
        trace_name = saved.get("trace_dir")
        if not isinstance(trace_name, str) or not trace_name:
            raise ValueError(f"Missing trace directory for {product} {uid}")
        raw_trace_dir = folder / trace_name
        if raw_trace_dir.is_symlink():
            raise ValueError(f"Invalid symlinked trace path for {product} {uid}")
        canon_folder = folder.resolve()
        if canon_folder.parent != prod_folder.resolve():
            raise ValueError(f"Task directory escapes product folder for {product} {uid}")
        trace_dir = raw_trace_dir.resolve()
        if trace_dir.parent != canon_folder or not trace_dir.is_dir():
            raise ValueError(f"Invalid trace path for {product} {uid}")
        req_file = trace_dir / "adapter_request.json"
        prov_file = trace_dir / "provider_requests.json"
        grader_file = trace_dir / "grader_result.json"
        agent_file = trace_dir / "agent_result.json"
        copy_file = trace_dir / "result.json"
        start_file = trace_dir / "start.png"
        final_file = trace_dir / "final.png"
        if (
            not req_file.is_file()
            or req_file.is_symlink()
            or not prov_file.is_file()
            or prov_file.is_symlink()
            or not grader_file.is_file()
            or grader_file.is_symlink()
            or not agent_file.is_file()
            or agent_file.is_symlink()
            or not copy_file.is_file()
            or copy_file.is_symlink()
            or not start_file.is_file()
            or start_file.is_symlink()
            or not final_file.is_file()
            or final_file.is_symlink()
        ):
            raise ValueError(f"Incomplete trial evidence for {product} {uid}")
        req = json.loads(req_file.read_bytes())
        if not isinstance(req, dict):
            raise ValueError(f"Adapter request differs from recorded profile for {product} {uid}")
        req_token = req.get("trial_token")
        if (
            req.get("product") != product
            or req.get("task_id") != uid
            or not isinstance(req_token, str)
            or not req_token.strip()
            or req.get("instruction") != by_id[uid]["prompt"]
            or req.get("product_name") != saved_meta["name"]
            or req.get("product_revision") != saved_meta["revision"]
            or req.get("product_repository") != saved_meta.get("repository")
            or req.get("model") != saved_profile["model"]
            or req.get("reasoning_effort") != saved_profile["reasoning_effort"]
            or req.get("max_turns") != saved_profile["max_turns"]
            or req.get("timeout_s") != saved_profile["timeout_s"]
        ):
            raise ValueError(f"Adapter request differs from recorded profile for {product} {uid}")
        if json.loads(copy_file.read_bytes()) != saved:
            raise ValueError(f"Result differs from trace copy for {product} {uid}")
        trial = saved.get("trial")
        check_trial(
            trial,
            max_turns=saved_profile["max_turns"],
            timeout_s=saved_profile["timeout_s"],
        )
        if top_status is not None and top_status != trial["status"]:
            raise ValueError(
                f"Top-level status {top_status!r} differs from trial status {trial['status']!r} for {product} {uid}"
            )
        start_sha = hashlib.sha256(start_file.read_bytes()).hexdigest()
        final_sha = hashlib.sha256(final_file.read_bytes()).hexdigest()
        agent_bytes = agent_file.read_bytes()
        digest = hashlib.sha256(agent_bytes).hexdigest()
        if digest != trial["trace"]:
            raise ValueError(f"Tampered agent evidence for {product} {uid}")
        agent_doc = json.loads(agent_bytes)
        reconcile_agent_evidence(
            agent_doc,
            trial,
            product=product,
            task_id=uid,
            trial_token=req_token,
            start_screenshot_sha256=start_sha,
            final_screenshot_sha256=final_sha,
            max_turns=saved_profile["max_turns"],
            timeout_s=saved_profile["timeout_s"],
        )
        prov_bytes = prov_file.read_bytes()
        prov_sha = hashlib.sha256(prov_bytes).hexdigest()
        reconcile_provider_evidence(
            json.loads(prov_bytes),
            agent_doc,
            trial,
            provider_sha256=prov_sha,
            product=product,
            task_id=uid,
            trial_token=req_token,
            profile=saved_profile,
            require_proxy=require_proxy,
        )
        grader_bytes = grader_file.read_bytes()
        grader_sha = hashlib.sha256(grader_bytes).hexdigest()
        reconcile_grader_evidence(
            json.loads(grader_bytes),
            agent_doc,
            trial,
            grader_sha256=grader_sha,
            product=product,
            task_id=uid,
            trial_token=req_token,
            task_sha256=by_id[uid]["sha256"],
            max_turns=saved_profile["max_turns"],
            timeout_s=saved_profile["timeout_s"],
            require_proxy=require_proxy,
        )
        if digest in seen_traces or req_token in seen_tokens:
            raise ValueError(f"Reused trace evidence in {product}")
        seen_traces.add(digest)
        seen_tokens.add(req_token)
    return todo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Clean MacPaw/MacArena checkout at dcdc7d3")
    parser.add_argument(
        "--products",
        nargs="+",
        default=list(LABELS),
        help="Product identifiers to schedule",
    )
    parser.add_argument("--output", type=Path, help="Optional file to write plan.json")
    args = parser.parse_args()
    try:
        result = plan(args.checkout, tuple(args.products))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        if args.output.exists():
            parser.error(f"Choose a new output file: {args.output}")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
