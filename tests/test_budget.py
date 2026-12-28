import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest
from datasette.app import Datasette
from datasette_llm import LLM

from datasette_model_fallback import budget
from datasette_model_fallback.models import ChainUnavailable


@pytest.fixture
def limits(tmp_path):
    # $1 for the entire context and $1 for the output cap.
    return {
        "database": str(tmp_path / "private" / "ledger.db"),
        "monthly_usd": "2",
        "rates": {
            "alpha": {
                "input_per_million": "10",
                "output_per_million": "100",
                "context_window": 100000,
                "max_tokens": 10000,
            },
            "beta": "free",
        },
    }


def ledger(limits):
    with closing(sqlite3.connect(limits["database"])) as db:
        return dict(db.execute("select month,picodollars from fallback_months"))


@pytest.mark.parametrize(
    "bad",
    [
        {"monthly_usd": "-1"},
        {"rates": {"alpha": "free"}},
        {"rates": {"alpha": "gratis"}},
        {"monthly_usd": "NaN"},
        {"rates": {"alpha": {}}},
    ],
)
async def test_bad_budget(start, limits, bad):
    with pytest.raises(ValueError, match="budget"):
        await start(budget={**limits, **bad})


async def test_public_database_rejected(tmp_path, limits):
    path = tmp_path / "public.db"
    path.touch()
    limits["database"] = str(path)
    ds = Datasette(
        files=[str(path)],
        config={
            "plugins": {
                "datasette-model-fallback": {
                    "chains": {"Test": ["gpt-4o"]},
                    "budget": {**limits, "rates": {"gpt-4o": "free"}},
                }
            }
        },
    )
    with pytest.raises(ValueError, match="separate"):
        await ds.invoke_startup()


async def test_zero_limit(start, limits, providers):
    providers["alpha"].needs_key = "disabled-key"
    limits["monthly_usd"] = "0"
    ds = await start(budget=limits)
    assert "ledger" not in ds.databases
    model = await LLM(ds).model("Luna")
    assert (await model.prompt("free")).resolved_model == "beta"
    assert not providers["alpha"].calls


async def test_shared_persistent_limit(start, limits, providers):
    def report(response):
        response.set_usage(input=20, output=3)

    providers["alpha"].script = [[report, "hello"]]
    ds = await start({"One": ["alpha"], "Two": ["alpha", "beta"]}, budget=limits)
    first = await LLM(ds).model("One", purpose="agent")
    response = await first.prompt("test", max_tokens=90000)
    assert response.resolved_model == "alpha"
    assert response.input_tokens == 20 and response.output_tokens == 3
    assert providers["alpha"].calls[0][0].options.max_tokens == 10000
    assert list(ledger(limits).values()) == ["500000000"]
    second = await LLM(ds).model("Two", purpose="enrichments")
    assert (await second.prompt("test")).resolved_model == "beta"
    restarted = await start(budget=limits)
    third = await LLM(restarted).model("Luna")
    assert (await third.prompt("test")).resolved_model == "beta"
    with pytest.raises(ChainUnavailable, match="over budget"):
        await first.prompt("test")
    assert len(providers["alpha"].calls) == 1


async def test_concurrent_reservations_and_missing_usage(start, limits, providers):
    models = [await LLM(await start(budget=limits)).model("Luna") for _ in range(2)]
    responses = await asyncio.gather(*(models[i % 2].prompt("test") for i in range(12)))
    assert [r.resolved_model for r in responses].count("alpha") == 1
    assert len(providers["beta"].calls) == 11
    assert list(ledger(limits).values()) == ["2000000000000"]


async def test_month_and_reduced_cap(start, limits, providers, monkeypatch):
    instant = datetime(2025, 12, 31, 23, 59, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(tz):
            assert tz is UTC
            return instant

    monkeypatch.setattr(budget, "datetime", Clock)
    limits["monthly_usd"] = "1.01"
    model = await LLM(await start(budget=limits)).model("Luna")
    for month in (12, 1):
        assert instant.month == month
        assert (await model.prompt("test", max_tokens=100)).resolved_model == "alpha"
        assert (await model.prompt("test", max_tokens=100)).resolved_model == "beta"
        instant = datetime(2026, 1, 1, tzinfo=UTC)
    assert providers["alpha"].calls[0][0].options.max_tokens == 100
    assert ledger(limits) == {"2025-12": "1010000000000", "2026-01": "1010000000000"}
