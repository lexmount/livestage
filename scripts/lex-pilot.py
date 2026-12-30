"""Bounded OSWorld pilot with a loopback-only credential relay."""

import argparse
import asyncio
import fcntl
import hashlib
import http.server
import importlib.util
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

# With -I the installed package may predate this pinned runner snapshot.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from livestage.lex_pilot import REVISION, cached, digest, fingerprint, protocol  # noqa: E402


def route(path, body, config):
    if body.get("tools") or body.get("previous_response_id"):
        raise ValueError("Unexpected tools")
    role = path.removeprefix("/v1/")
    if role == "decisions" and body.get("model") == "gpt-6-luna":
        body["model"] = config["routes"]["decider"]["model"]
        return config["routes"]["decider"]["provider"], role
    if role in ("simulator", "judge") and set(body) == {"messages", "max_tokens"}:
        body.update(config["routes"][role])
        return "deepseek", "chat/completions"
    plan = config["planner"]
    if (
        role != plan["api"]
        or body.get("model") != plan["model"]
        or body.get("max_tokens", body.get("max_output_tokens")) != 4096
        or not body.get("stream")
    ):
        raise ValueError("Unexpected planner")
    if plan["provider"] == "deepseek" and (
        body.get("thinking") != {"type": "enabled"} or body.get("reasoning_effort") != "high"
    ):
        raise ValueError("DeepSeek thinking disabled")
    return plan["provider"], role


def connection(provider):
    if provider == "openai":
        return "https://api.openai.com/v1", os.environ["OPENAI_API_KEY"]
    if provider == "deepseek":
        return "https://api.deepseek.com", os.environ["DEEPSEEK_API_KEY"]
    url = "https://token-va.local.lexmount.net/v1"
    if provider != "token_va" or os.getenv("TOKEN_VA_BASE_URL", "").rstrip("/") != url:
        raise ValueError("Unexpected Token VA endpoint")
    return url, os.environ["TOKEN_VA_API_KEY"]


def open_stream(stack, client, url, body, key, record):
    import httpx

    for attempt in range(3):
        try:
            response = stack.enter_context(
                client.stream("POST", url, json=body, headers={"Authorization": "Bearer " + key})
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if attempt == 2:
                raise
            reason = type(exc).__name__
        else:
            if response.status_code not in {500, 502, 503, 504} or attempt == 2:
                return response
            reason = response.status_code
            response.close()
        record.setdefault("retries", []).append(reason)
        time.sleep(2**attempt)


def handler(config, token, client):
    audit = []

    class Relay(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def authorized(self):
            return self.headers.get("Authorization") == "Bearer " + token

        def do_GET(self):
            if not self.authorized() or self.path != "/v1/audit":
                return self.send_error(403)
            deadline = time.monotonic() + 32
            while any("elapsed_ms" not in item for item in audit) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(audit).encode())

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if not self.authorized() or not 0 < size <= 32 * 1024**2:
                return self.send_error(403)
            try:
                body = json.loads(self.rfile.read(size))
                provider, api = route(self.path, body, config)
            except ValueError:
                return self.send_error(400)
            url, key = connection(provider)
            record = {
                k: body[k]
                for k in (
                    "model",
                    "thinking",
                    "reasoning_effort",
                    "max_tokens",
                    "max_output_tokens",
                )
                if k in body
            }
            record.update(role=self.path[4:], provider=provider, status=0)
            audit.append(record)
            start = time.monotonic()
            data = bytearray()
            try:
                with ExitStack() as stack:
                    response = open_stream(stack, client, url + "/" + api, body, key, record)
                    record["status"] = response.status_code
                    self.send_response(response.status_code)
                    self.send_header(
                        "Content-Type", response.headers.get("content-type", "application/json")
                    )
                    self.end_headers()
                    for part in response.iter_bytes():
                        data.extend(part)
                        self.wfile.write(part)
            except (ConnectionResetError, BrokenPipeError):
                record["cancelled"] = True
            finally:
                for line in data.splitlines():
                    try:
                        event = json.loads(line.removeprefix(b"data: "))
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    event = event.get("response") or event
                    if event.get("model"):
                        record["resolved"] = event["model"]
                    if event.get("usage"):
                        record["usage"] = event["usage"]
                record["elapsed_ms"] = round(1000 * (time.monotonic() - start))
                print(record, flush=True)

    return Relay


def worker(args, config):
    from importlib.metadata import version

    import freefall

    from livestage.osworld import REVISION as os_revision
    from livestage.osworld import check_checkout

    source = Path(freefall.__file__).parent
    digest_py = hashlib.sha256()
    for path in sorted(source.rglob("*.py")):
        digest_py.update(str(path.relative_to(source)).encode())
        digest_py.update(path.read_bytes())
    if digest_py.hexdigest() != config["upstream"]["python_sha256"]:
        raise ValueError("Freefall source mismatch")
    home = ROOT.parent
    checkout = home.parents[1] / "v21"
    plan = home / "plan.json"
    check_checkout(checkout, os_revision)
    if version("freefall") != "0.4.0" or digest(plan) != config["budget"]["plan_sha256"]:
        raise ValueError("Worker or plan mismatch")
    config["dependencies"] = {name: version(name) for name in ("freefall", "httpx", "pillow")}
    image = checkout.parent / "osworld-v2-ubuntu-x86.qcow2"
    config["image"] = [image.stat().st_size, image.stat().st_mtime_ns]
    config["task_sha256"] = digest(
        checkout / "evaluation_examples/task_class" / f"task_{args.task}.py"
    )
    config["assets_sha256"] = digest(checkout.parent / "asset-hashes.json")
    if (
        config["budget"]["seconds_per_task"] != 1800
        or config["budget"]["freefall_max_tokens"] != 4096
        or config["budget"]["freefall_turns"] != 500
    ):
        raise ValueError("Unsupported pilot budget")
    config["dependencies"]["python"] = sys.version.split()[0]
    out = home / "results" / fingerprint(config)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        index = out / "freefall" / args.task / "result.json"
        if cached(index, config):
            print("Reused", index)
            return
        os.environ["OPENAI_API_KEY"] = input()
        os.environ["OPENAI_BASE_URL"] = f"http://127.0.0.1:{args.port}/v1"
        spec = importlib.util.spec_from_file_location("client", ROOT / "scripts/osworld-client.py")
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        opts = argparse.Namespace(
            host="local",
            pilot=config,
            official=REVISION,
            product="freefall",
            confirm_guest=True,
            checkout=checkout,
            output=out,
            plan=plan,
            live="/usr/bin/ffmpeg" if config["live"] else None,
            record_video=False,
            tokens=4096,
            seconds=config["budget"]["seconds_per_task"],
        )
        if asyncio.run(client.pipeline([args.task], lambda *job: client.run(opts, *job))):
            raise RuntimeError("Interrupted trial")
        if not cached(index, config):
            raise RuntimeError("No completed trial")
        print("Saved", index)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("candidate", choices=("B", "A"))
    p.add_argument("task")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--check", action="store_true")
    p.add_argument("--official-openai", action="store_true")
    args = p.parse_args()
    config = protocol(ROOT, args.candidate, args.task, official_openai=args.official_openai)
    if args.check:
        print(json.dumps(config))
        return
    if args.port:
        return worker(args, config)
    if not args.host or args.host.startswith("-"):
        p.error("Provide --host for the isolated Ubuntu worker")
    import httpx

    # A cached worker exits without a model call. Read credentials lazily.
    if (
        not args.official_openai
        and os.getenv("TOKEN_VA_BASE_URL", "").rstrip("/")
        != "https://token-va.local.lexmount.net/v1"
    ):
        raise ValueError("Unexpected Token VA endpoint")
    token = secrets.token_urlsafe(32)
    with (
        httpx.Client(timeout=240, trust_env=False) as client,
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler(config, token, client)) as server,
    ):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_port
        command = (
            "set -eu; umask 077; cd acttempo/osworld-v21/direct-pilot/lex040; "
            "env -i HOME=$HOME PATH=/usr/bin:/bin env/bin/python -I runner-desktop/scripts/lex-pilot.py "
            f"{args.candidate} {args.task} --port {port}"
        )
        if args.official_openai:
            command += " --official-openai"
        subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "ServerAliveInterval=20",
                "-R",
                f"127.0.0.1:{port}:127.0.0.1:{port}",
                args.host,
                command,
            ],
            input=(token + "\n").encode(),
            check=True,
        )


if __name__ == "__main__":
    main()
