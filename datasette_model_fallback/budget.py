"""Durable, shared monthly token accounting. All ledger amounts are picodollars."""

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


TokenCount = Annotated[StrictInt, Field(gt=0)]
Price = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=6)]
LIMIT_FIELDS = ("max_tokens", "max_output_tokens", "max_completion_tokens")


class Rate(Settings):
    input_per_million: Price
    output_per_million: Price
    context_window: TokenCount
    max_tokens: TokenCount

    def cost(self, inputs: int, outputs: int) -> int:
        return inputs * int(self.input_per_million * 10**6) + outputs * int(
            self.output_per_million * 10**6
        )

    def limit_field(self, model) -> str:
        for name in LIMIT_FIELDS:
            if name in model.Options.model_fields:
                return name
        raise ValueError(
            f"Metered model {model.model_id!r} must declare an output limit option "
            f"({', '.join(LIMIT_FIELDS)})"
        )


class Budget(Settings):
    database: Path
    monthly_usd: Decimal = Field(ge=0, max_digits=24, decimal_places=12)
    rates: dict[str, Rate | Literal["free"]]

    def initialize(self, datasette):
        path = self.database = self.database.expanduser().resolve()
        for db in [*datasette.databases.values(), datasette.get_internal_database()]:
            if db.path and (
                Path(db.path).resolve() == path
                or (path.exists() and Path(db.path).exists() and path.samefile(db.path))
            ):
                raise ValueError(
                    "budget.database must be separate from Datasette databases"
                )
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Explicitly create with private permissions before SQLite opens it.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS fallback_months "
                "(month TEXT PRIMARY KEY, picodollars TEXT NOT NULL)"
            )

    def _adjust(self, month: str, delta: int, *, reserve: bool) -> bool:
        # BEGIN IMMEDIATE serializes the read/check/write across processes.
        # Store Python integers as text so even large overruns cannot become floats.
        with closing(sqlite3.connect(self.database, timeout=15)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT picodollars FROM fallback_months WHERE month=?", (month,)
            ).fetchone()
            total = (int(row[0]) if row else 0) + delta
            if reserve and (
                not self.monthly_usd or total > int(self.monthly_usd * 10**12)
            ):
                return False
            db.execute(
                "INSERT OR REPLACE INTO fallback_months VALUES (?, ?)",
                (month, str(total)),
            )
            return True

    def reserve(self, rate: Rate, cap: int):
        month = datetime.now(UTC).strftime("%Y-%m")
        maximum = rate.cost(rate.context_window, cap)
        if self._adjust(month, maximum, reserve=True):
            return Reservation(self, month, rate, maximum)
        return None


@dataclass(frozen=True)
class Reservation:
    budget: Budget
    month: str
    rate: Rate
    maximum: int

    def settle(self, inputs: int | None, outputs: int | None) -> int:
        # Missing reports, cancellation or a worker crash leave the debit in place.
        if any(type(n) is not int or n < 0 for n in (inputs, outputs)):
            return self.maximum
        actual = self.rate.cost(inputs, outputs)
        self.budget._adjust(self.month, actual - self.maximum, reserve=False)
        return actual
