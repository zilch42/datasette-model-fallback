import llm
import pytest
from datasette import hookimpl
from datasette.app import Datasette
from datasette.plugins import pm
from datasette_llm import LLM, ModelNotFoundError


@pytest.mark.parametrize(
    ("chains", "error"),
    [
        ({}, "chains"),
        ({"": ["alpha"]}, "chains"),
        ({"Luna": []}, "Luna"),
        ({"Luna": ["unknown"]}, "Unknown async"),
        ({"Luna": ["alpha", "alpha"]}, "Duplicate"),
        ({"Luna": ["alpha", "first"]}, "Duplicate"),
        ({"Luna": ["Luna"]}, "circular"),
        ({"Luna": ["Terra"], "Terra": ["Luna"]}, "circular"),
        ({"first": ["beta"]}, "conflict"),
        ({"local": ["beta"]}, "conflict"),
    ],
)
async def test_config(start, chains, error):
    with pytest.raises(ValueError, match=error):
        await start(chains)


@pytest.mark.parametrize(
    "bad", [{"cooldown_seconds": -1}, {"hide_members": "no"}, {"budegt": {}}]
)
async def test_invalid_setting(start, bad):
    with pytest.raises(ValueError, match="datasette-model-fallback"):
        await start(**bad)


async def ids(ds, **kwargs):
    return [model.model_id for model in await LLM(ds).models(**kwargs)]


async def test_discovery_and_isolation(start):
    ds = await start({"Night sky": ["first", "beta"]})
    assert isinstance(llm.get_async_model("Night sky"), llm.AsyncModel)
    visible = await ids(ds)
    assert {"Night sky", "local", "gamma"} <= set(visible)
    assert not {"alpha", "beta"} & set(visible)
    with pytest.raises(ModelNotFoundError):
        await LLM(ds).model("first")
    other = Datasette()
    await other.invoke_startup()
    assert "Night sky" not in await ids(other)
    assert "alpha" in await ids(other)
    third = await start({"Night sky": ["gamma"]}, only_chains=True)
    assert await ids(third) == ["Night sky"]
    for instance, expected in [(third, "gamma"), (ds, "alpha")]:
        model = await LLM(instance).model("Night sky")
        assert (await model.prompt("test")).resolved_model == expected


async def test_show_members(start):
    ds = await start(hide_members=False)
    assert {"alpha", "beta", "Luna", "local"} <= set(await ids(ds))


async def test_allowlists_and_defaults(start):
    endpoint = {"model": "custom", "api_base": "http://localhost:9999/v1"}
    ds = await start(
        {"A": ["alpha"], "B": ["custom"]},
        upstream={
            "models": ["local", endpoint],
            "default_model": "local",
            "purposes": {
                "agent": {"model": "A", "models": ["alpha"]},
                "enrichments": {"model": "B", "models": ["custom"]},
            },
        },
    )
    assert await ids(ds) == ["local"]
    assert await ids(ds, purpose="agent") == ["A", "local"]
    assert await ids(ds, purpose="enrichments") == ["B", "local"]
    assert (await LLM(ds).model(purpose="enrichments")).model_id == "B"
    assert (await LLM(ds).model()).model_id == "local"
    with pytest.raises(ModelNotFoundError):
        await LLM(ds).model("A", purpose="enrichments")
    assert (
        await (await LLM(ds).model(purpose="agent")).prompt("test")
    ).resolved_model == "alpha"


@pytest.mark.parametrize(
    "upstream",
    [
        {"blocked_models": ["first"]},
        {"purposes": {"agent": {"blocked_models": ["alpha"]}}},
        {"models": ["Luna", "beta"]},
    ],
)
async def test_member_authorization(start, providers, upstream):
    ds = await start(upstream=upstream)
    model = await LLM(ds).model("Luna", purpose="agent")
    with pytest.raises(ModelNotFoundError):
        await model.prompt("stop")
    assert not providers["alpha"].calls and not providers["beta"].calls


@pytest.mark.parametrize("missing_at_startup", [True, False])
async def test_unregistered_member(start, providers, caplog, missing_at_startup):
    """A provider whose model discovery fails is skipped until it returns."""
    alpha = providers.pop("alpha")
    if not missing_at_startup:
        providers["alpha"] = alpha
    ds = await start()
    assert ("Unknown async model 'alpha'" in caplog.text) == missing_at_startup
    providers.pop("alpha", None)

    async def resolved():
        model = await LLM(ds).model("Luna")
        return (await model.prompt("test")).resolved_model

    assert await resolved() == "beta"
    assert "provider=alpha reason=not registered" in caplog.text
    providers["alpha"] = alpha
    assert "alpha" not in await ids(ds)
    assert await resolved() == "alpha"


async def test_actor_policy(start, providers):
    class Policy:
        @hookimpl
        def llm_filter_models(self, models, actor, purpose):
            if actor == {"id": "guest"} and purpose == "agent":
                return [model for model in models if model.model_id != "beta"]

    plugin = Policy()
    pm.register(plugin)
    try:
        ds = await start()
        providers["alpha"].script = [[llm.ModelError("usage_limit_reached")]]
        model = await LLM(ds).model("Luna", actor={"id": "guest"}, purpose="agent")
        with pytest.raises(ModelNotFoundError):
            await model.prompt("test")
        assert not providers["beta"].calls
    finally:
        pm.unregister(plugin)


async def test_capabilities(start):
    ds = await start({"Rich": ["alpha", "beta"], "Text": ["alpha", "plain"]})
    models = {m.model_id: m for m in await LLM(ds).models()}
    assert models["Rich"].supports_tools and models["Rich"].supports_schema
    assert models["Rich"].attachment_types == {"image/png"}
    assert not models["Text"].supports_tools and not models["Text"].supports_schema
    assert not models["Text"].attachment_types
    text = await LLM(ds).model("Text")
    assert await (await text.prompt("test")).text() == "alpha"
    with pytest.raises(ValueError, match="schemas"):
        await text.prompt("test", schema={"type": "object"})


async def test_endpoint_execution(start, httpx_mock):
    ds = await start(
        {"Custom": ["my-local"]},
        upstream={
            "endpoints": [
                {
                    "model": "my-local",
                    "model_name": "qwen",
                    "api_base": "http://localhost:9999/v1",
                    "can_stream": False,
                }
            ]
        },
    )
    httpx_mock.add_response(
        json={
            "id": "fake",
            "model": "qwen",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "hi"}}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )
    response = await (await LLM(ds).model("Custom")).prompt("test")
    assert await response.text() == "hi"
    assert (
        str(httpx_mock.get_request().url) == "http://localhost:9999/v1/chat/completions"
    )


async def test_examples(tmp_path, monkeypatch):
    from pathlib import Path

    import yaml

    pytest.importorskip("llm_openai_codex")
    monkeypatch.setenv("HOME", str(tmp_path))
    examples = Path(__file__).parent.parent / "examples"
    ds = Datasette(config=yaml.safe_load((examples / "datasette.yaml").read_text()))
    await ds.invoke_startup()
    local = ["local-qwen", "local-gemma", "local-llama"]
    assert await ids(ds) == local
    assert await ids(ds, purpose="agent") == ["Luna", "Terra", "Sol", *local]
    assert await ids(ds, purpose="enrichments") == ["Terra", *local]
    limited = Datasette(config=yaml.safe_load((examples / "budget.yaml").read_text()))
    await limited.invoke_startup()
    assert await ids(limited) == ["Luna"]
