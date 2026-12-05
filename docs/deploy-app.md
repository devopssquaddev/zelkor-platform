---
title: Run a Plain AI App
description: Any container that calls an LLM, sandboxed.
type: how-to
sidebar_group: Agents
sidebar_order: 33
audience: both
edition: ce
---

# Run a Plain AI App

*What you get: a plain web app or service that calls an LLM (FastAPI, Next.js, an internal tool, an off-the-shelf server) runs on Zelkor without changes. It runs under gVisor, holds no provider key, and can reach only the AI gateway and the APIs you declared.*

Works in both profiles ([full](quickstart.md) and [perimeter](perimeter.md)). For a LangGraph, Deep Agents or A2A agent, use [Deploy an Agent](agent-deploy.md) instead: agents also get threads, runs, MCP tools and one trace per run.

Where can the app's traffic go?

```mermaid
---
config:
  theme: neutral
---
flowchart LR
  U[Callers in the cluster] -->|port 8000| P
  subgraph P[App pod, gVisor]
    A[Your app]
  end
  A -->|/v1 + gateway key| G[AI gateway]
  A -->|gateway key| R[API routes]
  A -.->|anything else| X[Blocked]
  G --> M[LLM providers]
  R --> E[Declared HTTP APIs]
```

## Before you start

- The platform is installed with its AI gateway on (the default).
- Your app reads its LLM endpoint from `OPENAI_BASE_URL` and its key from `OPENAI_API_KEY` (the OpenAI SDK, LiteLLM and LangChain do by default).
- The project has a `Dockerfile`. The app serves HTTP on one port and runs as a non-root user with a read-only root filesystem; only `/tmp` is writable (`HOME` is set to `/tmp`).

## 1. Deploy

```bash
zelkor deploy --runtime app --port 8080 --graph-id my-app
```

The CLI builds your `Dockerfile`, pushes or kind-loads the image, and installs one Deployment named after `--graph-id` (default: the directory name). There is no sidecar.

From a values file (for example, an upstream image pinned by digest):

```yaml
graphId: my-app          # release name
runtime: app
app:
  port: 8080
  healthPath: /healthz   # optional; empty = TCP probe on the port
image:
  repository: ghcr.io/acme/my-app
  digest: sha256:...
```

```bash
zelkor deploy -f values.yaml
```

## 2. What the app gets

| Variable | Value |
| :--- | :--- |
| `OPENAI_BASE_URL` | The in-cluster AI gateway `/v1` |
| `OPENAI_API_KEY` | The gateway key (not a provider key) |
| `ZELKOR_API_<NAME>_URL` | One per [HTTP API](http-apis.md) on the platform. Send the same gateway key as `Authorization: Bearer $OPENAI_API_KEY`; the gateway swaps in the API's credential. |
| `OTEL_EXPORTER_OTLP_*` | Only on a perimeter platform with an OTLP endpoint: traces go through the gateway's relay |

No database, Valkey, MCP or Langfuse address is set, and the pod gets no Kubernetes service account token.

## 3. Expose it (optional)

The app is ClusterIP only. To publish it on the platform Gateway, set a hostname:

```yaml
app:
  httpRoute:
    hostname: my-app.example.com
```

## 4. Give the app its own key (optional)

By default every app shares the platform's agent gateway key. With an identity sidecar, the app gets its own key, and the app container never sees it:

```bash
zelkor deploy --runtime app --port 8080 --graph-id my-app --app-identity
```

```yaml
app:
  identity:
    sidecar: true
    maxTokens: 4000      # optional per-call cap
```

The CLI adds `my-app` to the platform's `workspace.models.appConsumers` (one `helm upgrade --reuse-values` of the platform) and adds a `zelkor-sidecar` container to the pod. The app's variables change to loopback addresses with no credential:

| Variable | Value |
| :--- | :--- |
| `OPENAI_BASE_URL` | `http://127.0.0.1:8001/v1` |
| `OPENAI_API_KEY` | `via-sidecar` (a placeholder; the sidecar sends the real key) |
| `ZELKOR_API_<NAME>_URL` | `http://127.0.0.1:8001/api/<name>` |

The gateway now names the app in `x-zelkor-caller` (`app-my-app`), so spend and API calls are attributed to it. Each call gets its own trace span. Ports 8001 and 8002 belong to the sidecar, so the app must not use them.

## Check it

| From the app pod | Result |
| :--- | :--- |
| `POST $OPENAI_BASE_URL/chat/completions` with `$OPENAI_API_KEY` | Model answer |
| `curl https://api.openai.com` | Times out (egress blocked) |
| `env \| grep -i key` | Only the gateway key |

## Limits

- Without `--app-identity`, apps share the platform's agent gateway key and spend is not split per app. Per-app budgets are a Pro feature.
- No run trace (one span per call) and no MCP tools. Without the identity sidecar there is no `max_tokens` cap.
- `--tools`, `--all-tools`, `--max-tokens`, `--timeout` and `--egress-only` are refused for `--runtime app` (set `app.identity.maxTokens` instead of `--max-tokens`).
- Own datastores (an app's own Postgres or Redis) are not reachable yet.
