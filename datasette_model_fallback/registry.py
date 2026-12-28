"""Bridge LLM's process-wide registry and Datasette's per-instance config."""

from contextvars import ContextVar
from weakref import WeakKeyDictionary

import llm

from .models import ChainModel

# Store names only. Never retain an app, credentials or actors in LLM's registry.
names = WeakKeyDictionary()
resolving = ContextVar("fallback_member", default=None)


class AsyncOnly(llm.Model):
    """LLM's register() requires a synchronous ID holder even for async models."""

    def __init__(self, name):
        self.model_id = name

    def execute(self, *args, **kwargs):
        raise llm.ModelError("Use this chain through datasette_llm.LLM")


@llm.hookimpl(trylast=True)
def register_models(register, model_aliases):
    taken = {
        token
        for entry in model_aliases
        for token in (entry.model.model_id, *entry.aliases)
    }
    for group in list(names.values()):
        for name in group:
            if name not in taken:
                register(AsyncOnly(name), ChainModel(name))
                taken.add(name)
