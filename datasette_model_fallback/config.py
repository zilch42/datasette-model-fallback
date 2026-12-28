from typing import Annotated

import llm
from pydantic import Field, StrictBool, StringConstraints

from .budget import Budget, Rate, Settings

Name = Annotated[str, StringConstraints(pattern=r"^\S(?:.*\S)?$")]


class Config(Settings):
    chains: dict[Name, Annotated[list[Name], Field(min_length=1)]] = Field(min_length=1)
    cooldown_seconds: float = Field(default=300, ge=0, strict=True, allow_inf_nan=False)
    hide_members: StrictBool = True
    only_chains: StrictBool = False
    budget: Budget | None = None

    def validate_models(self, datasette):
        from datasette_llm.model_lookup import iter_model_refs
        from datasette_llm.model_refs import ModelReference
        from datasette_llm.web_config import effective_config

        from .models import ChainModel

        providers = {}
        taken = set()
        for entry in llm.get_models_with_aliases():
            if isinstance(entry.async_model, ChainModel):
                continue
            names = [entry.model.model_id, *entry.aliases]
            taken.update(names)
            if entry.async_model:
                providers.update(dict.fromkeys(names, entry.async_model))
        endpoints = {}
        for raw in iter_model_refs(effective_config(datasette)):
            ref = ModelReference.parse(raw)
            if not ref.api_base:
                continue
            if ref.model in taken or (
                ref.model in endpoints
                and endpoints[ref.model] != ref.endpoint_identity()
            ):
                raise ValueError(f"Conflicting endpoint ID {ref.model!r}")
            endpoints[ref.model] = ref.endpoint_identity()
            providers[ref.model] = ref.create_model(ref.key)

        conflicts = self.chains.keys() & (taken | endpoints.keys())
        if conflicts:
            raise ValueError(
                f"Chain names conflict with models or aliases: {sorted(conflicts)}"
            )

        rates_by_id = {}
        for name, members in self.chains.items():
            seen = set()
            for member in members:
                if member in self.chains:
                    raise ValueError(
                        f"Chain {name!r} refers to chain {member!r}. Use provider IDs "
                        "directly to avoid nested or circular references."
                    )
                if member not in providers:
                    raise ValueError(
                        f"Unknown async model {member!r} in {name!r}. Install its LLM "
                        "plugin or define a datasette-llm endpoint."
                    )
                model = providers[member]
                if model.model_id in seen:
                    raise ValueError(f"Duplicate member {member!r} in {name!r}")
                seen.add(model.model_id)
                if self.budget:
                    rate = self.budget.rates.get(member)
                    if rate is None:
                        raise ValueError(
                            f"Set budget.rates[{member!r}] to prices or 'free'"
                        )
                    if rates_by_id.setdefault(model.model_id, rate) != rate:
                        raise ValueError(
                            f"Conflicting budget rates for aliases of {model.model_id!r}"
                        )
                    if isinstance(rate, Rate):
                        rate.limit_field(model)
        if self.budget:
            self.budget.initialize(datasette)
        return {
            name: providers[name]
            for members in self.chains.values()
            for name in members
        }
