---
title: Call HTTP APIs Without Giving Agents the Key
description: The gateway adds the API key and checks method and path.
type: how-to
sidebar_group: Agents
sidebar_order: 32
audience: both
edition: ce
---

# Call HTTP APIs Without Giving Agents the Key

*What you get: your agent calls a plain HTTP API, the gateway adds the API key, and the agent never sees the key. Each call is checked against your method and path rules. Anything you did not allow gets `403`.*

Works in both profiles ([full](quickstart.md) and [perimeter](perimeter.md)). For MCP servers, use [extra MCP backends](mcp-extra-backends.md) instead: `apiKey` injects their credential and `workspace.tools.policy.deny` restricts tools.

Where is the API key added, and where is a call refused?

```mermaid
---
config:
  theme: neutral
---
sequenceDiagram
  autonumber
  participant A as Your agent
  participant S as Sidecar (in the agent pod)
  participant G as Gateway route api-github
  participant K as Secret github-api (platform namespace)
  participant U as api.github.com
  A->>S: GET $ZELKOR_API_GITHUB_URL/repos/... (no key)
  S->>G: forward with the agent's gateway key
  G->>G: check agent key (else 401)
  G->>G: check method and path rules (else 403)
  K-->>G: credential
  G->>U: same call, Authorization replaced
  U-->>G: response
  G-->>S: response
  S-->>A: response (the agent never sees the token)
```

## Before you start

- The platform is installed with its AI gateway on (the default). The API routes use the same agent key as `/v1`.
- Your agent is deployed with `zelkor deploy` (its own Deployment: behind the sidecar, an Aegra runtime, or `runtime: app`). Graphs registered on the platform's own Aegra host do not get the API route URLs.

## 1. Store the credential

The Secret's `credential` key holds the **whole header value**, exactly as the API expects it:

```bash
kubectl -n zelkor create secret generic github-api \
  --from-literal=credential="Bearer $GITHUB_TOKEN"
```

## 2. Declare the API and its rules

```yaml
workspace:
  tools:
    httpApis:
      - name: github
        url: https://api.github.com
        credential:
          secretRef: github-api
        rules:
          - action: Deny
            methods: [DELETE]
          - action: Allow
            methods: [GET]
            path: /repos/
          - action: Allow
            methods: [POST]
            path: {type: RegularExpression, value: "^/repos/[^/]+/[^/]+/issues$"}
```

```bash
helm upgrade zelkor-platform charts/zelkor-platform -n zelkor --reuse-values -f github-api.yaml
```

| Field | Meaning |
| :--- | :--- |
| `name` | Lower-case DNS label. The gateway route (its hostname) is `<release>-api-<name>`. |
| `url` | `http://` or `https://` base URL. A path (for example `/api/v2`) is prepended to every call. HTTPS uses the system CA bundle unless `tls.caConfigMap` is set. |
| `credential.secretRef` | Secret in the platform namespace whose key `credential` is the header value. Optional. |
| `credential.header` | Header to set. Default `Authorization`. Whatever the caller sent in that header is replaced. |
| `tls.caConfigMap` | ConfigMap in the platform namespace whose key `ca.crt` is the CA that signed the server certificate. Replaces the system CA bundle. HTTPS only. |
| `tls.serverName` | DNS name the server certificate is checked against. Default: the URL host. Required when the URL host is an IP. |
| `idleTimeout` | A relayed stream (`kubectl logs -f`, `watch`, SSE) is cut only after this long without data. Default `1h`. There is no limit on total response time. |
| `consumers` | Who may call this API: `agents` (the shared key of sidecar-wrapped agents), `app-<name>` (an app's own key, `workspace.models.appConsumers`), `dev-<name>` (a developer key, `zelkor key create <name>`). Any other key gets `401`. Empty or unset: every platform key. |
| `rules` | Checked top to bottom; the first match decides. No match means `403`. At least one `Allow` is required. |
| `rules[].methods` | Upper-case HTTP methods. Empty means any method. |
| `rules[].path` | A string is a path prefix. Or `{type: Exact \| PathPrefix \| RegularExpression, value}`. Matched on the path the agent sent, without the query string. |

## 3. Deploy (or redeploy) the agent

```bash
zelkor deploy
```

The CLI reads the platform's APIs, and each one gets an environment variable in your agent container:

```python
import os, httpx

base = os.environ["ZELKOR_API_GITHUB_URL"]
issues = httpx.get(f"{base}/repos/acme/app/issues").json()
```

Behind the sidecar, send no key: the sidecar adds the agent's gateway key. Without a sidecar (Aegra runtime, `runtime: app`), send the gateway key you already have as `Authorization: Bearer $OPENAI_API_KEY`. The gateway checks the rules, swaps in the GitHub token, and forwards the call. A name such as `gh-enterprise` becomes `ZELKOR_API_GH_ENTERPRISE_URL`.

## Check it

| Call | Result |
| :--- | :--- |
| `GET $ZELKOR_API_GITHUB_URL/repos/acme/app` | GitHub's answer |
| `DELETE $ZELKOR_API_GITHUB_URL/repos/acme/app` | `403` from the gateway; GitHub never sees it |
| `GET $ZELKOR_API_GITHUB_URL/user` | `403` (no rule allows it) |
| Any call from a pod without the agent key | `401` |

`kubectl -n <agent-namespace> get secret github-api` returns `NotFound`: the token lives only in the platform namespace.

## Private CA: a Kubernetes API server

Internal services and Kubernetes API servers use their own CA and are often reached by IP. Put the CA in a ConfigMap and name a DNS entry from the server certificate (`kubernetes` is in every API server certificate):

```bash
kubectl -n zelkor create configmap kube-prod-ca --from-file=ca.crt=./kube-prod-ca.crt
kubectl -n zelkor create secret generic kube-prod-token \
  --from-literal=credential="Bearer $READONLY_SA_TOKEN"
```

```yaml
workspace:
  tools:
    httpApis:
      - name: kube-prod
        url: https://10.0.0.5:6443
        credential:
          secretRef: kube-prod-token
        tls:
          caConfigMap: kube-prod-ca
          serverName: kubernetes
        rules:
          - action: Deny          # secrets in any namespace
            path: {type: RegularExpression, value: "/secrets(/|$)"}
          - action: Allow
            methods: [GET]
```

There is no switch to skip certificate checks: a wrong CA or name fails the call with `503`.

## Limits

- Rules see the method and path, not the request body.
- Without `consumers`, every API is available to every agent in the workspace. List the callers that need it. Per-team scoping and human approval of risky calls are not part of Community Edition.
- Rules on what a call sends (amounts, target accounts) belong to an MCP server for that system, not to the relay.
