---
title: Add LLM Providers and Models
description: Route OpenAI, Anthropic, Vertex, Bedrock and compatible hosts through the AI Gateway.
type: how-to
sidebar_group: Reference
sidebar_order: 10
audience: human
edition: ce
---

# Add LLM Providers and Models

Agents call models through the in-cluster **Envoy AI Gateway** at `/v1`. Provider API keys and cloud credentials live in the platform Helm release, not on agent pods. You declare models under the **workspace** layer; the chart renders `AIServiceBackend` and route matches for each provider you enable.

## Prerequisites

- A running Zelkor platform release ([Install on an Existing Cluster](./helm-install.md) or local [Quickstart](./quickstart.md)).
- `helm` access to upgrade that release in its namespace.
- At least one provider credential (API key, Azure endpoint, AWS keys, or Vertex service account).

## Set a default model (optional)

Pick the model id agents should use when they do not pass one explicitly:

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.defaultModel="openai/gpt-4o-mini"
```

Model ids must match a route the chart created for your enabled providers (see table below). Helm fails if `defaultModel` is set and every provider `apiKey` (or equivalent credential) is empty. An overlay with `apiKey: ""` replaces a previous secret; pass `--set-file` (or omit the key) on later upgrades. Symptom: [AI Gateway route not found](kb/ai-gateway-route-not-found.md).

## Enable a named provider

Use `workspace.models.providers.&lt;name&gt;`. Empty strings in chart defaults mean “disabled until you set a credential.”

**OpenAI**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.openai.apiKey="sk-..."
```

Route model ids: `openai/*` or bare OpenAI model names the gateway matches.

**Anthropic**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.anthropic.apiKey="sk-ant-..."
```

**Google AI Studio (Gemini)**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.gemini.apiKey="..."
```

Route model ids: `gemini/*` and `gemini-*`.

**Azure OpenAI**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.azure.apiKey="..." \
  --set workspace.models.providers.azure.endpoint="https://YOUR-RESOURCE.openai.azure.com"
```

Route model ids: `azure/*`. Optional `workspace.models.providers.azure.apiVersion` (chart default `2025-01-01-preview`).

**AWS Bedrock**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.bedrock.accessKeyId="..." \
  --set workspace.models.providers.bedrock.secretAccessKey="..." \
  --set workspace.models.providers.bedrock.region="us-east-1"
```

Route model ids: `bedrock/*`. Set `workspace.models.providers.bedrock.anthropic=true` for Claude on Bedrock (`bedrock-anthropic/*`).

**Cohere**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.cohere.apiKey="..."
```

Route model ids: `cohere/*`.

**Ollama Cloud / local Ollama**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.ollamaCloud.apiKey="..."
```

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.ollamaLocal.host="http://ollama.example.svc:11434"
```

**In-cluster vLLM (OpenAI `/v1`)**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.vllm.backendUrl="http://vllm.llm.svc:8000/v1"
```

Route model ids: `vllm/*`. Public TLS hosts with API keys belong in `openaiCompat` instead.

Install scripts (`scripts/install-quickstart.sh`, `./install.sh`) accept the same keys via environment variables (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `AZURE_OPENAI_*`, `AWS_*`, `VERTEX_*`, …) and map them to these paths.

## Vertex credentials

Vertex uses the Envoy `GCPVertexAI` schema. Set project and region, then supply credentials in **one** of these ways.

**Helm inline JSON (lab only — prefer Secrets in production)**

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.vertex.project="my-gcp-project" \
  --set workspace.models.providers.vertex.region="us-central1" \
  --set-string workspace.models.providers.vertex.credentialsJson='{"type":"service_account",...}'
```

**Existing Secret (recommended)**

```bash
kubectl -n zelkor create secret generic zelkor-platform-vertex-sa \
  --from-file=service_account.json=./sa.json \
  --dry-run=client -o yaml | kubectl apply -f -

helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.providers.vertex.project="my-gcp-project" \
  --set workspace.models.providers.vertex.region="us-central1" \
  --set workspace.models.providers.vertex.existingSecret="zelkor-platform-vertex-sa"
```

The Secret data key must be exactly **`service_account.json`**. Wrong key names cause token rotation to fail and `gemini-*` requests to return 500 `unknown backend` — see [Vertex gemini unknown backend](kb/ai-gateway-vertex-unknown-backend.md).

**ADC / Workload Identity:** leave `credentialsJson` and `existingSecret` empty when the cluster can obtain GCP credentials without a file.

**Model ids**

| Configuration | Example model ids |
| :--- | :--- |
| Vertex only | bare `gemini-2.5-flash`, `gemini-*` |
| Vertex + AI Studio key | `vertex/*` |
| Vertex + `anthropic: true` | `vertex-anthropic/*` |
| `region: global` | upstream host `aiplatform.googleapis.com` |

## OpenAI-compatible hosts (Groq, Mistral, Together, …)

There is no `providers.groq` key. Add one row per host under `workspace.models.providers.openaiCompat`:

```yaml
workspace:
  models:
    providers:
      openaiCompat:
        - name: groq
          host: api.groq.com
          port: 443
          prefix: /openai/v1
          tls: true
          apiKey: "gsk_..."
          modelMatch: "groq/*"
```

Apply via a values overlay file or `--set-file`. Each item requires `name`, `host`, `prefix`, `modelMatch`, and `apiKey` for the chart to render auth. Calls use `model` ids that match `modelMatch` (for example `groq/llama-3.3-70b-versatile`).

## Fall back to another model

A virtual model is a name agents send as `model`. It maps to an ordered list of model ids. The gateway calls the first one. If that call fails, it calls the next one. A call fails on HTTP 429, a 5xx response, or a connection failure. Agents keep one model name while you change providers behind it.

```yaml
workspace:
  models:
    virtualModels:
      - name: team-default
        models: [gpt-4.1-mini, claude-sonnet-4-5]
```

Each id must match an enabled provider, as it would in a direct call. The gateway translates the request for each provider. A name must not repeat an id a provider already lists. `defaultModel` may name a virtual model. Names starting with `zelkor/` are reserved for Zelkor Pro routing: no model name, provider id or `modelMatch` may take one.

| Field | Default | Meaning |
| :--- | :--- | :--- |
| `fallback.statusCodes` | `[429, 500, 502, 503, 504]` | Upstream codes that move to the next id |
| `fallback.perTryTimeout` | empty (none) | Per-attempt limit, such as `60s`. A slow backend then fails over, but a generation that takes longer is cut off too |

Once any virtual model has two or more ids, a failed direct call is also retried on its own backend, as many times as the longest list has fallbacks. The gateway's own 429 from the cap below is never retried.

## Cap runaway completions

Community Edition caps **all** `/v1` calls on the shared AI Gateway at **50 requests per minute** (`workspace.models.rateLimit`). A looping agent gets HTTP **429**; the provider is not called. This is a request count, not a dollar budget.

Raise, lower, or turn it off in an overlay:

```yaml
workspace:
  models:
    rateLimit:
      enabled: true
      requestsPerMinute: 200
```

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  --set workspace.models.rateLimit.requestsPerMinute=200
```

Set `workspace.models.rateLimit.enabled=false` to omit the cap. **Pro** adds per-team USD / token ceilings and model downshift on the same `/v1` path; that is not this knob.

The counters live in a Valkey in `envoy-gateway-system` (`envoy-ratelimit-redis`). It takes connections only from the rate-limit service and needs the password in Secret `envoy-ratelimit-redis-auth`. Where the counters are kept depends on the install:

| Install | Counter store | Valkey restarts | Valkey down |
| :--- | :--- | :--- | :--- |
| `install.sh`, `install-quickstart.sh` | In memory | Counts start from zero | Calls pass, unlimited |
| `install-production.sh` | StatefulSet, PVC, AOF every second; 2 rate-limit replicas | At most ~1 s of counts lost | Calls fail with HTTP 500 (fail closed) |

Choose it yourself with `scripts/bootstrap-gateway.sh --ratelimit-store ephemeral|persistent`. A persistent store stays persistent on later runs.

Zelkor Pro reads the counters to show budget spend. `--ratelimit-reader-namespace <ns>` lets pods labelled `zelkor.io/ratelimit-reader: "true"` in that namespace connect as the read-only user `ratelimit-reader` (GET, SCAN, TTL only; password in Secret `envoy-ratelimit-redis-reader`). Without the flag, only the rate-limit service connects.

Zelkor Pro adaptive routing reads the AI Gateway's per-model metrics. `--metrics-reader-namespace <ns>` lets pods labelled `zelkor.io/metrics-reader: "true"` in that namespace reach the gateway's metrics ports (19001, 1064); other pods there, such as agents, cannot. The same narrowing is available to any scraper through the `zelkor-gateway-policies` values `monitoring.namespaceSelector` and `monitoring.podSelector`.

## Cost per call and custom limits

Each `/v1` call is logged as one `llm_access` JSON line by the gateway. `caller` names the key that made the call. With NeMo intercept, the provider call comes from NeMo (`caller: nemo`). `origin_caller` then names the key NeMo is serving.

Add a computed cost to every call with a CEL expression. The value is logged under its key:

```yaml
workspace:
  models:
    requestCosts:
      - metadataKey: llm_cost_micro_usd
        cel: "uint(double(input_tokens) * 0.15 + double(output_tokens) * 0.60)"
```

`workspace.models.rateLimit.extraRules` takes Envoy Gateway global rate-limit rules. They are evaluated before the request cap. A rule can charge that cost per caller, for example a daily limit on `x-zelkor-origin-caller`. Over the limit, calls get HTTP 429. Zelkor Pro budgets build on these two hooks.

### Cost in Langfuse traces

Langfuse prices a generation by its model name. It has no price for self-hosted or less common models, such as `gpt-oss:20b`, so their traces show no cost. List those prices, in USD per 1M tokens:

```yaml
platform:
  telemetry:
    langfuse:
      surfaces:
        modelPrices:
          - {model: gpt-oss:120b, input: 0.15, output: 0.60}
          - {model: gpt-oss:20b, input: 0.10, output: 0.50, cachedInput: 0.05}
```

The Langfuse bootstrap job writes them as model definitions into every Zelkor-managed project (`init` and `extraProjects`) on each install or upgrade. A model you remove from the list is removed from Langfuse. Definitions made in the Langfuse UI are left alone.

- A virtual model (`workspace.models.virtualModels`) is priced at its most expensive member. The trace shows the virtual name, not the member that served the call.
- Prices apply to generations ingested after the sync. Langfuse does not reprice older ones.
- These prices are for display. What the gateway charges is `requestCosts`. Zelkor Pro `price apply` sets both from one price table.

## Consumer key on agents

Agents use OpenAI-compatible clients pointed at the platform AI Gateway base URL. The gateway **requires** a consumer key as `Authorization: Bearer <key>` and answers 401 without it. Do not mount provider API keys on agent Deployments.

- **Where the keys live:** Secret `<release>-ai-gateway-consumer`. Key `agents` is the platform's shared key (Aegra, MCP servers, Langfuse). The chart generates it unless you set `workspace.models.consumerKey` (install scripts set it from `AI_GATEWAY_CONSUMER_KEY` or generate one). With GitOps tools that render without cluster access, set the value explicitly so it does not change on every render. Each entry in `workspace.models.appConsumers` adds a key `app-<name>`.
- **Each agent has its own key:** `zelkor deploy` adds the release to `appConsumers` (one platform `helm upgrade --reuse-values` on the first deploy) and sets `platform.consumer` on the agent, so the pod holds only `app-<release>`. The gateway names it in `x-zelkor-caller` and the `llm_access` log. In another namespace the agent gets Secret `<agent>-ai-gateway-key` with only its own key, never the platform Secret. `zelkor undeploy` deletes that Secret and revokes the key, unless a release with the same name in another namespace still uses it.
- **Developer keys:** each entry in `workspace.models.developerConsumers` adds a key `dev-<name>` in Secret `<release>-ai-gateway-developers`. Only the AI Gateway route accepts it (not Aegra, not the OTLP relay). Manage them with `zelkor key create|list|revoke` ([CLI](cli.md#developer-keys)).
- **Helm without the CLI:** without `platform.consumer` the agent chart uses the shared `agents` key. To give it its own key, add the name to `workspace.models.appConsumers` and set `platform.consumer` on the agent.
- **Models only through NeMo:** with guardrails intercept on, provider routes sit behind a separate key that only the NeMo pods hold. The consumer key cannot reach a provider directly.

### Rotate the consumer key

1. `helm upgrade` the platform with a new `workspace.models.consumerKey`. Platform pods that use the key restart, and the Langfuse bootstrap Job re-runs to update the stored LLM connection.
2. The previous key stays valid (Secret key `agents-previous`) until the next rotation, so agents keep working.
3. Agents with their own key are not affected. Re-run `zelkor deploy` or `helm upgrade` for agent releases that still use the shared key (or `kubectl rollout restart` their Deployment) so they pick up the new one.

How the hop fits the runtime: [Drop-In Agent Contract](architecture-agent-contract.md).

## Verify

After `helm upgrade` completes, call chat completions through the gateway Host your install configured (`gateway.hosts.aiGateway`):

```bash
curl -sS "https://ai-gateway.example.com/v1/chat/completions" \
  -H "Host: ai-gateway.example.com" \
  -H "Authorization: Bearer ${AI_GATEWAY_CONSUMER_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"model":"openai/gpt-4o-mini","messages":[{"role":"user","content":"ping"}]}'
```

Expect HTTP 200 and a completion body. A 504 often means no backend matched the `model` string; recheck provider enablement and model id prefix.

## Pro and Enterprise (same backends)

Community Edition wires every Envoy AI Gateway provider schema. **Pro** adds `AITeam` allow lists and budgets on the same routes. **Enterprise** adds ESO-backed keys, inbound SSO on `/v1`, and Presidio masking — not different provider adapters.

## See also

- [Helm values reference](reference/helm-values.md) — `workspace.models` and schema validation
- [Vertex unknown backend KB](kb/ai-gateway-vertex-unknown-backend.md)
