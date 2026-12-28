⸻

Build a Datasette plugin called datasette-model-fallback

Objective

Create a production-quality Python plugin for Datasette that provides configurable model fallback chains through datasette-llm.

The primary use case is using a ChatGPT Codex subscription first, automatically switching to a paid OpenAI API model when subscription usage limits are reached, and returning to the subscription when available again.

The plugin should work with any Datasette plugin using datasette-llm, including Datasette Agent, enrichments and SQL generation.

Datasette Agent must be an optional dependency.

1. User experience

Users should see logical model names in their existing model pickers.

Visible model	Primary provider	Fallback provider
Luna	codex/gpt-5.6-luna	gpt-5.6-luna
Terra	codex/gpt-5.6-terra	gpt-5.6-terra
Sol	codex/gpt-5.6-sol	gpt-5.6-sol

Existing independently configured models should remain available.

For example, the model picker might contain:

Luna
Terra
Sol
Local Qwen
Local Gemma
Local Llama

The underlying Codex and API models should be hidden by default.

Users should be able to select a logical model and continue using it without worrying about which provider is currently serving the request.

2. Configuration

Use standard datasette.yaml plugin configuration.

Example:

plugins:
  datasette-model-fallback:
    chains:
      Luna:
        - codex/gpt-5.6-luna
        - gpt-5.6-luna

      Terra:
        - codex/gpt-5.6-terra
        - gpt-5.6-terra

      Sol:
        - codex/gpt-5.6-sol
        - gpt-5.6-sol

    cooldown_seconds: 300
    hide_members: true
    only_chains: false

Requirements:

* Support arbitrary chain names.
* Support an arbitrary number of providers in a chain.
* Try providers in configuration order.
* Support different model families and providers within the same chain.
* Allow a provider to participate in multiple chains.
* Allow configuration without any spending limits.
* Validate configuration at startup.
* Reject empty chains, duplicate members, circular references and conflicting model names.
* Produce actionable configuration errors.

Do not hardcode Codex, OpenAI or the example model names into the routing implementation.

Verify actual available model identifiers against the installed provider plugins.

3. Integration with datasette-llm

Inspect the current source code and plugin hooks for:

* datasette
* datasette-llm
* llm
* datasette-agent
* llm-openai-codex
* Other relevant installed LLM provider plugins

Use existing extension mechanisms wherever possible.

Register logical chains as first-class async LLM models that Datasette can discover and use.

The following should work:

from datasette_llm import LLM

model = await LLM(datasette).model(
    "Luna",
    actor=actor,
    purpose="agent",
)

response = await model.prompt("Hello")

And:

model = await LLM(datasette).model(
    "Terra",
    actor=actor,
    purpose="enrichments",
)

And:

model = await LLM(datasette).model("Sol")

Support:

* Direct prompts
* Conversations
* Streaming responses
* Tool calling
* Multi-step tool chains
* Structured output and JSON schemas
* Attachments where supported
* Grouped prompts and batch operations
* Calls with or without a purpose

Preserve the requesting actor, purpose, permissions, API key resolution and provider-specific model options.

Do not require modifications to Datasette Agent or other consuming plugins.

Avoid monkey-patching upstream libraries.

4. Existing model allowlists

This is an important requirement.

I already have locally hosted models configured in my Datasette model allowlist. These models should continue to work independently without needing a fallback chain.

The plugin should:

* Preserve existing model allowlists.
* Preserve existing purpose-specific model defaults.
* Preserve existing local and custom endpoint configurations.
* Support logical chain names in allowlists.
* Hide underlying chain members from model pickers by default.
* Never hide unrelated models simply because fallback chains are configured.
* Continue enforcing blocked models and actor permissions.

Example combined configuration:

plugins:
  datasette-llm:
    models:
      - local-qwen
      - local-gemma
      - local-llama

    purposes:
      agent:
        model: Luna
        models:
          - Luna
          - Terra
          - Sol
          - codex/gpt-5.6-luna
          - gpt-5.6-luna
          - codex/gpt-5.6-terra
          - gpt-5.6-terra
          - codex/gpt-5.6-sol
          - gpt-5.6-sol

      enrichments:
        model: Terra
        models:
          - Terra
          - codex/gpt-5.6-terra
          - gpt-5.6-terra

  datasette-model-fallback:
    chains:
      Luna:
        - codex/gpt-5.6-luna
        - gpt-5.6-luna
      Terra:
        - codex/gpt-5.6-terra
        - gpt-5.6-terra
      Sol:
        - codex/gpt-5.6-sol
        - gpt-5.6-sol

    hide_members: true
    only_chains: false

Adapt this example to the actual current datasette-llm configuration format if necessary.

Ideally, configuring a chain should avoid unnecessary duplication of its members in configuration, provided this can be achieved without bypassing upstream access controls.

5. Mid-conversation fallback

This is essential.

Datasette Agent may pin a conversation to a model ID. The pinned ID should be the logical model name, such as Luna.

The underlying provider can change independently during the conversation.

Example:

User selects Luna

Turn 1 → Codex Luna
Turn 2 → Codex Luna
Turn 3 → Codex Luna returns usage-limit error
       → Automatically retry using API Luna
Turn 4 → API Luna
Turn 5 → Codex Luna becomes available again
       → Resume using Codex Luna

Preserve:

* System prompts
* Previous user messages
* Assistant messages
* Tool definitions
* Tool calls and their identifiers
* Tool results
* Conversation history
* Relevant model options
* Compatible attachments and provider metadata

Use the LLM library’s canonical message representation wherever possible.

Fallback must also work between individual model calls within a single Agent turn.

For example:

Codex requests a SQL tool call
Datasette executes the SQL tool
Codex hits its usage limit
API receives the conversation and SQL result
API completes the answer

The SQL tool must execute exactly once.

Never automatically replay completed tools or duplicate side effects.

If a provider fails after response content or tool-call events have already been emitted, stop that response safely. Do not silently replay partial output.

6. Fallback conditions

Automatically advance to the next provider for recognized quota and usage-limit errors.

Handle, where applicable:

* HTTP 429
* usage_limit_reached
* insufficient_quota
* rate_limit_exceeded
* Recognized Codex subscription usage-limit messages
* Equivalent errors returned through streaming events

Inspect how installed provider plugins actually expose these errors.

Do not automatically fall back on:

* Invalid credentials
* Authentication failures
* Permission errors
* Invalid requests
* Unsupported model options
* Content policy errors
* Programming errors

Avoid unexpected paid API usage caused by unrelated failures.

If every provider is exhausted, return a clear error describing why the chain is unavailable.

7. Cooldowns and recovery

When a provider reports a usage limit, temporarily skip it.

Default configuration:

cooldown_seconds: 300

Requirements:

* Avoid retrying an exhausted subscription on every message.
* Automatically retry the preferred provider once the cooldown expires.
* Respect reliable provider-supplied reset timestamps or retry-after information where appropriate.
* Allow a cooldown of zero.
* Avoid unnecessary background polling.
* Isolate cooldowns appropriately by Datasette instance, provider, actor and credential context.
* Avoid leaking one user’s quota state into another user’s requests.

An in-memory cooldown implementation is acceptable initially.

8. Optional API spending limits

Support optional spending limits in USD for paid providers.

Example configuration:

plugins:
  datasette-model-fallback:
    chains:
      Luna:
        - codex/gpt-5.6-luna
        - gpt-5.6-luna

    budget:
      database: /var/lib/datasette-private/fallback.db
      monthly_usd: "20.00"

      rates:
        codex/gpt-5.6-luna: free

        gpt-5.6-luna:
          input_per_million: "2.00"
          output_per_million: "10.00"
          context_window: 400000
          max_tokens: 4000

These prices and token limits are illustrative. Do not assume they are current provider prices.

Requirements:

* Spending limits are optional.
* A missing budget means unlimited fallback.
* A zero-dollar budget prevents paid fallback.
* Subscription and local providers can be marked free.
* Allow different prices for different models.
* Account for input and output tokens.
* Use decimal or integer monetary arithmetic.
* Persist usage in SQLite across restarts.
* Share the budget across all chains and Datasette purposes.
* Reset accounting by calendar month in UTC.
* Prevent concurrent requests from spending the same remaining budget.
* Reserve an appropriate maximum cost before submitting a paid request.
* Reconcile reservations against reported usage.
* Handle missing usage information conservatively.
* Enforce an output token limit on metered providers.
* Skip a paid provider when insufficient budget remains.
* Continue to any available subsequent free provider.
* Avoid exposing the accounting database through Datasette’s public database interface.

When a budget is enabled, require explicit pricing or a free designation for every chain member.

Document the limitations of token-based spending estimates. Avoid claiming a guaranteed billing ceiling when actual provider billing cannot be fully controlled.

9. Provider authentication

Reuse the existing LLM provider integrations.

For Codex subscription access, investigate:

llm-openai-codex

For paid API access, use the standard OpenAI integration provided by LLM.

Support authentication through:

* Existing Codex subscription login
* Existing LLM stored keys
* Environment variables
* Datasette Secrets
* Datasette-LLM model-specific key configuration

Do not implement a custom OAuth flow if an existing provider plugin handles it.

Never store raw credentials in the fallback configuration or accounting database.

10. Capabilities and model options

A fallback chain should advertise capabilities supported by all its members.

For example:

* A chain where all providers support tools can be used by Agent.
* A chain containing a text-only provider can still be used for non-Agent purposes.
* Structured output should be advertised when supported across the chain.
* Attachment support should reflect compatible attachment types.

Preserve backend-specific default options and merge compatible request options appropriately.

11. Observability

Provide useful logging for:

* Selected logical model
* Actual underlying provider
* Fallback events
* Fallback reason
* Cooldown start and expiry
* Token usage
* Estimated API expenditure
* Budget exhaustion

Where supported, expose the actual resolved provider through:

response.resolved_model

Do not log prompts, conversation contents, credentials or sensitive tool results by default.

12. Testing

Use pytest and pytest-asyncio.

Tests must run offline without real API spending or live subscription credentials.

Include tests for:

* Configuration validation.
* Model registration.
* Logical model discovery.
* Existing local model visibility.
* Hidden chain members.
* Optional visible chain members.
* Purpose-specific allowlists and defaults.
* Actor-specific credential resolution.
* Blocked providers.
* Successful primary provider execution.
* Automatic fallback on HTTP 429.
* Codex usage-limit messages.
* Multiple sequential fallbacks.
* Mid-conversation switching.
* Conversation history preservation.
* Tool execution exactly once.
* Fallback after tool execution.
* Streaming response handling.
* No retry after partial output.
* Authentication failures.
* Cooldown expiry and recovery.
* All providers exhausted.
* Grouped enrichment prompts.
* Structured output.
* Text-only providers.
* Persistent spending limits.
* Concurrent budget reservations.
* Missing usage reports.
* Shared spending across purposes.
* Operation without Datasette Agent installed.

Include at least one integration test using the actual Datasette Agent conversation persistence mechanism and real LLM provider adapters, mocking the HTTP transport to simulate a successful first turn followed by a Codex HTTP 429 and successful paid API fallback.

13. Repository structure

Create a normal installable Python package.

datasette-model-fallback/
├── datasette_model_fallback/
│   ├── __init__.py
│   ├── config.py
│   ├── models.py
│   ├── routing.py
│   └── budget.py
├── tests/
├── examples/
│   └── datasette.yaml
├── .github/
│   └── workflows/
│       └── test.yml
├── .gitignore
├── LICENSE
├── README.md
└── pyproject.toml

Adjust the internal structure if a simpler implementation is appropriate.

Use:

* Python 3.11+
* Standard Datasette plugin entry points
* Modern Python packaging
* Async-compatible implementation
* Ruff for formatting and linting
* GitHub Actions for automated tests

14. Documentation

Include a comprehensive README covering:

* Installation.
* Minimal configuration.
* Codex subscription setup.
* OpenAI API setup.
* Configuring Luna, Terra and Sol.
* Combining fallback chains with existing local models.
* Purpose-specific defaults.
* Spending limits and pricing.
* Cooldown behavior.
* Mid-conversation switching.
* Security considerations.
* Troubleshooting.
* Using chains from another Datasette plugin.

Include working example configuration files.

15. Previously verified implementation approach

An earlier prototype successfully implemented these features using:

Package	Tested version
Datasette	1.0a49
datasette-llm	0.3a1
datasette-agent	0.7a1
llm	0.38
llm-openai-codex	0.11.1

That prototype passed 23 offline tests.

Its architecture used:

* A Datasette startup hook to register logical model names.
* An LLM register_models hook for virtual async models.
* The Datasette-LLM llm_filter_models hook for visibility and request context.
* A custom llm.AsyncModel implementation for routing.
* LLM(datasette).model() for resolving underlying providers.
* Separate llm.AsyncResponse instances for individual provider attempts.
* Canonical prompt messages for preserving conversation history.
* SQLite transactions for atomic spending reservations.
* Context variables for internal provider resolution.

Use this as a starting point. Inspect current upstream implementations and improve the architecture where appropriate.

16. Completion criteria

Implement the complete plugin in this repository.

Run the tests, fix failures, verify installation, and build a wheel.

Do not stop at a design document or implementation plan.

The finished plugin should be usable with:

pip install -e '.[codex]'

And:

datasette serve -c datasette.yaml

The most important acceptance criterion is that I can start a Datasette Agent conversation using Luna, exhaust my Codex subscription allowance halfway through, and continue the same conversation using the paid API without losing history, manually switching models, or exceeding my configured spending allowance.