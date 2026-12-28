"""Exercise Agent's real turn loop, persistence, and both provider adapters."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest


def sse(*events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


def answer(text):
    return sse(
        {"type": "response.output_text.delta", "delta": text},
        {
            "type": "response.completed",
            "response": {
                "id": "resp_example",
                "output": [],
                "status": "completed",
                "usage": {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
            },
        },
    )


@pytest.mark.parametrize("with_sql", [False, True])
async def test_agent_pinned_conversation(
    start, tmp_path, httpx_mock, monkeypatch, with_sql
):
    pytest.importorskip("datasette_agent")
    pytest.importorskip("llm_openai_codex")
    from datasette_agent.agent import run_agent
    from datasette_agent.messages import load_messages
    from datasette_agent.models import get_agent_models
    from datasette_agent.schema import ensure_tables

    from datasette_model_fallback import routing

    now = 10
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setenv("OPENAI_API_KEY", "fake-paid")
    (tmp_path / "auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "login_type": "scp",
                "tokens": {"access_token": "fake-subscription", "account_id": "fake"},
            }
        )
    )
    paid = "gpt-5.6-luna"
    primary = "codex/" + paid
    ds = await start(
        {"Luna": [primary, paid]},
        upstream={"purposes": {"agent": {"model": "Luna", "models": [primary, paid]}}},
        budget={
            "database": str(tmp_path / "ledger.db"),
            "monthly_usd": "1",
            "rates": {
                primary: "free",
                paid: {
                    "input_per_million": "2",
                    "output_per_million": "10",
                    "context_window": 400000,
                    "max_tokens": 4000,
                },
            },
        },
    )
    actor = {"id": "root"}
    assert await get_agent_models(ds, actor) == (["Luna"], "Luna")
    db = ds.get_internal_database()
    await ensure_tables(db)
    await db.execute_write(
        "insert into agent_conversations(id,actor_id,created_at,updated_at) values ('c','root','now','now')"
    )
    headers = {"content-type": "text/event-stream"}
    httpx_mock.add_response(text=answer("I remember"), headers=headers)
    if with_sql:
        ds.add_memory_database("colors", name="colors")
        tool = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "sql_query",
            "arguments": json.dumps(
                {"database": "colors", "sql": "select 34567 as color"}
            ),
        }
        httpx_mock.add_response(
            text=sse(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "reasoning",
                        "id": "rs_1",
                        "encrypted_content": "opaque",
                        "summary": [],
                    },
                },
                {"type": "response.output_item.done", "item": tool},
                {"type": "response.completed", "response": {"output": [tool]}},
            ),
            headers=headers,
        )
        httpx_mock.add_response(
            text=sse(
                {
                    "type": "response.failed",
                    "response": {
                        "status": "failed",
                        "output": [],
                        "error": {
                            "code": "rate_limit_exceeded",
                            "message": "Limit reached",
                        },
                    },
                }
            ),
            headers=headers,
        )
    else:
        httpx_mock.add_response(
            status_code=429,
            headers={"x-should-retry": "false"},
            json={"error": {"type": "usage_limit_reached", "message": "Limit reached"}},
        )
    httpx_mock.add_response(text=answer("You said red"), headers=headers)

    async def send(prompt):
        turn = run_agent(ds, actor, "c", prompt)
        events = "".join([event async for event in turn.events()])
        assert "event: error" not in events, events
        assert "event: done" in events
        return events

    await send("Remember red")
    events = await send("Which color?")

    one, *intermediate, two, three = httpx_mock.get_requests()
    assert len(intermediate) == int(with_sql)
    assert "chatgpt.com" in str(one.url) and two.url == one.url
    assert "api.openai.com" in str(three.url)
    assert one.headers["authorization"] == "Bearer fake-subscription"
    assert three.headers["authorization"] == "Bearer fake-paid"
    payload = json.loads(three.content)
    assert payload["max_output_tokens"] == 4000
    assert payload["instructions"] == json.loads(two.content)["instructions"]
    assert payload["tools"]
    assert [m["content"] for m in payload["input"][:3]] == [
        "Remember red",
        "I remember",
        "Which color?",
    ]
    assert (await db.execute("select model_id from agent_conversations")).first()[
        0
    ] == "Luna"
    messages = await load_messages(db, "c")
    assert [m.parts[0].text for m in [*messages[:3], messages[-1]]] == [
        "Remember red",
        "I remember",
        "Which color?",
        "You said red",
    ]
    if with_sql:
        assert events.count("event: tool_call\n") == 1
        assert [m.role for m in messages] == [
            "user",
            "assistant",
            "user",
            "assistant",
            "tool",
            "assistant",
        ]
        assert b"opaque" in two.content and b"opaque" not in three.content
        call, result = payload["input"][3:]
        assert call["call_id"] == result["call_id"] == "call_1"
        assert call["name"] == "sql_query"
        assert "34567" in result["output"]

    # While the subscription cools down the API is still affordable because
    # the first paid call was reconciled against actual usage.
    httpx_mock.add_response(text=answer("Still red"), headers=headers)
    await send("Are you sure?")
    assert httpx_mock.get_requests()[-1].url == three.url
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as ledger:
        # Two calls, each 20 input and 5 output tokens at $2/$10 per million.
        assert ledger.execute("select picodollars from fallback_months").fetchone() == (
            "180000000",
        )

    now += 301
    httpx_mock.add_response(text=answer("Confirmed"), headers=headers)
    await send("Confirm")
    recovered = httpx_mock.get_requests()[-1]
    assert recovered.url == one.url
    assert b"Still red" in recovered.content
    if with_sql:
        assert b"opaque" in recovered.content
        assert (
            sum(
                m.get("type") == "function_call_output"
                for m in json.loads(recovered.content)["input"]
            )
            == 1
        )
