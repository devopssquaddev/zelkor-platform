---
title: Sandbox Isolation
description: Where generated code runs and how agents are shielded from the host node.
type: explanation
sidebar_group: Architecture
sidebar_order: 5
audience: human
edition: all
---

# Sandbox Isolation

*Where generated code runs: The agent delegates execution to a separate pod running a hardened sandbox runtime.*

When an agent needs to execute generated Python code or manipulate files, it does not do so in its own container. Zelkor isolates code execution to protect the cluster and the agent itself.

The core advantage: **the self-hosted agent runtime** — bring the agent you already wrote, and any code it generates executes in an isolated sandbox pod so it cannot break out or compromise the system.

```mermaid
---
config:
  theme: neutral
---
flowchart TB
  subgraph Node[Kubernetes Node]
    subgraph AgentPod[Agent Pod]
      Agent[Agent Worker]
    end
    
    subgraph SandboxPod[Sandbox Pod]
      gVisor[gVisor / Kata Runtime]
      Worker[Code Execution Worker]
      gVisor -- "isolates" --> Worker
    end
  end

  Agent -- "MCP Execute" --> Worker
```

## The Boundary

You configure the **Agent** to use the sandbox tool. The platform provisions the **Sandbox Pods** using hardware or kernel-level virtualization.

Instead of running arbitrary `exec()` calls in-memory, the agent uses the platform's Sandbox MCP. The code is sent to a dedicated pool of sandbox workers. 

In **Community Edition**, these workers use gVisor to intercept syscalls and isolate the kernel. In **Enterprise**, they use Kata Containers for hardware-level virtual machine isolation. Generated code cannot break out of that pod onto the node.

| Hop | From → to | What holds the boundary |
| :--- | :--- | :--- |
| 1 | Agent → MCP gateway (`MCP_URL`) | Tenant JWT; the agent sees only the tools its scope allows |
| 2 | MCP gateway → Sandbox MCP | The agent pod has no sandbox worker address and cannot skip this hop |
| 3 | Sandbox MCP → sandbox worker pod | Worker runs on RuntimeClass `gvisor` (`runsc`): a user-space kernel, not the node's kernel |
| 4 | Sandbox worker → anywhere | No outbound network; no host mounts or container runtime socket |

The stock worker image includes pandas and numpy. It has no outbound network, so packages are installed in the image, not by the code that runs. Extra libraries are an image built `FROM` that worker. The warm pool runs that one image. Steps: [Add Python libraries to the sandbox](sandbox-python-libraries.md).

[//]: # (zelkor-proof shell-moved begin)
### Proof: Generated code runs off the host kernel, away from the server

**Problem.** If an agent is compromised, or an executor or tool-argument bug turns its input into shell commands, that code runs wherever `exec()` runs. In many stacks that is the agent pod or the tool server's own container, on the node's kernel, next to the model keys and the server's settings.

**Where it holds.** Agent → MCP gateway → Sandbox MCP server → sandbox worker pod on RuntimeClass `gvisor`. The agent pod cannot connect to a worker directly, and the code never runs in the sandbox server's pod.

```bash
$ kubectl get runtimeclass gvisor -o jsonpath='{.handler}'
$ kubectl -n zelkor get pods -l 'app.kubernetes.io/component in (mcp-sandbox,mcp-sandbox-worker)' -o custom-columns=POD:.metadata.name,RUNTIME:.spec.runtimeClassName
$ kubectl -n zelkor get deploy <agent-deployment> -o jsonpath='rc=[{.spec.template.spec.runtimeClassName}]'
$ kubectl -n zelkor exec deploy/<agent-deployment> -c agent -- uname -r
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox-worker-0 -- uname -r
$ kubectl -n zelkor exec deploy/<agent-deployment> -c agent -- python3 -c 'import socket; s=socket.socket(); s.settimeout(3); print(s.connect_ex(("zelkor-platform-mcp-sandbox-worker-0", 8081)))'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox-worker-0 -- sh -c 'for p in /host /var/run/docker.sock /run/containerd/containerd.sock; do test -e $p && echo "$p present" || echo "$p not there"; done'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox-worker-0 -- sh -c 'mknod /tmp/blk b 8 0 2>&1 || true'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox-worker-0 -- sh -c 'env | cut -d= -f1 | grep -ciE "openai|anthropic|gemini|api_key" || true'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox-worker-0 -- python3 -c 'import socket; s=socket.socket(); s.settimeout(3); print(s.connect_ex(("1.1.1.1", 443)))'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox -- sh -c 'env | cut -d= -f1 | grep -vE "_(SERVICE_HOST|SERVICE_PORT|PORT)(_|$)" | grep -ciE "^AUTH_|JWKS|TENANT|DATABASE|PASSWORD|POSTGRES|LANGFUSE|OPENAI|ANTHROPIC|GEMINI|API_KEY" || true'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox -- python3 -c 'import os,socket; s=socket.socket(); s.settimeout(3); print(s.connect_ex((os.environ["KUBERNETES_SERVICE_HOST"], 443)))'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox-worker-0 -- sh -c 'env | cut -d= -f1 | grep -vE "_(SERVICE_HOST|SERVICE_PORT|PORT)(_|$)" | grep -ciE "^AUTH_|JWKS|TENANT|DATABASE|PASSWORD|POSTGRES|LANGFUSE|OPENAI|ANTHROPIC|GEMINI|API_KEY" || true'
$ kubectl -n zelkor exec deploy/zelkor-platform-mcp-sandbox-worker-0 -- python3 -c 'import os,socket; s=socket.socket(); s.settimeout(3); print(s.connect_ex((os.environ["KUBERNETES_SERVICE_HOST"], 443)))'
```

**Result.** RuntimeClass `gvisor` uses handler `runsc`; the three sandbox workers report it, the sandbox server pods and the agent pod report none (`rc=[]`). The agent pod sees the host kernel (`6.1.0-44-amd64`); the worker sees `4.19.0-gvisor`. The agent pod's connect to a worker on port 8081 returns `111` (connection refused). In the worker: no `/host`, no Docker or containerd socket, creating a block device fails with `Operation not permitted`, no model API key name is in the environment (`0`), and a connection to `1.1.1.1:443` returns `111` (connection refused). The sandbox server's environment holds 6 server settings (JWT, tenants, database, model keys) and it reaches the Kubernetes API (`0`); the worker holds none of them (`0`) and its connection to the Kubernetes API returns `111` (connection refused).

Every command exited 0 on a lab cluster running chart `2.5.10` on 2026-12-15. Security promises: Code Execution, Network Isolation ([threat model](threat-model.md#_3-security-promises-ce)).

[//]: # (zelkor-proof shell-moved end)

## Which nodes run the sandbox

The agent pod stays on the normal runtime. Only the sandbox worker asks for RuntimeClass `gvisor`.

On a containerd cluster, Zelkor can install `runsc`, but that restarts the node runtime. An existing-cluster install does this only when you opt in and name a sandbox pool. Workers then run only on nodes labeled `zelkor.io/gvisor-ready=true`. Kind installs gVisor on its single node without that flag.

OpenShift and CRI-O cannot take this installer. GKE Sandbox and Talos already provide the runtime; Zelkor uses that RuntimeClass and does not install `runsc`. The install choice is in [Production Install](production.md).
