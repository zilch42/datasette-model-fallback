# datasette-model-fallback

Give a Datasette model a stable name and an ordered list of async providers. For example, **Luna** can use a ChatGPT subscription first and switch to a paid API when the subscription reaches a usage limit. The next eligible call tries the preferred provider again after a cooldown.

The plugin works through [datasette-llm](https://github.com/datasette/datasette-llm). It supports Agent, enrichment jobs, SQL generation and other Datasette plugins using that interface. Agent and Codex are optional.

**Paid fallback is unlimited by default.** Configure a budget before serving requests if you want local spending controls. Check that every provider in the chain is allowed to receive your data.

## Install

Use Python 3.11 or later. From this checkout, in the same virtual environment as Datasette, run

```sh
pip install -e '.[codex]'
```

Use `pip install -e '.[codex,agent]'` to install Datasette Agent too. For other LLM providers use `pip install -e .` and install the provider plugins in the same environment.

### Credentials

- **Subscription** — Run `llm codex login` or `llm codex login --device-code` as the account running Datasette. Check with `llm codex status`. The Codex plugin can also use existing Codex CLI login data. Borrowing credentials can rotate the CLI's refresh token. See [llm-openai-codex](https://github.com/rdslw/llm-openai-codex) for login and import options. Its login is shared by the server process.
- **OpenAI API** — Use `llm keys set openai`, set `OPENAI_API_KEY` in the service environment, or configure `OPENAI_API_KEY` in Datasette Secrets. API billing is separate from the subscription.
- **Other providers** — Follow the provider's LLM instructions. Datasette-LLM resolves each member's key with the requesting actor and purpose. To use a specific Datasette secret or stored LLM key alias, put `key` on the member's model reference in `datasette-llm`. Keep keys out of chain definitions and source control.

Run `llm models list --async` to check the installed async IDs. The six IDs in the examples were registered by LLM 0.38 and llm-openai-codex 0.11.1. Registration does not establish account entitlement. Check access to each provider before relying on a chain.

## Quick start

Save this as `datasette.yaml` for a new installation. It limits the global picker to Luna and makes it the default.

```yaml
plugins:
  datasette-llm:
    default_model: Luna
    models: [Luna, codex/gpt-5.6-luna, gpt-5.6-luna]
  datasette-model-fallback:
    chains:
      Luna: [codex/gpt-5.6-luna, gpt-5.6-luna]
```

```sh
datasette serve -c datasette.yaml
```

With Agent installed, open the Agent picker and select Luna. For chat history that survives restarts, use Datasette's `--internal /private/path/internal.db` option and keep the file private.

### Existing local models and purpose defaults

[examples/datasette.yaml](examples/datasette.yaml) combines local OpenAI-compatible endpoints with all three chains. Replace the example endpoint URLs and remote model names with your own. Run it with `datasette serve -c examples/datasette.yaml`.

```yaml
plugins:
  datasette-model-fallback:
    chains:
      Luna: [codex/gpt-5.6-luna, gpt-5.6-luna]
      Terra: [codex/gpt-5.6-terra, gpt-5.6-terra]
      Sol: [codex/gpt-5.6-sol, gpt-5.6-sol]
    cooldown_seconds: 300
    hide_members: true
    only_chains: false
```

Keep existing `datasette-llm` settings, including `models`, `endpoints`, `default_model`, blocklists and `purposes`. Add the desired chain and member IDs to the relevant allowlists. With no allowlist, defining the chains alone is sufficient.

Datasette-LLM 0.3a1 combines the global and purpose-specific lists and includes configured defaults. Its filters intersect. **Both the logical model and each attempted member must be permitted.** This plugin never expands an allowlist or bypasses a blocklist. For example, within your existing `plugins.datasette-llm` section you can use

```yaml
purposes:
  agent:
    model: Luna
    models:
      - Luna
      - codex/gpt-5.6-luna
      - model: gpt-5.6-luna
        key: AGENT_OPENAI_KEY
        options:
          reasoning_effort: low
  enrichments:
    model: Terra
    models: [Terra, codex/gpt-5.6-terra, gpt-5.6-terra]
```

Here `AGENT_OPENAI_KEY` must exist in Datasette Secrets or as a stored LLM key alias. Omit `key` to use normal provider resolution. A purpose-specific endpoint must be in scope for every purpose that needs it.

- Chains accept one or more providers in order, including mixed families and members shared across chains. Use direct model IDs or installed aliases. Startup rejects chains with no known async ID, duplicate members, model name conflicts, empty lists and references to other chains, including cycles.
- If only some members are unknown, startup logs a warning and continues, because some plugins discover models over the network and lose them during an outage or expired login. Every call skips unregistered members and checks for them again, so **an unavailable subscription can move calls to a paid API**. Use the direct model ID, not an alias, for these members.
- `hide_members: true` hides members from ordinary Datasette-LLM selection, including explicit requests outside a chain. Set it to `false` to offer them independently. `only_chains: true` additionally hides all standalone models. The defaults leave unrelated models visible.
- Agent filters out models without tool support. Chains advertise the intersection of tool, schema, conversation, streaming and attachment capabilities. Use options common to all members on the chain. Put provider-specific defaults on the individual member as above. Request options override defaults and the selected adapter validates them.
- Discovery checks the logical ID. Member keys and permissions are checked lazily on each attempt, so a missing backup key does not prevent use of the primary.

## Routing and conversation safety

Each model call starts at the top of the chain. Recognized quota failures include HTTP 429, `usage_limit_reached`, `insufficient_quota`, `rate_limit_exceeded`, subscription limit messages and corresponding errors surfaced by streaming adapters. Authentication, permissions, malformed requests, unsupported options, policy errors and other failures propagate. Provider SDKs may perform their own retries before reporting an error.

With the default 300-second cooldown the next call skips an exhausted member. A provider's Retry-After or recognized reset time can change the delay. Set `cooldown_seconds: 0` to retry the preferred member on every new call. There is no polling. Cooldowns are in memory per Datasette instance, provider, actor and resolved credential context. They are shared between chains using the same member and reset on process restart. Separate workers have independent cooldowns. Requests without actor identity share the anonymous context for the same credential.

Agent persists the logical ID. Each attempt gets the complete LLM message history, including system instructions, attachments, tool calls, IDs and results. Opaque reasoning state stays with its originating model. A quota failure after SQL execution retries only the next model call with the existing result. LLM runs local tools once, outside the retry loop. After any emitted stream event or recorded tool call, a failure stops that response. Inspect partial results before manually retrying. If every member is cooling down, over budget or exhausted, the error lists each reason.

### Use from a Datasette plugin

```python
from datasette_llm import LLM


async def answer(datasette, actor, question):
    model = await LLM(datasette).model("Luna", actor=actor, purpose="agent")
    response = await model.prompt(question)
    return await response.text(), response.resolved_model
```

Omit `purpose` for global selection. Omit the ID to use the configured default. For batches, use `async with LLM(datasette).group("Terra", actor=actor, purpose="enrichments") as model:` and await each prompt. Each model call is accounted separately. Use `model.conversation()` for multi-turn exchanges. For live events, iterate `model.chain(...).responses()` and then `response.astream_events()`. Datasette-LLM 0.3a1 awaits direct prompts to completion before returning them.

## Optional monthly spending limit

See [examples/budget.yaml](examples/budget.yaml). Within `plugins.datasette-model-fallback`, add a budget alongside `chains`. These numbers are **illustrative**. Verify the provider's current prices and token limits.

```yaml
budget:
  database: ~/.local/share/datasette-model-fallback/budget.sqlite
  monthly_usd: "20.00"
  rates:
    codex/gpt-5.6-luna: free
    gpt-5.6-luna:
      input_per_million: "2.00"
      output_per_million: "10.00"
      context_window: 400000
      max_tokens: 4000
```

- Set a rate or `free` for every member. Use decimal strings, with up to six decimal places for rates. A zero-dollar limit skips metered providers. An insufficient balance skips the paid attempt and permits a later free member.
- Use a private, persistent local file outside any directory served by Datasette. The plugin never registers it as a Datasette database and refuses paths already attached at startup. Use one file for all workers sharing the limit. SQLite must support file locking.
- A single balance covers all chains, users and purposes for each UTC calendar month. Before a metered request a SQLite write transaction reserves the full configured input context plus the capped output. The example reserves $0.84 per call. A smaller requested output cap reduces the reservation. The adapter must declare `max_tokens`, `max_output_tokens` or `max_completion_tokens`.
- Reported input and output usage replace the reservation in the original month. Missing or partial usage keeps the full reservation, including failed or interrupted calls without reports. This can exhaust the budget early. The ledger stores monthly integer picodollar totals (one trillion per dollar), including outstanding reservations. It contains no credentials, actor IDs or prompts.

**This is a token-cost estimate, not a guaranteed billing ceiling.** Incorrect rates, understated context limits, adapter behavior, separate tool fees, pricing tiers, retries and inaccurate usage reports can cause differences. Use conservative rates and provider-side controls where available. Direct access to individual providers, other applications and models marked free are outside this accounting.

## Security and troubleshooting

- Treat fallback as permission to send the conversation and tool results to **every configured backend**. Restrict access to trusted actors. A shared Codex login or server key can be used by anyone permitted to invoke the chain. Configure Datasette permissions and member filters accordingly.
- Set the Python logger `datasette_model_fallback` to INFO for selection, cooldowns, token counts and cost estimates. Fallback and budget skips use WARNING. This plugin omits prompts, raw provider errors, credentials and tool output from its logs. Agent and other plugins may store conversation history separately.
- **Unknown model at startup, or `reason=not registered`** — Check the same environment's async model list, endpoint IDs and aliases. Restart after installing providers or changing chains. Subscription discovery can include IDs unavailable to your plan.
- **Model unavailable** — Check global and purpose-specific lists, blocked models, key names and actor filters. An existing conversation pinned to a concrete ID keeps that ID. Start a conversation on the logical model before relying on fallback.
- **No switch** — Check whether output already started or the provider reported a non-quota error. Only errors exposed by the adapter can be classified. A missing login or key requires credential setup.
- **Budget exhausted early** — Compare the maximum reservation with the remaining balance and check for missing usage reports. Do not delete the ledger to restart the service.

## Development

The integration targets Datasette 1.0a49, datasette-llm 0.3a1 and LLM 0.38. Tests also exercise Datasette Agent 0.8a0 and llm-openai-codex 0.11.1. LLM's registry is process-wide. Datasette startup registers logical names, and the filter binds each fresh model to the requesting instance, actor and purpose. Provider attempts use the wrapped model, key and options from Datasette-LLM. The adapter bridge depends on these versions' wrapper and prompt internals.

```sh
pip install -e '.[test,codex,agent]' build
python -m pytest -q
ruff check .
ruff format --check .
python -m build --wheel
```

Tests use isolated credentials and mocked HTTP. The base suite also runs with `pip install -e '.[test]'` in a fresh environment. Optional integration tests skip when their dependencies are absent.

Licensed under Apache 2.0.
