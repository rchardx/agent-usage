# Providers and account data

[Overview](../README.md) · [Usage](usage.md) · [Accounting](accounting.md) · [Providers](providers.md)

Codex, Claude Code, and Antigravity contribute both account allowances and local
token history. pi and omp are multi-provider harnesses, not subscription accounts:
they contribute token history only and are excluded from quota reports.

Account allowances and local token history have separate scopes. Other devices
can affect account limits, while token reports only count logs available in the
selected local directories. See [Usage](usage.md#paths-and-privacy) for data paths
and [Accounting](accounting.md) for record normalization.

## Requirements and compatibility

Live adapters were verified on Linux/WSL with Codex CLI 0.160.0, Claude Code
2.1.289, Antigravity CLI (`agy`) 1.5.14, pi 1.5.2, and omp 18.20.2. Other versions
may expose different fields.
Codex and `agy` (>= 1.5.14; older CLI builds that do not handle `/usage` or
`/credits` directly in `--print` mode could invoke a model turn) must be on
`PATH` for their live account queries. Local token reports work without any of
the CLIs installed.

CI runs synthetic tests on Linux with Python 3.11 and 3.14, and on macOS and
Windows with Python 3.14. These checks do not validate live account adapters on
those platforms.

## Account data

- **Codex:** the installed CLI's App Server `account/read` and
  `account/rateLimits/read` methods. Only the recognized `codex` quota bucket
  is reported; additional buckets with unknown semantics are filtered out.
  Window duration is read from the response rather than assuming five-hour and
  weekly windows. `rateLimitResetCredits.availableCount` is authoritative even
  when reset detail rows are missing or capped.
- **pi / omp:** multi-provider harnesses without a subscription account. No
  account quota concept applies; they are excluded from quota reports, and
  selecting them for `quota` is an error. Only local token history is available.
- **Claude Code:** the client-internal `GET https://api.anthropic.com/api/oauth/usage`
  endpoint, using the existing OAuth credentials file. Missing, blank or expired
  access tokens skip the request. This internal endpoint has no public API
  guarantee. Legacy and unified allowance views are deduplicated where their
  identity and values match.
  Recognized windows are `five_hour`, `seven_day`, `seven_day_sonnet`,
  `seven_day_opus`, and the unified `session` / `weekly_all` equivalents.
  Other fields such as `iguana_necktie` are ignored, even if they contain
  utilization or reset values. Extra usage and spend balances remain supported.
- **Antigravity:** the installed `agy` CLI's non-interactive `/usage` and
  `/credits` commands (`--output-format json`), verified on `agy` 1.5.14 to
  answer directly in the CLI (`conversation_id: ""`, `num_turns: 0`,
  `usage.total_tokens: 0`) without running a model turn or creating a
  conversation; responses with non-zero turns or tokens are rejected. When
  `settings.json` exists in the configured Antigravity directory, it is passed
  via `--settings`; OAuth login state itself resides in the OS keyring.
  Recognized quota buckets are `gemini-5h`, `gemini-weekly`, `3p-5h`, and
  `3p-weekly`, converted from `remaining_fraction` to `used_percent`. Remaining
  AI credits are reported under `ai_credits`; malformed or unavailable credit
  responses emit a warning without discarding valid quota windows.
- **Credits:** provider balances, limits, usage, enabled status, and unlimited
  status remain separate. Numeric values are retained in provider units with
  `provider_units_unverified` until their scale is verified. No currency conversion
  or subscription-cost estimate is inferred. A missing balance is not zero;
  `hasCredits: false` alone does not establish a disabled billing feature.
- **Reset:** automatic window reset times and consumable reset allowances are
  distinct. Reset expiry details are displayed when returned. Missing reset
  information means "not reported", not "no resets left".

The same recognition rules apply to terminal output, JSON, and cached snapshots.
Unknown allowance windows and credit buckets are omitted rather than guessed
from their identifiers or provider-supplied names. Recognized items have readable
`label` values; JSON retains their `bucket` identifiers for machine use.

## Status, caching and authentication

Account results include their source, observation time, age, and one of `ok`,
`cached`, `stale`, or `unavailable`. Queries run concurrently with bounded
timeouts. A failed refresh can return the last matching snapshot marked `stale`
and accompanied by the error. A past reset timestamp is displayed as such; the
tool does not manufacture a new zero-usage window. There is no automatic retry
loop when a provider rate-limits queries.

Quota caches are tied to the credentials file's location and metadata to avoid
reusing a snapshot after an account switch. Without file-backed credentials,
account caching is disabled (including Antigravity, which stores OAuth sessions
in the OS keyring). Claude OS-keychain credentials and automatic OAuth refresh
are not implemented; refresh an expired login using Claude Code. Codex and
Antigravity manage their own authentication through `codex` and `agy`.

### Non-subscription and API-key modes

Standard API keys, custom gateways, and cloud-provider credentials (such as
Google Cloud Vertex AI, Amazon Bedrock, or Anthropic Foundry) do not have
subscription quota windows, and inference keys do not expose billing balances.
When Codex (`OPENAI_API_KEY`, `CODEX_API_KEY`, `auth.json` API keys, or a
non-OpenAI `model_provider` in `config.toml`), Claude Code
(`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `settings.json` environment or
`apiKeyHelper`, or `CLAUDE_CODE_USE_VERTEX` / `CLAUDE_CODE_USE_BEDROCK` /
`CLAUDE_CODE_USE_FOUNDRY`), or Antigravity (`modelProvider: "gemini"` with
`GEMINI_API_KEY` and optional `GOOGLE_GEMINI_BASE_URL`, `gcp` project settings,
`auth.type` `gemini-api-key` / `agent-platform`, `AGY_ADC_AUTH`,
`GOOGLE_GENAI_USE_VERTEXAI`, or `enableAdc`) uses non-subscription
authentication:

- Account status remains `unavailable` with `error: null`, the detected
  `auth_mode` (`apiKey`, `api_key`, `customGateway`, `gcp`, `vertex`,
  `amazonBedrock`, `bedrock`, or `foundry`), and an explanatory warning.
- Active API-key or cloud overrides bypass cached subscription snapshots and
  skip OAuth usage requests. Credential values and `apiKeyHelper` commands are
  never read into reports or executed.
- Terminal panels report the active non-subscription mode instead of a missing
  login error, while local token reports and API cost estimates track usage.

## References

- [Codex App Server](https://learn.chatgpt.com/docs/app-server)
- [Claude status-line fields](https://code.claude.com/docs/en/statusline)
- [Claude prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
