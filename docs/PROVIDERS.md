# Provider behavior and official sources

Provider rules change. Treat this document as the v0.2.0 adapter contract and consult the
linked official documentation before relying on a new limit type. No provider behavior is
inferred solely from an HTTP 429. All examples and tests use fake credentials; normal
verification makes no provider calls.

## GitHub

The local official GitHub MCP server accepts a PAT as `GITHUB_PERSONAL_ACCESS_TOKEN`. Install
and pin the official server separately; the example uses its `stdio` command. Guided setup can
also discover an existing launch definition without copying its environment values.

GitHub REST primary limits are time windows (commonly hourly), and secondary limits are also
temporary. They are not monthly key quotas. The adapter therefore maps documented primary
and secondary 403/429 responses to `rate_limited`, using `Retry-After` or the epoch
`x-ratelimit-reset` when available. An unrelated 403 permission denial is not rotated.

`mkr check github` calls `GET https://api.github.com/rate_limit`. A core bucket with zero
remaining produces a temporary cooldown. GitHub says response headers are authoritative if
they disagree with the endpoint, so header-derived runtime observations take precedence when
an upstream server preserves them.

Sources:

- [GitHub MCP server](https://github.com/github/github-mcp-server)
- [REST API rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
- [Rate limit endpoint](https://docs.github.com/en/rest/rate-limit/rate-limit)

### Setup

Export `GITHUB_TOKEN_1` and `GITHUB_TOKEN_2`, install the server, then run `mkr setup` or use
`examples/github.yaml`. If a custom launch uses Docker and needs nonstandard configuration,
add variables such as `DOCKER_HOST` or `DOCKER_CONFIG` to `server.inherit_env`.

Tokens for the same user/account can share limits. Rotation cannot bypass GitHub's global,
account, IP, or secondary limits; use normal backoff and respect provider terms.

## OpenRouter

The example uses the third-party [`th3nolo/openrouter-mcp`](https://github.com/th3nolo/openrouter-mcp)
stdio server, which reads `OPENROUTER_API_KEY`. This server is a sample integration, not a
runtime dependency of MCP Key Rotator.

OpenRouter distinguishes:

- **402 credit limits:** account balance, key credit caps, and in-flight spending budget;
- **403 budget limits:** guardrail, workspace, or key budgets;
- **429 rate limits:** temporary request/IP/free-model limits.

The adapter uses `error.metadata.limit_source`, `limit_reset`/`reset_interval`, and
`resets_at` where available. Daily, weekly, and monthly key/budget exhaustion becomes
`exhausted` with an exact UTC reset (derived when the API omits `resets_at`). Account credit
and lifetime/non-resetting budget failures become `billing`; in-flight budget contention
becomes `transient`; and 429 becomes `rate_limited`.

`mkr check openrouter` calls `GET https://openrouter.ai/api/v1/key` and examines
`limit_remaining` and `effective_budget.remaining_usd`. It uses exact monthly reset timestamps
when supplied. OpenRouter monthly windows are UTC; configure `timezone: UTC`, `reset_day: 1`
for the fallback window.

Sources:

- [Credit, budget, and rate limits](https://openrouter.ai/docs/api/reference/limits)
- [Get current API key](https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key)
- [Official remote OpenRouter MCP server](https://openrouter.ai/docs/guides/overview/mcp-server)
- [Sample stdio server](https://github.com/th3nolo/openrouter-mcp)

### Setup

Install the sample server according to its README (currently Node.js 24 and pnpm), build it,
and point `OPENROUTER_MCP_DIR` at its checkout:

```bash
git clone https://github.com/th3nolo/openrouter-mcp.git
cd openrouter-mcp
pnpm install
pnpm run check
pnpm run build
```

Set `OPENROUTER_KEY_1`, `OPENROUTER_KEY_2`, and `OPENROUTER_MCP_DIR` for the wrapper, then use
`examples/openrouter.yaml`. The sample server's management-only tools may require a separate
management key; do not assume rotating inference keys grants management privileges.

OpenRouter explicitly notes that additional accounts or keys do not change globally governed
capacity limits. Rotation primarily helps with independent credit/budget pools, not DDoS or
per-IP rate limits.

## Tavily

Tavily's `GET https://api.tavily.com/usage` returns `key.usage` and `key.limit` for the current
billing cycle. `mkr check tavily` marks a key exhausted when its non-null limit is reached.
The configured fallback reset defaults to the first of the month in UTC; set the actual billing
window for your plan.

Tavily documents 429 as request-rate limiting, often with `Retry-After`, so it never becomes
monthly exhaustion by status alone. The adapter recognizes documented key/plan usage-limit
responses (432 and explicit monthly messages). Pay-as-you-go/billing caps remain `billing`
rather than being assumed to reset monthly.

Sources:

- [Usage endpoint](https://docs.tavily.com/documentation/api-reference/endpoint/usage)
- [Rate limits](https://docs.tavily.com/documentation/rate-limits)
- [Organizations, workspaces, and monthly limits](https://docs.tavily.com/documentation/platform/managing-organizations)

The usage endpoint has its own low rate limit. Checks are manual and should not be polled
aggressively. Keys in one organization/account can share limits and credits.

## Brave Search

The Brave Search adapter recognizes documented subscription-token authentication failures,
plan/credit failures, temporary per-second rate limits, and explicit monthly quota responses.
It uses the documented per-second reset value only for temporary rate limiting; that value is
never reused as a monthly reset. A generic 429 remains temporary, and an explicit monthly limit
without a documented reset has no invented deadline.

There is no fabricated key-quota probe: `supports_quota_check` is false and `mkr check` reports
that the operation is unsupported. Consult the account dashboard for plan usage.

Sources:

- [Rate limiting](https://api-dashboard.search.brave.com/documentation/guides/rate-limiting)
- [Web Search API and errors](https://api-dashboard.search.brave.com/api-reference/web/search/get)

## Exa

The Exa adapter distinguishes invalid API keys, feature/policy denials, credit and spending
budget failures, temporary 429 responses, and transient server errors. It recognizes documented
machine tags/codes in failed MCP results without scanning successful tool content. Credit or
nonresetting spending failures are `billing`, not assumed monthly quota exhaustion.

Exa has no fabricated key-quota probe in this release. Use provider account usage information
for billing and limits, and configure only documented reset semantics.

Sources:

- [Error codes](https://docs.exa.ai/reference/error-codes)
- [Exa MCP server](https://docs.exa.ai/reference/exa-mcp)

## Generic providers

For another provider, start with `adapter: generic` and add narrow documented patterns. Use
`mkr keys mark PROVIDER KEY exhausted` when the provider dashboard confirms exhaustion and
`mkr keys reset PROVIDER KEY` after its actual reset. If the provider offers a quota API,
implement an adapter plugin instead of putting provider rules into the rotation engine.

A plugin must distinguish temporary, authentication, billing, and quota outcomes; preserve
exact reset timestamps when available; avoid automatic paid retries; and redact secrets from
all errors.
