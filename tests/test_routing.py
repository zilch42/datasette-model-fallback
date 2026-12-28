import asyncio
import logging
from types import SimpleNamespace

import llm
import pytest
from datasette_llm import LLM
from llm.parts import StreamEvent, ToolCallPart, ToolResultPart

from datasette_model_fallback import routing
from datasette_model_fallback.models import ChainUnavailable


class Failure(Exception):
    def __init__(self, status, message="", headers=None):
        super().__init__(message)
        self.response = SimpleNamespace(status_code=status, headers=headers or {})


async def test_primary_and_group(start, providers):
    ds = await start(
        upstream={
            "models": [
                "Luna",
                {"model": "alpha", "options": {"temperature": 0.4, "max_tokens": 5}},
                "beta",
            ]
        }
    )
    async with LLM(ds).group("Luna", purpose="enrichments") as model:
        responses = await asyncio.gather(
            *(model.prompt(str(n), max_tokens=n) for n in range(1, 4))
        )
    assert [r.resolved_model for r in responses] == ["alpha"] * 3
    for prompt, stream, _ in providers["alpha"].calls:
        assert stream
        assert prompt.options.temperature == 0.4
        assert prompt.options.max_tokens == int(prompt.prompt)
    assert not providers["beta"].calls


@pytest.mark.parametrize(
    "failure",
    [
        Failure(429),
        llm.ModelError("HTTP 429: Too many requests"),
        llm.ModelError("You've hit your usage limit. Upgrade now"),
        llm.ModelError("You have reached the Codex usage limit."),
        llm.ModelError("You exceeded your current quota, please check your plan"),
        llm.ModelError("insufficient_quota"),
        llm.ModelError("rate_limit_exceeded"),
        llm.ModelError("usage_limit_reached"),
    ],
)
async def test_multiple_fallback(start, providers, failure, caplog):
    caplog.set_level(logging.INFO, logger="datasette_model_fallback")
    providers["alpha"].script = [[failure]]
    providers["beta"].script = [[Failure(429, "private-secret")]]
    model = await LLM(await start({"Luna": ["alpha", "beta", "gamma"]})).model("Luna")
    schema = {"type": "object"}
    image = llm.Attachment(type="image/png", content=b"image")
    response = await model.prompt(
        "private-prompt", schema=schema, attachments=[image], stream=False
    )
    assert response.resolved_model == "gamma"
    assert response.model.model_id == "Luna"
    assert await response.text() == "gamma"
    for name in ("alpha", "beta", "gamma"):
        prompt, stream, _ = providers[name].calls[0]
        assert prompt.schema == schema and prompt.attachments == [image]
        assert not stream
    assert "private-" not in caplog.text and "Fallback" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        Failure(401, "usage_limit_reached"),
        Failure(403),
        Failure(400),
        Failure(500),
        Failure(429, "invalid_api_key"),
        PermissionError("rate_limit_exceeded"),
        ValueError("usage_limit_reached"),
        TypeError("bug"),
        llm.NeedsKeyException("missing"),
        llm.ModelError("content_policy_violation"),
        llm.ModelError("invalid request"),
        RuntimeError("something threw 429"),
        llm.ModelError("unsupported option"),
    ],
)
async def test_no_unrelated_fallback(start, providers, failure):
    providers["alpha"].script = [[failure]]
    model = await LLM(await start()).model("Luna")
    with pytest.raises(type(failure)) as caught:
        await model.prompt("hi")
    assert caught.value is failure
    assert not providers["beta"].calls


async def test_exhaustion_and_zero_cooldown(start, providers):
    for name in ("alpha", "beta"):
        providers[name].script = [[Failure(429, headers={"Retry-After": "20"})]]
    model = await LLM(await start(cooldown_seconds=0)).model("Luna")
    with pytest.raises(ChainUnavailable, match="Luna.*alpha.*beta"):
        await model.prompt("one")
    assert (await model.prompt("two")).resolved_model == "alpha"


async def test_conversation_recovery(start, providers, monkeypatch):
    now = 100
    monkeypatch.setattr(routing, "time", SimpleNamespace(monotonic=lambda: now))
    providers["alpha"].script = [
        ["once"],
        [Failure(429, headers={"Retry-After": "9"})],
        ["back"],
    ]
    providers["beta"].script = [["twice"], ["third"]]
    model = await LLM(await start()).model("Luna")
    chat = model.conversation()
    assert (await chat.prompt("one", system="instructions")).resolved_model == "alpha"
    assert (await chat.prompt("two")).resolved_model == "beta"
    now += 8
    assert (await chat.prompt("three")).resolved_model == "beta"
    now += 1
    last = await chat.prompt("four")
    assert last.resolved_model == "alpha"
    assert [m.parts[0].text for m in providers["alpha"].calls[-1][0].messages] == [
        "instructions",
        "one",
        "once",
        "two",
        "twice",
        "three",
        "third",
        "four",
    ]
    assert len(chat._conversation.responses) == 4


async def test_cooldown_isolation(start, providers, monkeypatch):
    keys = {"alice": "one", "bob": "one"}

    async def secret(ds, name, actor_id):
        assert name == "CUSTOM"
        return keys[actor_id]

    monkeypatch.setattr("datasette_llm.get_secret", secret)
    providers["alpha"].needs_key = "foo"
    providers["alpha"].script = [[Failure(429)]]
    upstream = {"models": ["Luna", {"model": "alpha", "key": "CUSTOM"}, "beta"]}
    first, second = await start(upstream=upstream), await start(upstream=upstream)

    async def call(ds, actor):
        model = await LLM(ds).model("Luna", actor={"id": actor})
        return (await model.prompt("test")).resolved_model

    assert await call(first, "alice") == "beta"
    assert await call(first, "alice") == "beta"
    assert await call(first, "bob") == "alpha"
    assert await call(second, "alice") == "alpha"
    keys["alice"] = "two"
    assert await call(first, "alice") == "alpha"
    assert [c[2] for c in providers["alpha"].calls] == ["one", "one", "one", "two"]


async def test_tool_once(start, providers):
    calls = []

    def sql(query: str):
        calls.append(query)
        return "result"

    providers["alpha"].script = [
        [
            StreamEvent(type="tool_call_name", chunk="sql", tool_call_id="q1"),
            StreamEvent(
                type="tool_call_args", chunk='{"query":"select 1"}', tool_call_id="q1"
            ),
            llm.ToolCall(
                name="sql", arguments={"query": "select 1"}, tool_call_id="q1"
            ),
        ],
        [Failure(429)],
    ]
    providers["beta"].script = [["all", " done"]]
    model = await LLM(await start()).model("Luna")
    chain = model.chain("test", tools=[sql], system="do sql")
    chunks = []
    async for response in chain.responses():
        chunks.extend([chunk async for chunk in response])
    assert chunks == ["all", " done"]
    assert calls == ["select 1"]
    prompt = providers["beta"].calls[0][0]
    assert [m.role for m in prompt.messages] == ["system", "user", "assistant", "tool"]
    assert prompt.tools[0].name == "sql"
    call, result = [m.parts[0] for m in prompt.messages[-2:]]
    assert isinstance(call, ToolCallPart) and isinstance(result, ToolResultPart)
    assert call.tool_call_id == result.tool_call_id == "q1"
    assert result.output == "result"


@pytest.mark.parametrize(
    "partial",
    [
        "text",
        StreamEvent(type="tool_call_name", chunk="sql", tool_call_id="id"),
        llm.ToolCall(name="sql", arguments={}, tool_call_id="id"),
    ],
)
async def test_no_replay_after_output(start, providers, partial):
    providers["alpha"].script = [[partial, Failure(429)]]
    model = await LLM(await start()).model("Luna")
    with pytest.raises(Failure):
        async for response in model.chain("test").responses():
            async for _ in response.astream_events():
                pass
    assert not providers["beta"].calls


async def test_stream_failure_body(start, providers):
    def failed(response):
        response.response_json = {
            "error": {"code": "insufficient_quota", "message": "no credit"}
        }

    providers["alpha"].script = [[failed, llm.ModelError("no credit")]]
    model = await LLM(await start()).model("Luna")
    assert (await model.prompt("test")).resolved_model == "beta"


async def test_provider_reset_across_chains(start, providers, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(
        routing, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: now)
    )
    error = Failure(429)
    error.body = {"error": {"type": "usage_limit_reached", "resets_at": now + 600}}
    providers["alpha"].script = [[error]]
    ds = await start({"A": ["alpha", "beta"], "B": ["first", "gamma"]})
    first, second = await LLM(ds).model("A"), await LLM(ds).model("B")
    assert (await first.prompt("one")).resolved_model == "beta"
    now += 599
    assert (await second.prompt("two")).resolved_model == "gamma"
    now += 1
    assert (await second.prompt("three")).resolved_model == "alpha"
