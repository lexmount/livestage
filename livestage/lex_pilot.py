"""Lex-Freefall OSWorld pilot. The guest only sees GUI inputs."""

import hashlib
import json
import os
from contextlib import contextmanager

REVISION = "e2644207c196d70f737a4a4260e30a34baefe470"


@contextmanager
def guest_home(directory):
    """Each isolated guest has its own Freefall process and desktop lock."""
    previous = os.environ.get("HOME")
    try:
        os.environ["HOME"] = str(directory)
        yield
    finally:
        if previous is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = previous


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def protocol(root, candidate, uid, *, official_openai=False):
    plan = json.loads((root / "docs/next-run.json").read_bytes())
    budget = plan["benchmarks"]["osworld-v21"]
    if budget["inputs_per_task"] != 500:
        raise ValueError("Unsupported desktop input budget")
    full = candidate == plan["methods"]["lex-freefall"]["selected"] and official_openai
    if (uid not in budget["selection"] and not full) or not (
        uid in {f"{i:03}" for i in range(1, 109)} and plan["upstream"]["revision"] == REVISION
    ):
        raise ValueError("Outside the locked pilot")
    method = plan["methods"]["lex-freefall"]
    if official_openai:
        for route in (method["candidates"]["A"], plan["routes"]["decider"]):
            route.update(provider="openai", model=route["model"].removeprefix("lex-openai/"))
    sources = [
        "scripts/osworld-client.py",
        "scripts/osworld-host.sh",
        "scripts/osworld-guest.py",
        "scripts/osworld-focus.py",
        "scripts/lex-pilot.py",
        "livestage/osworld_live.py",
        "livestage/provider_errors.py",
        "livestage/osworld_direct.py",
        "livestage/freefall_profile.py",
        "livestage/lex_pilot.py",
        "livestage/osworld.py",
    ]
    return dict(
        method="lex-freefall",
        candidate=candidate,
        task=uid,
        upstream=plan["upstream"],
        overrides=method["overrides"],
        planner=method["candidates"][candidate],
        routes=plan["routes"],
        desktop=budget["lex_freefall"],
        budget={
            k: budget[k]
            for k in ("plan_sha256", "seconds_per_task", "freefall_turns", "freefall_max_tokens")
        },
        live=uid not in budget["no_live_capture"],
        network="online" if uid in budget["online"] else "offline",
        grading="osworld-v2.1-upstream",
        sources={p: digest(root / p) for p in sources},
    )


def fingerprint(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def planner(config, endpoint, telemetry):
    from freefall.providers.deepseek import DeepSeekProvider
    from freefall.providers.openai_responses import OpenAIResponses

    from .osworld_live import osworld_planner

    route = config["planner"]
    if config["candidate"] == "A":
        return osworld_planner(OpenAIResponses, telemetry)(route["model"], base_url=endpoint)

    class Flash(DeepSeekProvider):
        def payload(self, *args, **kwargs):
            body = super().payload(*args, **kwargs)
            body.update(thinking=route["thinking"], reasoning_effort=route["reasoning_effort"])
            return body

    return osworld_planner(Flash, telemetry)(route["model"], os.environ["OPENAI_API_KEY"], endpoint)


def backend(request, *, routes=None):
    import httpx

    if request["kind"] == "chat":
        messages = request["messages"]
    elif request["kind"] == "text":
        messages = []
        if request.get("system"):
            messages.append(dict(role="system", content=request["system"]))
        parts = [dict(type="text", text=request["prompt"])]
        for suffix, data in request["images"]:
            mime = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp"}[suffix.lower()]
            parts.append(
                dict(type="image_url", image_url={"url": f"data:image/{mime};base64,{data}"})
            )
        messages.append(dict(role="user", content=parts))
    else:
        raise ValueError("Unknown OSWorld evaluator call")
    options = request.get("options") or {}
    limit = (
        options.get("max_output_tokens")
        or options.get("max_tokens")
        or request.get("default_max_tokens")
        or 4096
    )
    # Hidden reasoning shares the allowance. Check visible output separately.
    body = {"messages": messages, "max_tokens": max(limit, 4096)}
    if routes is not None:
        url = "https://api.deepseek.com/chat/completions"
        key = os.environ["DEEPSEEK_API_KEY"]
        body.update(routes[request["role"]])
    else:
        url = os.environ["OPENAI_BASE_URL"] + "/" + request["role"]
        key = os.environ["OPENAI_API_KEY"]
    response = httpx.post(
        url,
        headers={"Authorization": "Bearer " + key},
        json=body,
        timeout=240,
    )
    response.raise_for_status()
    data = response.json()
    usage = data["usage"]
    reasoning = usage["completion_tokens_details"]["reasoning_tokens"]
    if not 0 < usage["completion_tokens"] - reasoning <= limit:
        raise ValueError("Model answer outside the requested visible token budget")
    choice = data["choices"][0]
    if choice["finish_reason"] != "stop" or not choice["message"]["content"].strip():
        raise ValueError("Incomplete model evaluation")
    return choice["message"]["content"]


def evidence(trace):
    return {
        p.name: digest(p)
        for p in trace.iterdir()
        if p.is_file() and p.name not in {"env.log", "result.json"}
    }


def check_grade(result, data):
    from .osworld import numeric_score

    if (
        hashlib.sha256(data).hexdigest() != result["evidence"].get("evaluation.json")
        or numeric_score(json.loads(data)) != numeric_score(result["score"])
        or type(result["score"]) not in (int, float)
        or not 0 <= result["score"] <= 1
    ):
        raise ValueError("Official score mismatch")


def cached(path, config):
    if not path.exists():
        return False
    result = json.loads(path.read_bytes())
    trace = path.parent / result["trace"]
    grade = trace / "evaluation.json"
    if not grade.is_file():
        raise ValueError("Missing official score")
    check_grade(result, grade.read_bytes())
    if (
        result["protocol"] != config
        or not path.samefile(trace / "result.json")
        or result["evidence"] != evidence(trace)
        or (config["live"] and not result.get("recordings"))
        or not result["requests"]
        or result["decision_failures"]
    ):
        raise ValueError("Stale or incomplete pilot evidence")
    return True
