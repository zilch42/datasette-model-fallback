"""One logical LLM response per model call, one private response per attempt."""

import asyncio
from contextlib import aclosing
from copy import copy
from dataclasses import replace
from decimal import Decimal

import llm
from llm.parts import ReasoningPart
from pydantic import ConfigDict

from .budget import LIMIT_FIELDS, Rate
from .routing import Cooldowns, logger, quota_failure

_ORIGIN = "datasette-model-fallback"


class Router:
    def __init__(self, config, providers):
        self.config = config
        self.providers = providers
        self.members = {
            providers[name].model_id if name in providers else name
            for chain in config.chains.values()
            for name in chain
        }
        self.cooldowns = Cooldowns()


class ChainUnavailable(llm.ModelError):
    pass


def _history(messages, provider):
    # Opaque reasoning IDs/signatures can be scoped to one backend. Preserve
    # them in persisted history for recovery, but not in another backend's input.
    result = []
    for message in messages:
        parts = [
            part
            for part in message.parts
            if not isinstance(part, ReasoningPart)
            or (part.provider_metadata or {}).get(_ORIGIN, provider) == provider
        ]
        if parts:
            result.append(replace(message, parts=parts))
    return result


def _options(model, defaults, requested, rate):
    values = dict(defaults)
    fields = model.Options.model_fields
    for name, value in requested.items():
        if name in LIMIT_FIELDS and name not in fields:
            name = next((field for field in LIMIT_FIELDS if field in fields), name)
        values[name] = value
    if not isinstance(rate, Rate):
        return model.Options(**values), None

    field = rate.limit_field(model)
    if any(name in values for name in (*LIMIT_FIELDS, "extra_body") if name != field):
        raise ValueError(f"Use only {field} for metered model {model.model_id}")
    limit = values.get(field)
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError(f"{field} must be a positive integer")
    cap = min(limit or rate.max_tokens, rate.max_tokens)
    values[field] = cap
    options = model.Options(**values)
    if getattr(options, field) != cap:
        raise ValueError(f"Could not enforce {field} for {model.model_id}")
    return options, cap


def _attempt(wrapped, prompt, stream, conversation, rate):
    # Do not call model.prompt(messages=..., prompt=...) here: that API
    # appends a second copy of the current turn. Retain legacy fields too.
    model = wrapped._model
    options, cap = _options(
        model, wrapped._options, prompt.options.model_dump(exclude_unset=True), rate
    )
    inner = copy(prompt)
    inner.model = model
    inner.options = options
    inner._explicit_messages = _history(prompt.messages, model.model_id)
    if conversation is not None:
        conversation = replace(
            conversation, model=model, responses=list(conversation.responses)
        )
    return llm.AsyncResponse(
        inner,
        model,
        stream and model.can_stream,
        conversation=conversation,
        key=wrapped._key,
    ), cap


class ChainModel(llm.AsyncModel):
    class Options(llm.Options):
        # Validation belongs to the selected provider, after merging its defaults.
        model_config = ConfigDict(extra="allow")

    def __init__(self, name):
        self.model_id = name
        self.router = None

    def bind(self, router, datasette, actor, purpose):
        self.router = router
        self.datasette = datasette
        self.actor = actor
        self.purpose = purpose
        self.members = router.config.chains[self.model_id]
        models = [
            router.providers[name] for name in self.members if name in router.providers
        ]
        self.supports_tools = all(model.supports_tools for model in models)
        self.supports_schema = all(model.supports_schema for model in models)
        self.supports_conversation = all(
            model.supports_conversation for model in models
        )
        self.can_stream = all(model.can_stream for model in models)
        self.attachment_types = frozenset.intersection(
            *(frozenset(model.attachment_types) for model in models)
        )
        self._server_tools = tuple(
            tool
            for tool in models[0].supported_server_side_tools
            if all(tool in m.supported_server_side_tools for m in models[1:])
        )

    @property
    def supported_server_side_tools(self):
        return getattr(self, "_server_tools", ())

    async def _resolve(self, name):
        """Return the permitted member, or None if no plugin registers it now."""
        from datasette_llm import LLM, ModelNotFoundError

        from .registry import resolving

        known = self.router.providers.get(name)
        canonical = known.model_id if known else name
        token = resolving.set((self.datasette, canonical))
        try:
            wrapped = await LLM(self.datasette).model(
                canonical, actor=self.actor, purpose=self.purpose
            )
        except ModelNotFoundError as exc:
            # datasette-llm uses one exception type for unregistered models and
            # for policy denials. Only the message separates them, and a denial
            # must propagate.
            if str(exc).startswith("Unknown model:"):
                return None
            raise
        finally:
            resolving.reset(token)
        if wrapped.model_id != canonical or isinstance(wrapped._model, ChainModel):
            raise llm.ModelError(f"Provider {name!r} changed since startup")
        self.router.providers.setdefault(name, wrapped._model)
        return wrapped

    async def execute(self, prompt, stream, response, conversation):
        if self.router is None:
            raise llm.ModelError("Resolve chains through datasette_llm.LLM")
        budget = self.router.config.budget
        cooldowns = self.router.cooldowns
        reasons = []
        for name in self.members:
            rate = budget.rates[name] if budget else None
            # A disabled paid route must not even require its API key.
            if isinstance(rate, Rate) and not budget.monthly_usd:
                reasons.append(f"{name} over budget")
                logger.warning(
                    "Budget disabled paid provider=%s chain=%s", name, self.model_id
                )
                continue
            wrapped = await self._resolve(name)
            if wrapped is None:
                reasons.append(f"{name} not registered")
                logger.warning(
                    "Fallback chain=%s provider=%s reason=not registered",
                    self.model_id,
                    name,
                )
                continue
            context = cooldowns.context(wrapped._model, self.actor, wrapped._key)
            if cooldowns.active(context):
                reasons.append(f"{name} on cooldown")
                logger.info(
                    "Skipping chain=%s provider=%s reason=cooldown", self.model_id, name
                )
                continue

            attempt, cap = _attempt(wrapped, prompt, stream, conversation, rate)
            reservation = None
            if cap is not None:
                reservation = await asyncio.to_thread(budget.reserve, rate, cap)
                if not reservation:
                    reasons.append(f"{name} over budget")
                    logger.warning(
                        "Budget exhausted chain=%s provider=%s", self.model_id, name
                    )
                    continue

            provider = wrapped.model_id
            response.set_resolved_model(provider)
            logger.info("Selected chain=%s provider=%s", self.model_id, provider)
            emitted = False
            try:
                async with aclosing(attempt.astream_events()) as events:
                    async for event in events:
                        emitted = True
                        if event.type == "reasoning":
                            event.provider_metadata = {
                                **(event.provider_metadata or {}),
                                _ORIGIN: provider,
                            }
                        yield event
                if isinstance(
                    attempt.response_json, dict
                ) and attempt.response_json.get("error"):
                    raise llm.ModelError("Provider reported an error")
            except Exception as exc:
                failure = quota_failure(
                    exc, attempt, self.router.config.cooldown_seconds
                )
                if failure is None:
                    raise
                reason, delay = failure
                cooldowns.start(context, delay)
                if emitted or attempt._tool_calls:
                    raise
                reasons.append(f"{name} {reason}")
                logger.warning(
                    "Fallback chain=%s provider=%s reason=%s",
                    self.model_id,
                    name,
                    reason,
                )
                continue
            finally:
                inputs, outputs = attempt.input_tokens, attempt.output_tokens
                if reservation:
                    cost = await asyncio.to_thread(reservation.settle, inputs, outputs)
                    logger.info(
                        "Estimated provider=%s usd=%s", provider, Decimal(cost) / 10**12
                    )
                logger.info(
                    "Usage provider=%s input=%s output=%s", provider, inputs, outputs
                )

            # The outer LLM chain alone runs tools. Commit calls only after the
            # entire provider response succeeded, never while it is streaming.
            for call in attempt.tool_calls_or_raise():
                response.add_tool_call(call)
            response.set_usage(
                input=inputs, output=outputs, details=attempt.token_details
            )
            response.response_json = attempt.response_json
            response._prompt_json = attempt._prompt_json
            response.attachments = attempt.attachments
            return

        raise ChainUnavailable(
            f"Chain {self.model_id!r} unavailable: " + ", ".join(reasons)
        )
