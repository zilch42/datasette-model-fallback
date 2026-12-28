import json
import time

import llm
import pytest
from datasette.app import Datasette
from llm.parts import StreamEvent


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_USER_PATH", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_OPENAI_CODEX_AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DATASETTE_SECRETS_OPENAI_API_KEY", raising=False)
    (tmp_path / "codex_models.json").write_text(
        json.dumps({"fetched_at": time.time(), "models": []})
    )


class Provider(llm.AsyncKeyModel):
    supports_tools = supports_schema = can_stream = True
    attachment_types = frozenset({"image/png", "image/jpeg"})

    class Options(llm.Options):
        temperature: float | None = None
        max_tokens: int | None = None

    def __init__(self, name):
        self.model_id = name
        self.calls = []
        self.script = []

    async def execute(self, prompt, stream, response, conversation, key):
        self.calls.append((prompt, stream, key))
        outcome = self.script.pop(0) if self.script else [self.model_id]
        for item in outcome:
            if isinstance(item, Exception):
                raise item
            if isinstance(item, llm.ToolCall):
                response.add_tool_call(item)
            elif isinstance(item, str | StreamEvent):
                yield item
            else:
                item(response)


@pytest.fixture
def providers():
    models = {
        name: Provider(name) for name in ("alpha", "beta", "gamma", "local", "plain")
    }
    models["plain"].supports_tools = models["plain"].supports_schema = False
    models["plain"].attachment_types = set()
    models["beta"].attachment_types = {"image/png"}

    class Plugin:
        @llm.hookimpl
        def register_models(self, register):
            for model in models.values():
                register(
                    model, model, aliases=["first"] if model.model_id == "alpha" else []
                )

    plugin = Plugin()
    llm.pm.register(plugin)
    try:
        yield models
    finally:
        llm.pm.unregister(plugin)


@pytest.fixture
def start(providers):
    async def factory(chains=None, upstream=None, **kwargs):
        config = {
            "chains": {"Luna": ["alpha", "beta"]} if chains is None else chains,
            **kwargs,
        }
        ds = Datasette(
            config={
                "plugins": {
                    "datasette-model-fallback": config,
                    "datasette-llm": upstream or {},
                }
            }
        )
        await ds.invoke_startup()
        return ds

    return factory
