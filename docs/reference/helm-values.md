---
title: Helm Values Reference
description: V2 namespaces, substrate keys, schema validation and tier gates.
type: reference
sidebar_group: Reference
sidebar_order: 20
audience: human
edition: all
---

# Helm Values Reference

Chart: `charts/zelkor-platform`. Authoritative defaults: [`values.yaml`](../../charts/zelkor-platform/values.yaml). Install-time validation: [`values.schema.json`](../../charts/zelkor-platform/values.schema.json).

New to Zelkor? Start with [Local Quickstart](../quickstart.md), then use this page when you overlay GitOps values.

Helm rejects unknown keys under documented objects (`additionalProperties: false`). Typos fail at `helm install` / `helm template` with a schema path.

## V2 intent namespaces

Customer-facing configuration is grouped into three layers. Templates compile these onto an internal flat tree at render; do **not** set removed V1 roots (`aiGateway`, `auth`, `langfuse`, `aegra`, `guardrails`, `mcp`, `logging`) — render fails with a migration message.

| Namespace | Owner | Purpose |
| :--- | :--- | :--- |
| `platform.*` | Platform admin | Tenants, JWT/SSO, telemetry (Langfuse), logging level/format, Enterprise mTLS knob |
| `workspace.*` | AI engineering lead | Models (AI Gateway providers), guardrail policies, MCP tool servers and extra backends |
| `workload.*` | Agent developer | Platform Aegra worker settings, default route attachment, MCP inject, per-run intent (Pro approval) |

### `platform`

| Path | Role |
| :--- | :--- |
| `platform.tenants.jwt` | Issuer, audiences, JWKS ConfigMap or remote URI, tenant claims; `forwardClaims` (e.g. `[email]`) copies extra claims to `X-Zelkor-Claim-<claim>` headers on the MCP route |
| `platform.tenants.sso.enabled` | **Pro** — fails on CE chart without entitlement |
| `platform.tenants.orgMappings` | Map org ids to tenant ids on the Aegra worker |
| `platform.telemetry.level` / `format` | Process log level and JSON/text |
| `platform.telemetry.langfuse` | Langfuse Deployment, init keys, surfaces |
| `platform.telemetry.aegraOtelTargets` | OTEL export targets copied to platform Aegra |
| `platform.mTLS.enabled` | **Enterprise** — fails on CE |

### `workspace`

| Path | Role |
| :--- | :--- |
| `workspace.models.enabled` | AI Gateway route generation |
| `workspace.models.consumerKey` | Platform's shared `/v1` key (`agents`); agents without `platform.consumer` use it too |
| `workspace.models.appConsumers` | One `/v1` key `app-<name>` per entry; `zelkor deploy` adds each agent |
| `workspace.models.developerConsumers` | One `/v1` key `dev-<name>` per entry, AI Gateway route only; `zelkor key create` adds them |
| `workspace.models.defaultModel` | Default model id when unset on the worker |
| `workspace.models.rateLimit.enabled` | Global `/v1` request cap (default on) |
| `workspace.models.rateLimit.requestsPerMinute` | Shared RPM on AI Gateway `/v1` (chart default `50`) |
| `workspace.models.providers.*` | Named LLM backends — see [Add LLM providers](../adding-llm-providers-and-models.md) |
| `workspace.models.providers.openaiCompat[]` | Generic OpenAI-schema hosts (Groq, Mistral, …) |
| `workspace.policies.nemo` | NeMo Guardrails intercept and model |
| `workspace.policies.llamaGuard` | **Enterprise** |
| `workspace.policies.presidio` | **Enterprise** |
| `workspace.tools.enabled` | Unified MCP gateway and native MCP Deployments |
| `workspace.tools.extraBackends[]` | BYO MCP registration — see [Register extra MCP backends](../mcp-extra-backends.md) |
| `workspace.tools.interpose` | `service`, `port`, `backends` (`["*"]` = all): route those MCP backends through your MCP proxy — see [Route backends through an MCP proxy](../mcp-extra-backends.md#route-backends-through-an-mcp-proxy) |
| `workspace.tools.policy.deny[]` | Tool names or prefixes denied at the MCP gateway and native backends — see [Tool policy](mcp-tools.md#tool-policy) |
| `workspace.tools.policy.rateLimit` | `enabled` (default `true`), `callsPerMinute` (default `60`) per tenant, per tool, per native MCP pod |
| `workspace.tools.postgresMCP` / `qdrantMCP` / `sandboxMCP` / `aigatewayMCP` / `objectMCP` | Native MCP settings. `objectMCP` is off until an S3 endpoint and bucket are set. |

### `workload`

| Path | Role |
| :--- | :--- |
| `workload.agents.enabled` | Platform Aegra Deployment |
| `workload.agents.image` | Platform runtime image tag/digest |
| `workload.agents.attachDefaultRoute` | Catch-all HTTPRoute to platform Aegra |
| `workload.agents.mcpInject.enabled` | Mode B tool binding in the runtime image |
| `workload.agents.graphs` / `workers` | Empty in CE default — customer agents are separate releases |
| `workload.intent` | Timeout, max tokens; `approval` **Pro** only |

## Substrate keys (root level)

Infrastructure the chart owns outside the three intent layers:

| Key | Role |
| :--- | :--- |
| `global.tier` | `oss` on CE; other values require Pro/Ent umbrella |
| `global.imagePullSecrets` | Copied to agent releases by `zelkor deploy` |
| `gateway.*` | Gateway API / Envoy Gateway, `gateway.hosts.*` HTTP hostnames |
| `databases.mode` | `in-cluster-basic` vs operator-backed modes |
| `postgresql`, `valkey`, `clickhouse`, `qdrant`, `seaweedfs` | Datastore pins and URLs |
| `security.networkPolicies` | Agent default-deny egress; gateway allow lists for extra MCP |
| `security.sandbox` | gVisor for sandbox workers. `provisioning.mode: auto` does not install `runsc`. `daemonset` installs it on `nodes.selector` and labels successes `zelkor.io/gvisor-ready=true` |
| `security.imageVerification` | Opt-in Kyverno `ClusterPolicy` (default off): Pods run only Zelkor images signed by the release workflow, with SLSA provenance. See [Verify a Release](../security/verify-release.md) |
| `highAvailability`, `observability` | Replicas and monitoring hooks |

## `extraManifests`

Top-level array of extra Kubernetes objects (maps or templated YAML strings). Rendered after generated manifests. User objects without labels receive `zelkor.io/intent: extraManifests`. Generated resources carry `zelkor.io/intent: <values path>`.

## Community Edition install-time gates

Setting these on the CE chart alone fails render with an upgrade pointer to [Install on an Existing Cluster](../helm-install.md):

| Values path | Tier |
| :--- | :--- |
| `platform.tenants.sso.enabled: true` | Pro |
| `platform.mTLS.enabled: true` | Enterprise |
| `workspace.policies.llamaGuard` | Enterprise |
| `workspace.policies.presidio` | Enterprise |
| `global.tier` ≠ `oss` | Pro/Ent umbrella |
| `workload.intent.approval.enabled` | Pro |

## V1 migration

Supplying a non-empty removed root (for example `--set aiGateway.providers.openai.apiKey=...`) fails before render. Use `workspace.models.providers.openai.apiKey` instead. Message links: [Add LLM providers](../adding-llm-providers-and-models.md), [Helm install](../helm-install.md), [Register extra MCP](../mcp-extra-backends.md).

## Schema-only stubs

[`values.v1-intent-stubs.yaml`](../../charts/zelkor-platform/values.v1-intent-stubs.yaml) lists removed keys for diagnosable schema errors only; it is not merged into chart defaults.

## Related pages

- [Add LLM providers and models](../adding-llm-providers-and-models.md)
- [Register extra MCP backends](../mcp-extra-backends.md)
- [Install on an Existing Cluster](../helm-install.md)
