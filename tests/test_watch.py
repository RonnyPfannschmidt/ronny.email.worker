"""The journal's only account of a page that stopped responding: no access log is kept."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from mailmind.web.watch import SlowRequests


def answering(after: float, *, then_stream: float = 0.0):  # noqa: ANN201
    async def app(scope, receive, send):  # noqa: ANN001, ANN202
        await asyncio.sleep(after)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await asyncio.sleep(then_stream)
        await send({"type": "http.response.body", "body": b"ok"})

    return app


async def get(app, path: str = "/api/bundle/3?k=secret") -> httpx.Response:  # noqa: ANN001
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


@pytest.fixture
def said(caplog):  # noqa: ANN001, ANN201
    caplog.set_level(logging.WARNING, logger="mailmind.web")
    return lambda: [record.getMessage() for record in caplog.records]


async def test_a_request_still_waiting_is_said_while_it_waits_and_when_answered(said):
    await get(SlowRequests(answering(0.15), after=0.05))
    assert said() == [
        "GET /api/bundle/3 has waited 0s for an answer (1 requests unanswered)",
        said()[1],
    ]
    assert said()[1].startswith("GET /api/bundle/3 answered 200 after 0.")
    assert "secret" not in " ".join(said()), "the query can carry the session key"


async def test_a_quick_answer_says_nothing(said):
    await get(SlowRequests(answering(0), after=0.05))
    assert said() == []


async def test_a_stream_answered_at_once_is_not_slow_however_long_it_stays_open(said):
    await get(SlowRequests(answering(0, then_stream=0.15), after=0.05))
    assert said() == []
