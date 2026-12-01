"""Which requests are slow to be answered, said while they still are.

There is no access log: the addresses carry nothing worth keeping, and the first request
of a visit carries the session key.  So when a page stops responding the journal says
nothing.  This says which request waited, and for how long, by path only.  It times
the wait until the response starts, so a stream that is answered at once and then stays
open does not count as slow.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger("mailmind.web")


class SlowRequests:
    def __init__(self, app: Any, *, after: float = 1.0) -> None:
        self.app = app
        self.after = after
        self.unanswered = 0

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        what = f"{scope['method']} {scope['path']}"
        loop = asyncio.get_running_loop()
        started = loop.time()
        answered = overdue = False

        def still_waiting() -> None:
            nonlocal overdue
            overdue = True
            log.warning(
                "%s has waited %.0fs for an answer (%d requests unanswered)",
                what,
                self.after,
                self.unanswered,
            )

        def answer() -> None:
            nonlocal answered
            answered = True
            timer.cancel()
            self.unanswered -= 1

        async def watched(message: dict) -> None:
            if message["type"] == "http.response.start" and not answered:
                answer()
                if overdue:
                    log.warning(
                        "%s answered %s after %.1fs",
                        what,
                        message["status"],
                        loop.time() - started,
                    )
            await send(message)

        self.unanswered += 1
        timer = loop.call_later(self.after, still_waiting)
        try:
            await self.app(scope, receive, watched)
        finally:
            if not answered:
                answer()
                if overdue:
                    log.warning(
                        "%s ended after %.1fs without an answer", what, loop.time() - started
                    )
