"""Freefall 0.4.0 adapter for the isolated MacArena desktop."""

import argparse
import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import time
from pathlib import Path


def guest_command(command):
    """Scale 1280 × 800 model coordinates to the 1920 × 1200 guest."""
    if not command.isprintable():
        raise ValueError("Expected one input command")
    op, *args = command.split()
    if op not in {
        "click",
        "cmdclick",
        "shiftclick",
        "double",
        "triple",
        "right",
        "move",
        "wheel",
        "drag",
    }:
        return command
    count = 4 if op == "drag" else 2
    if len(args) != (4 if op in ("wheel", "drag") else 2):
        raise ValueError("Invalid pointer action")
    for i in range(count):
        pos = int(args[i])
        if not 0 <= pos < (1280, 800)[i % 2]:
            raise ValueError("Outside guest display")
        args[i] = str(int((pos + 0.5) * 1.5))
    return " ".join([op, *args])


@contextlib.asynccontextmanager
async def channel(req):
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/ssh",
        "-F",
        "/dev/null",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "UserKnownHostsFile=" + os.environ["TMPDIR"] + "/known_hosts",
        "-o",
        "ConnectTimeout=10",
        "-p",
        str(req["guest_ssh_port"]),
        "-i",
        req["guest_ssh_key"],
        "admin@127.0.0.1",
        "exec ~/livestage-macarena-guest",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=5000000,
    )

    async def exchange(cmd):
        proc.stdin.write((cmd + "\n").encode())
        await proc.stdin.drain()
        # Guest.swift types up to 512 characters at 50 ms each. The outer
        # trial deadline also bounds this wait, including a final input.
        timeout = 35 if cmd.startswith("editor-text ") else 12
        data = await asyncio.wait_for(proc.stdout.readline(), timeout)
        if not data:
            raise RuntimeError("Guest helper disconnected")
        return data.decode().strip()

    try:
        yield exchange
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except TimeoutError:
            proc.kill()
            await proc.wait()


async def run(req):
    from freefall import __version__
    from PIL import Image

    from livestage.freefall_mac import drive
    from livestage.lex_pilot import REVISION
    from livestage.macarena import LEX_EFFORT, LEX_PLANNER

    if (
        __version__ != "0.4.0"
        or req["product_revision"] != REVISION
        or req["product"] != "lex-freefall"
        or req["model"] != LEX_PLANNER
        or req["reasoning_effort"] != LEX_EFFORT
        or (req["max_turns"], req["timeout_s"]) != (60, 1800)
        or req["guest_ip"] != "127.0.0.1"
        or not re.fullmatch(r"http://127\.0\.0\.1:\d+/v1", os.environ["OPENAI_BASE_URL"])
    ):
        raise ValueError("Invalid isolated MacArena profile")
    start = time.monotonic()
    receipts = []
    stats = {}
    error = None
    try:
        async with asyncio.timeout(req["timeout_s"]):
            async with channel(req) as control, channel(req) as camera:

                async def grab():
                    data = base64.b64decode(await camera("screen"), validate=True)
                    with Image.open(io.BytesIO(data)) as image:
                        if image.size != (1280, 800):
                            raise ValueError("Guest geometry mismatch")
                    return data

                async def focus():
                    parts = (await control("focus")).split()
                    if len(parts) == 2 and parts[1].startswith("AX"):
                        return dict(app=parts[0], role=parts[1], focused=True)
                    return None

                async def send(command):
                    wire = guest_command(command)
                    reply = await control(wire)
                    if reply not in ("ok", "denied", "unavailable"):
                        raise RuntimeError("Invalid guest receipt")
                    receipts.append(
                        [
                            round(time.monotonic() - start, 3),
                            wire.split()[0],
                            reply,
                            hashlib.sha256(wire.encode()).hexdigest(),
                        ]
                    )
                    return reply == "ok"

                status = await drive(req["instruction"], grab, send, focus, stats, macarena=True)
    except TimeoutError:
        status = "timeout"
        error = "Guest or trial deadline exceeded"
    except Exception as exc:
        status = "failed"
        error = type(exc).__name__
    failures = [
        x
        for x in stats.get("decision_failures", [])
        if x["reason"] != "CancelledError" and not x["retry"]
    ]
    if failures:
        status = "failed"
        error = "Decision route unavailable"
    return dict(
        status={
            "failed": "failed",
            "done": "completed",
            "timeout": "timeout",
            "max_turns": "max_turns",
        }.get(status, "stopped"),
        outcome=status,
        turns=stats.get("turns", 0),
        actions=sum(r[2] == "ok" for r in receipts),
        elapsed_ms=max(1, round(1000 * (time.monotonic() - start))),
        receipts=receipts,
        capture=stats.get("capture", {}),
        **({"error": error} if error else {}),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    if str(args.request) != os.environ.get("LIVESTAGE_ADAPTER_REQUEST") or str(
        args.result
    ) != os.environ.get("LIVESTAGE_ADAPTER_OUTPUT"):
        parser.error("Launch through the MacArena runner")
    result = asyncio.run(run(json.loads(args.request.read_bytes())))
    args.result.write_text(json.dumps(result))


if __name__ == "__main__":
    main()
