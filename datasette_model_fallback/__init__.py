"""Datasette hooks for logical model discovery and request binding."""

from datasette import hookimpl


@hookimpl(tryfirst=True)
def startup(datasette):
    raw = datasette.plugin_config("datasette-model-fallback")
    if raw is None:
        return

    async def initialize():
        import asyncio
        import sqlite3

        from .config import Config
        from .models import Router
        from .registry import names

        try:
            config = Config.model_validate(raw)
            providers = await asyncio.to_thread(config.validate_models, datasette)
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise ValueError(f"datasette-model-fallback: {exc}") from exc
        datasette._model_fallback = Router(config, providers)
        names[datasette] = tuple(config.chains)

    return initialize


@hookimpl
def llm_filter_models(datasette, models, actor, purpose):
    from .models import ChainModel
    from .registry import resolving

    router = getattr(datasette, "_model_fallback", None)
    visible = []
    for model in models:
        name = model.model_id
        if isinstance(model, ChainModel):
            # LLM builds a fresh registry per lookup. Bind only that instance.
            if router is None or name not in router.config.chains:
                continue
            model.bind(router, datasette, actor, purpose)
        elif (
            router
            and resolving.get() != (datasette, name)
            and (
                router.config.only_chains
                or (router.config.hide_members and name in router.members)
            )
        ):
            continue
        visible.append(model)
    return visible
