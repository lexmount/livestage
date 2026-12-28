"""One foreground test tab per Skydive session. Never inspect other applications' dialogs."""

import asyncio
import secrets
import sys


class Review:
    def __init__(self):
        self.task = None
        self.done = asyncio.Event()

    async def start(self, page, launch, *, ubuntu=False):
        token = secrets.token_hex(12)
        url = page.url
        prefix = "ubuntu-" if ubuntu else "review-"
        await page.evaluate("id => {document.title = 'LiveStage ' + id}", token)

        async def poll():
            pending = 0
            checks = 0
            while not self.done.is_set():
                if page.url != url or page.context.pages != [page]:
                    raise RuntimeError("Skydive left its test tab")
                state = await asyncio.to_thread(
                    launch, ("verify-" if pending else prefix) + token
                )
                checks = checks + 1 if state == "checking" else 0
                if 0 < checks <= 30:
                    pass  # Wait for Skydive's verdict without pressing a transient control.
                elif state == "pending" and 0 < pending < 4:
                    pending += 1
                elif state == "none":
                    pending = 0
                elif state in {"approved", "continued"} and not pending:
                    pending = 1
                    event = "continued after usage reminder" if state == "continued" else "confirmed one fixture action"
                    print(f"Skydive {event}", file=sys.stderr, flush=True)
                else:
                    raise RuntimeError(f"Skydive review stopped: {state}")
                try:
                    await asyncio.wait_for(self.done.wait(), 0.8)
                except TimeoutError:
                    pass

        owner = asyncio.current_task()

        async def monitor():
            try:
                await poll()
            except Exception:
                if not self.done.is_set():
                    owner.cancel()
                raise

        self.task = asyncio.create_task(monitor())

    async def finish(self):
        self.done.set()
        if self.task:
            await self.task
