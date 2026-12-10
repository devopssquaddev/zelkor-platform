---
title: Register Extra MCP Backends
description: Register ClusterIP or hosted MCP servers on the unified MCP gateway.
type: how-to
sidebar_group: Agents
sidebar_order: 30
audience: both
edition: ce
---

# Register Extra MCP Backends

Zelkor ships **infrastructure** MCP servers (Postgres, Qdrant, sandbox, AI Gateway `/v1`). Customer SaaS or internal tools run as **your** ClusterIP Deployment; you **register** them on the unified MCP gateway. Agents keep a single `MCP_URL` — they do not call your MCP Service directly.

Bring the agent you already wrote: tool secrets stay on the MCP pod or gateway, not in the agent. With NetworkPolicies enabled, agent egress to tools goes only through the MCP gateway.

## Prerequisites

- Platform release running with `workspace.tools.enabled: true`.
- GitOps access to upgrade the **platform** Helm release (not the agent release).
- Either a ClusterIP MCP Service in the cluster, or a hosted MCP hostname you want Envoy to dial.

## Deploy your MCP server

For an **in-cluster** server: run your vendor or custom MCP image as a normal Kubernetes workload. Store SaaS credentials in a Secret on that Deployment. Example Service name `acme-itsm-mcp` on port `8080`.

- Pin the image by digest (`image: registry/acme-mcp@sha256:…`), not a tag. A moved tag changes the tools your agents can call without a platform change.
- Expose it as a `ClusterIP` Service only. Do not give an extra MCP server an Ingress, a `LoadBalancer`, or a public route; agents reach it only through the MCP gateway.
- Do not register an unauthenticated MCP server on the internet. A hosted extra needs an `apiKey` Secret.

Zelkor does not ship ServiceNow, Jira, Salesforce, or Tavily MCP images.

For a **hosted** MCP (Tavily, a partner URL): skip a wrapper Deployment. Create a Secret whose data key is **`apiKey`** (the gateway reads that key name), then register the FQDN below.

```bash
kubectl create secret generic tavily-mcp-key \
  --namespace zelkor \
  --from-literal=apiKey='tvly-YOUR_KEY'
```

Do not put the key in the hostname URL. The agent never receives this Secret.

## Register on the platform release

Add an entry to `workspace.tools.extraBackends` on the **zelkor-platform** release. Chart default is an empty list.

```yaml
workspace:
  tools:
    extraBackends:
      - name: acme
        service:
          name: acme
          port: 8080
        path: /mcp
        apiKey:
          secretRef:
            name: acme-mcp-gateway-key
        forwardHeaders:
          - name: X-Tenant-ID
```

Apply with your overlay file:

```bash
helm upgrade zelkor-platform charts/zelkor-platform \
  --namespace zelkor \
  --reuse-values \
  -f my-platform-overlay.yaml
```

The gateway calls the Service named after `name` (`acme` above) in the platform's namespace, so `service.name` must equal `name`; a different name fails at install. Label your server's pods `zelkor.io/mcp-extra: "true"`: with NetworkPolicies on, the platform then lets only the gateway call them, and the namespace's default-deny blocks everyone else.

**What your server receives.** The gateway verifies the caller's Zelkor JWT and never forwards it. Your server gets the key from `apiKey` (as `Authorization: Bearer …`, or the header you name) and the identity headers you list in `forwardHeaders`, such as `X-Tenant-ID`, which the gateway sets from the verified token. Accept calls only with that key, and scope data by `X-Tenant-ID` yourself: the platform guarantees the header, not what your server does with it.

**External hostname** (no wrapper Deployment; Envoy dials this FQDN). Public HTTPS uses the cluster’s system CAs unless you set `tls.caSecretRef`.

```yaml
      - name: tavily
        fqdn:
          hostname: mcp.tavily.com
          port: 443
        path: /mcp
        apiKey:
          secretRef:
            name: tavily-mcp-key
```

`tools/list` then includes `tavily__tavily_search` (and the vendor’s other tools) next to the platform's own tools. The worker calls `MCP_URL` with a Zelkor JWT; Envoy adds `Authorization: Bearer` from `tavily-mcp-key`.

### Naming rules

| Rule | Detail |
| :--- | :--- |
| `name` | DNS-label safe; used as the tool prefix |
| Reserved | Do not use `postgres`, `qdrant`, `sandbox`, `aigateway`, `object`, `egress`, `nemo`, `aegra`, or `langfuse` |
| Service | `service.name` equals `name`; the Service lives in the platform's namespace |
| `__` | Must not appear in `name` |
| Target | Set exactly one of `service` or `fqdn` |

Gateway `tools/list` returns **`{name}__{tool}`** (for example `acme__create_incident`). `tools/call` strips the prefix and forwards JSON-RPC to your backend.

Optional fields: `toolSelector` (`include`, `includeRegex`, `exclude`, `excludeRegex`; exclude wins), `forwardHeaders` (never `Authorization`, in any letter case — use `apiKey` instead), `tls.caSecretRef` (private CA). Without `caSecretRef`, an FQDN extra uses system CAs (same as LLM provider backends). `egress.cidrs` / `ports` are optional GitOps notes for your own CNI; Community Edition does not apply them to Envoy. Isolation is the agent NetworkPolicy plus the registered FQDN on MCPRoute. See [External and Third-Party MCP](architecture-external-mcp.md).

## Block write tools

Deny a tool by its agent-visible name in `workspace.tools.policy.deny`. The gateway removes it from `tools/list` and rejects `tools/call`, whatever the server claims in `readOnlyHint` or `destructiveHint`:

```yaml
workspace:
  tools:
    policy:
      deny:
        - acme__delete_incident   # one tool
        - acme__update_*          # prefix
```

See [Tool policy](reference/mcp-tools.md#tool-policy). The per-tenant rate limit applies to native tools only, not to extras.

## Route backends through an MCP proxy

`workspace.tools.interpose` sends the calls for chosen backends through one MCP proxy Service of yours (an approval gate, firewall, DLP or audit proxy) instead of straight to the backend. The gateway still checks the JWT and `policy.deny` first.

```yaml
workspace:
  tools:
    interpose:
      service: mcp-proxy        # Service in the release namespace
      port: 8000
      backends: [acme]          # native or extra names, or ["*"]
```

- The gateway calls `http://mcp-proxy:8000/mcp/<backend>` with the caller's `X-Zelkor-Claim-Sub`, `X-Tenant-ID`, `x-zelkor-thread-id` and `x-zelkor-run-id`. Tool names arrive without the `<backend>__` prefix.
- The caller's e-mail comes as `X-Zelkor-Claim-email` when you set `platform.tenants.jwt.forwardClaims: [email]` (an approval proxy uses it to tell an approver known only by e-mail from the requester). The gateway sets these claim headers from the verified token; a client cannot send its own.
- The proxy finds each backend's real URL, and the Secret that holds its `apiKey`, in the `MCP_BACKEND_UPSTREAMS` key of the `zelkor-platform-contract` ConfigMap. The gateway sends no backend credential to the proxy.
- Label the proxy pods `zelkor.io/mcp-extra: "true"`, or the platform's default-deny NetworkPolicy blocks the gateway.
- If the proxy is down, its backends drop out of `tools/list` and their calls fail; other backends keep working.

## Match agent `tools.json` before deploy

If your project lists MCP servers in `tools.json`, **`zelkor deploy` compares names** with `workspace.tools.extraBackends` on the platform release. On mismatch it exits non-zero and prints a GitOps snippet — it does **not** patch the platform chart for you.

Register extras on the platform first, then deploy the agent:

```bash
helm upgrade zelkor-platform ... -f overlay-with-extraBackends.yaml
cd my-agent && zelkor deploy --env staging
```

## Mode A vs Mode B

| Mode | What you do |
| :--- | :--- |
| **A** | Agent reads `MCP_URL` and calls `tools/list` / `tools/call` itself |
| **B** | Enable MCP inject on the agent chart so the runtime binds listed tools at graph load |

Both modes see native and extra tools on the same gateway. Details: [Drop-In Agent Contract](architecture-agent-contract.md).

## Verify

From a pod that may reach the MCP gateway (or via port-forward to the gateway Service):

```bash
curl -sS "http://zelkor-platform-mcp:80/mcp" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

Expect tool names including your prefix alongside `postgres__query`, `sandbox__execute_python`, etc.

## Identity and isolation

Zelkor forwards tenant headers you configure. It does **not** enforce row-level security inside a community SaaS MCP — your server must honor tenant context or you run one MCP per tenant. Native Postgres and Qdrant wrappers are the servers Zelkor guarantees to filter.

## See also

- [Helm values reference](reference/helm-values.md) — full `extraBackends` schema
- [Use the zelkor CLI](cli.md) — `deploy`, `doctor`, env targets
- [Hosted extra MCP tools missing](kb/hosted-mcp-tls.md) — TLS / empty prefix on `tools/list`
