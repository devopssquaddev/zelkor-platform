# HolmesGPT (Kubernetes troubleshooting)

## Business Case

**Original Case:** [HolmesGPT](https://github.com/robusta-dev/holmesgpt) investigates Kubernetes incidents: it reads pods, events and logs with `kubectl`, finds the cause and proposes a fix. Run unmodified, it holds a kubeconfig and an LLM key, and nothing stops it from deleting what it reads.

On Zelkor it reads freely and changes nothing without a human. Its pod holds no cluster credential and no model key.

## Zelkor Features Demonstrated

- **Read-only relay**: `kubectl` reaches the cluster through a platform HTTP API relay. The gateway adds a read-only token; `GET` passes, Secrets, `exec`, `port-forward`, `proxy` and every write get `403`.
- **Writes behind approval (Zelkor Pro)**: changes go only through a Kubernetes MCP server behind the approval interposer. The tool answers "pending approval" at once, Alertmanager notifies your team, one approval runs the change exactly once, and the outcome continues HolmesGPT's conversation.
- **Budget and fallback**: LLM calls go through the AI Gateway with HolmesGPT's own key: a virtual model falls back on `429`/`5xx`; a Pro `AITeam` budget answers `429` past the cap.
- **gVisor** pod, one Langfuse trace per run.

## Architecture

```mermaid
---
config:
  theme: neutral
---
flowchart LR
  client["Client /api/chat"] --> front["Gateway (X-Graph-ID)"]
  subgraph ns ["Zelkor Platform"]
    front --> worker["holmesgpt (gVisor)"]
    worker -->|"kubectl"| relay["Relay kube-local (GET only)"]
    worker -->|"k8s__* writes"| mcp["MCP gateway"]
    mcp --> ask["Pro approvals"]
    ask -->|"after approval"| k8smcp["kubernetes-mcp-server"]
    worker --> gw["AI Gateway /v1"]
  end
  relay -->|"read-only token"| api["Kubernetes API"]
  k8smcp -->|"write SA, target ns only"| api
  ask -.->|"alert"| am["Alertmanager"]
```

## Prerequisites

- Zelkor CE 2.5.10 installed; `zelkor env use` points at it; RuntimeClass `gvisor`
- Docker on PATH (unless `ZELKOR_SKIP_BUILD=1`)
- For writes: Zelkor Pro with approvals, and Alertmanager

## 1. Read-only access (CE)

The relay token lives in the platform namespace (`zelkor` below):

```bash
kubectl -n zelkor apply -f examples/armored-agents/holmesgpt/platform/read-rbac.yaml
kubectl -n zelkor create secret generic holmes-kube-read \
  --from-literal=credential="Bearer $(kubectl -n zelkor create token holmes-kube-read --duration=8760h)"
helm upgrade zelkor-platform charts/zelkor-platform -n zelkor --reuse-values \
  -f examples/armored-agents/holmesgpt/platform/platform-values.yaml
```

`platform-values.yaml` adds the relay `kube-local` (this cluster's API, CA from `kube-root-ca.crt`) and the virtual model `holmes-default`; set its `models` to ids your gateway serves. For another cluster, add one `httpApis` entry per cluster (its URL, CA and read-only token) and list the names in `HOLMES_KUBE_APIS`: each becomes a `kubectl` context.

## 2. Gated writes (Pro)

Install the Kubernetes MCP server with a ServiceAccount that may write only in the target namespace (`shop` in the file):

```bash
helm upgrade --install k8s-mcp oci://ghcr.io/containers/charts/kubernetes-mcp-server --version 0.2.0 \
  -n zelkor -f examples/armored-agents/holmesgpt/platform/k8s-mcp-values.yaml
```

Then install the Pro umbrella with `platform/pro-values.yaml` (fill the Alertmanager URL, confirm-page host, OIDC and resume settings) and apply `platform/aiteam.yaml` for HolmesGPT's budget. Every write tool HolmesGPT may use has an `Ask` rule. Moving an existing CE release onto the umbrella with `helm upgrade` does not install CRDs: apply `charts/zelkor-pro/crds/` from the Pro chart first.

## 3. Deploy and ask

Set `HOLMES_KUBE_APIS`, `HOLMES_WRITE_BACKEND` (`k8s`, or empty for read-only) and `HOLMES_MODEL` in `values.yaml`, then:

```bash
zelkor deploy -f examples/armored-agents/holmesgpt/values.yaml   # Pro: add --platform-chart <zelkor-pro chart>
zelkor run --graph-id holmesgpt --input "Why is the checkout deployment in shop not ready?"
```

HolmesGPT's own API works on the agent route:

```bash
curl -s https://agents.example.com/api/chat -H "X-Graph-ID: holmesgpt" -H "Authorization: Bearer $TOKEN" \
  -d '{"ask": "Restart checkout in shop"}'
# {"analysis": "... waits for approval ...", "conversation_id": "<thread>", ...}
```

Send `conversation_id` to continue. After the approval, the outcome lands on the same conversation and HolmesGPT checks the rollout. `/api/chat` answers `422` for what it cannot honour: `stream`, `enable_tool_approval` (Zelkor approvals gate writes), a per-request `model`.

## Check it

| Ask | Result |
| :--- | :--- |
| "List pods in shop" | `kubectl get pods` through the relay |
| "Delete pod x" via kubectl / "show secret y" | `403` from the relay; HolmesGPT reports it |
| "Restart checkout" | pending approval; alert in Alertmanager; one restart after approve, nothing after deny or timeout |
| Budget used up | `429` from the gateway |

## What Zelkor adds

`graph.py` runs one HolmesGPT turn per run with the upstream library (`Config` → `build_chat_messages` → `call`) in its own venv: HolmesGPT 0.49.0 pins its own FastAPI and MCP versions and declares Python `<3.14`; it is installed with `--ignore-requires-python` on the Aegra image's 3.14 and runs there unchanged.

| Wrap rule | Why |
| :--- | :--- |
| Built-in toolsets off except `kubernetes/core` and `kubernetes/logs` | No `bash`, no internet |
| MCP toolset limited to the four gated write tools, with the run's JWT and thread id | An approval's outcome returns to this thread |
| A turn whose input is an approval outcome gets no write tools | It reports or verifies with `kubectl`; a denied change is never retried |
| `kube_relay.py` serves each relay on loopback and adds the agent's gateway key | The pod holds no cluster credential and no ServiceAccount token (`automountServiceAccountToken: false`) |
| LLM requests are reduced to plain OpenAI messages; earlier turns reach the model as question and answer | The guardrails hop accepts only OpenAI fields and keeps only the current turn's tool messages |
| HolmesGPT's own tool approval stays off | Zelkor approvals are the enforcement point |

Limits: HolmesGPT's inner LLM and tool calls appear in Langfuse as the graph step, not as one span per tool. The Kubernetes MCP Service must be named `k8s` (the extra backend's name); `k8s-mcp-values.yaml` sets it. Upstream: [robusta-dev/holmesgpt](https://github.com/robusta-dev/holmesgpt) `0.49.0`, Apache-2.0 (`/app/LICENSE.holmesgpt`).
