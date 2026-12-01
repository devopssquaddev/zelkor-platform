---
title: Request Path
description: How a client call reaches the model through the platform gateways.
type: explanation
sidebar_group: Architecture
sidebar_order: 3
audience: human
edition: all
---

# Request Path

This page details how an external chat or run request flows through Zelkor to the agent, and how the agent reaches the model provider. 

The core advantage is enforced on this path: **the self-hosted agent runtime** runs the agent you already wrote while provider keys, prompt verification, and rate limits stay on the gateway.

*How a client call reaches the model: The call is routed to the agent, which then makes an intercepted call through the AI Gateway.*
```mermaid
---
config:
  theme: neutral
---
flowchart LR
  Client[Client / User]
  Envoy[Envoy Gateway\nGateway]
  Agent[Agent Worker\nClusterIP]
  AIGateway[AI Gateway /v1\nClusterIP]
  NeMo[NeMo Guardrails\nClusterIP]
  Provider[Model Provider\nExternal]

  Client -- "Chat / Run Request" --> Envoy
  Envoy -- "Route by X-Graph-ID" --> Agent
  Agent -- "LLM Call (Consumer Key)" --> AIGateway
  AIGateway <-->|"Check Policies"| NeMo
  AIGateway -- "Inject Real Key" --> Provider
```

## The Boundary

You deploy the **Agent** and configure the **Model**. The platform generates the **Envoy HTTPRoutes**, the **AI Gateway intercept**, and the **NeMo policies**.

The agent is never given the real provider key (e.g., your actual OpenAI API key). It is injected with a local consumer key (`OPENAI_API_KEY`) and its traffic is forced to `OPENAI_BASE_URL` pointing at the internal AI Gateway. 

The AI Gateway applies a **global request cap** on `/v1` (chart default 50 requests per minute). Over the cap, the gateway returns HTTP 429 and does not call the provider — so a looping agent cannot run an unbounded bill. That cap is a request count shared by the install, not a dollar budget. **Pro** adds per-team USD and token ceilings with model downshift on the same path. The gateway also applies guardrails via NeMo, injects the real provider credentials from a Kubernetes Secret, and forwards allowed requests to the upstream model provider.

[//]: # (zelkor-proof vanishing-key begin)
### Proof: An SSRF from the agent's pod finds no provider key, and its metadata connection is refused

**Problem.** An SSRF bug in a tool that runs in the agent's pod (an MCP server or fetch helper that requests any URL it is given) goes for two things: the LLM provider API key in the pod environment, and the network around the pod (cloud metadata, the Kubernetes API).

**Where it holds.** Agent → sidecar → AI Gateway. The agent container holds a placeholder key; the real provider key sits in the AI Gateway's Kubernetes Secret. The agent pod's egress and ingress NetworkPolicies limit where it can connect.

```bash
$ kubectl -n zelkor exec deploy/<agent-deployment> -c agent -- sh -c 'env | grep -cE "sk-(proj-|ant-)|sk-[A-Za-z0-9]{32}|anthropic-[A-Za-z0-9]" || true'
$ kubectl -n zelkor exec deploy/<agent-deployment> -c sidecar -- env | grep -vE "^(LANGFUSE_|ZELKOR_CONSUMER_KEY=)" | grep -cE "sk-(proj-|ant-)|sk-[A-Za-z0-9]{32}|anthropic-[A-Za-z0-9]" || true
$ kubectl -n zelkor get secret zelkor-platform-ai-gateway-consumer -o name
$ kubectl -n default get svc kubernetes -o jsonpath='{.spec.clusterIP}'
$ kubectl -n zelkor exec deploy/<agent-deployment> -c agent -- python3 -c 'import socket; socket.setdefaulttimeout(5); [print(h, p, socket.socket().connect_ex((h, p))) for h, p in [("169.254.169.254", 80), ("<kubernetes-service-ip>", 443), ("1.1.1.1", 443)]]'
$ kubectl -n zelkor get networkpolicy -o name | grep <agent-deployment>
```

**Result.** In the `rt-crewai` sample agent (`examples/runtimes/crewai`), the agent container's environment holds no provider API key, only a placeholder. The sidecar matches no provider key pattern either (`0`); it does hold the AI Gateway consumer key and the Langfuse keys. From the agent container, cloud metadata `169.254.169.254:80`, the Kubernetes API (`10.43.0.1:443` on this lab) and the internet `1.1.1.1:443` each answered `111` (connection refused). The pod has `rt-crewai-zelkor-agent-egress` and `rt-crewai-zelkor-agent-ingress`. The lab sent these requests straight from the agent container, as what a hijacked agent's tool call would send; no agent run is in this proof, and it did not check whether metadata answers from an unrestricted pod.

Every command exited 0 on a lab cluster running chart `2.5.7` on 2026-12-01. Security promises: Observability, Network Isolation ([threat model](threat-model.md#_3-security-promises-ce)).

[//]: # (zelkor-proof vanishing-key end)

## Hop by hop

| Hop | From → to | What holds the boundary |
| :--- | :--- | :--- |
| 1 | Client → Envoy Gateway | Tenant JWT verified; routed to the agent by `X-Graph-ID` |
| 2 | Envoy Gateway → agent pod | ClusterIP only; the agent is not published on its own |
| 3 | Agent → AI Gateway `/v1` | `OPENAI_BASE_URL` points here; `OPENAI_API_KEY` is a gateway consumer key. The agent pod holds no provider key |
| 4 | AI Gateway ↔ NeMo Guardrails | Input and output checks before and after the model call |
| 5 | AI Gateway → model provider | Real key injected from a Kubernetes Secret. One install-wide bucket (default 50 requests per minute) counts provider calls; over it, HTTP 429 and no provider call |
