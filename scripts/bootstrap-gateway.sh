#!/usr/bin/env bash
# Idempotent Envoy Gateway + Envoy AI Gateway bootstrap for customer Kubernetes.
# Also used by ./install.sh (kind). Skip controllers when already healthy or --skip-* is set.
# Does not patch envoy-gateway-config on a pre-existing EG unless --patch-extension-manager
# or Zelkor already owns that install.
set -euo pipefail

ZELKOR_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=lib/bootstrap-ownership.sh
source "${ZELKOR_REPO_ROOT}/scripts/lib/bootstrap-ownership.sh"
# shellcheck source=lib/gateway-policies.sh
source "${ZELKOR_REPO_ROOT}/scripts/lib/gateway-policies.sh"

ENVOY_GATEWAY_VERSION="${ENVOY_GATEWAY_VERSION:-v1.10.0}"
# Envoy AI Gateway is now "Agent Router" (Agentic AI Foundation); repo moved to
# theagentrouter/agent-router. Same code, maintainers, Apache-2.0 license, and the
# docker.io/envoyproxy/ai-gateway{,-crds}-helm OCI charts keep their names. v1.2.1 is an
# upstream security/stability patch with no API/CRD changes. Pin: component_compatibility_matrix.md.
AI_GATEWAY_HELM_VERSION="${AI_GATEWAY_HELM_VERSION:-v1.2.1}"
ROLLOUT_WAIT_TIMEOUT="${ROLLOUT_WAIT_TIMEOUT:-5m}"
HELM_INSTALL_TIMEOUT="${HELM_INSTALL_TIMEOUT:-15m}"

SKIP_ENVOY_GATEWAY=0
SKIP_AI_GATEWAY=0
PATCH_EXTENSION_MANAGER=0
PRINT_CONFIG=0
# Rate-limit counter store (spec: requirements_pro_budgets_routing.md § Valkey state per profile).
# ephemeral: in-memory Deployment; a restart resets every window. persistent: StatefulSet + PVC + AOF.
RATELIMIT_STORE="${ZELKOR_RATELIMIT_STORE:-ephemeral}"
RATELIMIT_REDIS_STORAGE="${ZELKOR_RATELIMIT_REDIS_STORAGE:-1Gi}"
RATELIMIT_REDIS_STORAGE_CLASS="${ZELKOR_RATELIMIT_REDIS_STORAGE_CLASS:-}"
ENABLE_LUA=0
# Namespace whose pods labelled zelkor.io/ratelimit-reader=true may read the counters (Zelkor Pro
# budget status). Empty = nobody but envoy-ratelimit reaches the store.
RATELIMIT_READER_NAMESPACE="${ZELKOR_RATELIMIT_READER_NAMESPACE:-}"
# Namespace whose pods labelled zelkor.io/metrics-reader=true may scrape the gateway's metrics ports
# (Zelkor Pro adaptive routing reads the AI Gateway ext-proc metrics). Empty = closed.
METRICS_READER_NAMESPACE="${ZELKOR_METRICS_READER_NAMESPACE:-}"
KUBECONFIG_FILE=""
KUBE_CONTEXT=""
KUBECTL_ARGS=()
HELM_ARGS=()

# zelkor-gateway-policies values that open the metrics ports to the reader pods (one --set per line).
gateway_policies_monitoring_sets() {
  [[ -n "$METRICS_READER_NAMESPACE" ]] || return 0
  printf '%s\n' "--set=monitoring.namespaceSelector.kubernetes\\.io/metadata\\.name=${METRICS_READER_NAMESPACE}" \
    "--set-string=monitoring.podSelector.zelkor\\.io/metrics-reader=true"
}

usage() {
  cat <<'EOF'
Usage: ./scripts/bootstrap-gateway.sh [OPTIONS]

Installs Envoy Gateway and Envoy AI Gateway when missing. Idempotent.

Options:
  --skip-envoy-gateway         Skip EG install and ConfigMap patch (shared-gateway tenant)
  --skip-ai-gateway            Skip AI Gateway Helm install
  --patch-extension-manager    Explicitly replace envoy-gateway-config (restarts EG; cluster-wide)
  --ratelimit-store MODE       ephemeral (default; counters reset on restart) or persistent
                               (StatefulSet + PVC + AOF, rate limit fails closed, 2 rate-limit replicas)
  --enable-lua                 Allow Lua EnvoyExtensionPolicy (cluster-wide; Zelkor Pro budget routing)
  --ratelimit-reader-namespace NS
                               Let pods labelled zelkor.io/ratelimit-reader=true in NS read the
                               rate-limit counters as a read-only user (Zelkor Pro budget status)
  --metrics-reader-namespace NS
                               Let pods labelled zelkor.io/metrics-reader=true in NS scrape the
                               gateway metrics ports (Zelkor Pro adaptive routing)
  --print-config               Print the rendered EG config and rate-limit store manifests; no cluster access
  --kubeconfig PATH            kubectl / helm kubeconfig
  --kube-context NAME          kubectl context / helm kube-context
  -h, --help                   Show this help

Examples:
  # Greenfield or layered routing (install both)
  ./scripts/bootstrap-gateway.sh

  # EG exists; add AI Gateway extension
  ./scripts/bootstrap-gateway.sh --skip-envoy-gateway --patch-extension-manager

  # Both already installed (Zelkor tenant only)
  ./scripts/bootstrap-gateway.sh --skip-envoy-gateway --skip-ai-gateway
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --kubeconfig)
      [[ $# -ge 2 ]] || { echo "missing value for --kubeconfig" >&2; exit 2; }
      KUBECONFIG_FILE="$2"
      shift
      ;;
    --kube-context)
      [[ $# -ge 2 ]] || { echo "missing value for --kube-context" >&2; exit 2; }
      KUBE_CONTEXT="$2"
      shift
      ;;
    --skip-envoy-gateway) SKIP_ENVOY_GATEWAY=1 ;;
    --skip-ai-gateway) SKIP_AI_GATEWAY=1 ;;
    --patch-extension-manager) PATCH_EXTENSION_MANAGER=1 ;;
    --ratelimit-store)
      [[ $# -ge 2 ]] || { echo "missing value for --ratelimit-store" >&2; exit 2; }
      RATELIMIT_STORE="$2"
      shift
      ;;
    --enable-lua) ENABLE_LUA=1 ;;
    --ratelimit-reader-namespace)
      [[ $# -ge 2 ]] || { echo "missing value for --ratelimit-reader-namespace" >&2; exit 2; }
      RATELIMIT_READER_NAMESPACE="$2"
      shift
      ;;
    --metrics-reader-namespace)
      [[ $# -ge 2 ]] || { echo "missing value for --metrics-reader-namespace" >&2; exit 2; }
      METRICS_READER_NAMESPACE="$2"
      shift
      ;;
    --print-config) PRINT_CONFIG=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown flag: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

case "$RATELIMIT_STORE" in
  ephemeral) RATELIMIT_FAIL_CLOSED=false; RATELIMIT_REPLICAS=1 ;;
  persistent) RATELIMIT_FAIL_CLOSED=true; RATELIMIT_REPLICAS=2 ;;
  *) echo "--ratelimit-store must be ephemeral or persistent, got: ${RATELIMIT_STORE}" >&2; exit 2 ;;
esac

need() {
  command -v "$1" >/dev/null 2>&1 || { echo "missing required command: $1" >&2; exit 1; }
}

if [[ -n "$KUBECONFIG_FILE" ]]; then
  KUBECTL_ARGS+=(--kubeconfig "$KUBECONFIG_FILE")
  HELM_ARGS+=(--kubeconfig "$KUBECONFIG_FILE")
fi
if [[ -n "$KUBE_CONTEXT" ]]; then
  KUBECTL_ARGS+=(--context "$KUBE_CONTEXT")
  HELM_ARGS+=(--kube-context "$KUBE_CONTEXT")
fi

deployment_available() {
  local ns="$1"
  local name="$2"
  local available
  available=$(kubectl "${KUBECTL_ARGS[@]}" get deployment "$name" -n "$ns" \
    -o jsonpath='{.status.conditions[?(@.type=="Available")].status}' 2>/dev/null || true)
  [[ "$available" == "True" ]]
}

wait_rollout() {
  local ns="$1"
  local name="$2"
  kubectl "${KUBECTL_ARGS[@]}" rollout status "deployment/${name}" -n "$ns" --timeout="$ROLLOUT_WAIT_TIMEOUT"
}

_install_gateway_policies() {
  local policies_chart="${ZELKOR_REPO_ROOT}/charts/zelkor-gateway-policies"
  if [[ ! -d "${policies_chart}" ]]; then
    echo "  WARN: ${policies_chart} missing — skip zelkor-gateway-policies"
    return 0
  fi
  if [[ "${ZELKOR_SKIP_GATEWAY_POLICIES:-0}" == "1" ]]; then
    echo "skip zelkor-gateway-policies (shared/brownfield)"
    return 0
  fi
  local gw_name gw_ns listeners_json
  gw_name="${ZELKOR_GATEWAY_POLICIES_GATEWAY_NAME:-zelkor-platform-gateway}"
  gw_ns="${ZELKOR_GATEWAY_POLICIES_GATEWAY_NAMESPACE:-default}"
  if [[ -n "${ZELKOR_GATEWAY_POLICIES_LISTENERS_JSON:-}" ]]; then
    listeners_json="$ZELKOR_GATEWAY_POLICIES_LISTENERS_JSON"
  else
    GATEWAY_POLICIES_HELM_SET_SCAN=()
    listeners_json="$(gateway_policies_listeners_json)"
  fi
  local listener_sets=()
  while IFS= read -r line; do
    [[ -n "$line" ]] && listener_sets+=("$line")
  done < <(LISTENERS_JSON="$listeners_json" python3 -c 'import json, os
for i, item in enumerate(json.loads(os.environ["LISTENERS_JSON"])):
    port = item["port"] if isinstance(item, dict) else item
    print(f"--set=listeners[{i}].port={int(port)}")')
  local monitoring_sets=()
  while IFS= read -r line; do
    [[ -n "$line" ]] && monitoring_sets+=("$line")
  done < <(gateway_policies_monitoring_sets)
  echo "Installing zelkor-gateway-policies (envoy-gateway-system)..."
  helm upgrade --install zelkor-gateway-policies "${policies_chart}" \
    "${HELM_ARGS[@]}" \
    --namespace envoy-gateway-system \
    --create-namespace \
    --set "gateway.name=${gw_name}" \
    --set "gateway.namespace=${gw_ns}" \
    "${listener_sets[@]}" \
    "${monitoring_sets[@]+"${monitoring_sets[@]}"}" \
    --wait --timeout 3m
}

_aigw_mcp_seed_from_helm() {
  helm "${HELM_ARGS[@]}" get values aieg -n envoy-ai-gateway-system -o json 2>/dev/null \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(((d.get("controller") or {}).get("mcp") or {}).get("sessionEncryption", {}).get("seed") or "")' \
    2>/dev/null || true
}

# AI Gateway >= v1.2.0 generates a random MCP session seed on install and keeps it in the
# <fullname>-mcp-session-encryption Secret. Only an explicit ZELKOR_MCP_SESSION_SEED overrides it.
_ensure_aigw_mcp_session_seed() {
  [[ -n "${ZELKOR_MCP_SESSION_SEED:-}" ]] || return 0
  if ! deployment_available envoy-ai-gateway-system ai-gateway-controller; then
    return 0
  fi
  if [[ "$(_aigw_mcp_seed_from_helm)" == "$ZELKOR_MCP_SESSION_SEED" ]]; then
    echo "MCP session encryption seed already set on aieg release"
    return 0
  fi
  local seed_file
  seed_file="$(mktemp)"
  trap 'rm -f "$seed_file"' RETURN
  printf '%s' "$ZELKOR_MCP_SESSION_SEED" >"$seed_file"
  echo "Setting MCP session encryption seed on envoy-ai-gateway (aieg) release..."
  helm upgrade aieg oci://docker.io/envoyproxy/ai-gateway-helm \
    "${HELM_ARGS[@]}" \
    --version "$AI_GATEWAY_HELM_VERSION" \
    --namespace envoy-ai-gateway-system \
    --reuse-values \
    --set-file "controller.mcp.sessionEncryption.seed=${seed_file}" \
    --wait --timeout 5m
}

RATELIMIT_REDIS_SECRET=envoy-ratelimit-redis-auth
# Read-only Valkey user `ratelimit-reader` (GET/SCAN/TTL; no writes, no admin commands).
RATELIMIT_READER_SECRET=envoy-ratelimit-redis-reader

render_eg_config() {
  local lua_line=""
  [[ "$ENABLE_LUA" -eq 1 ]] && lua_line=$'\n  enableLua: true'
  cat <<EOF
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: EnvoyGateway
extensionApis:
  enableBackend: true
  enableEnvoyPatchPolicy: true${lua_line}
extensionManager:
  hooks:
    xdsTranslator:
      translation:
        listener:
          includeAll: true
        route:
          includeAll: true
        cluster:
          includeAll: true
        secret:
          includeAll: true
      post:
        - Translation
        - Cluster
        - Route
  service:
    fqdn:
      hostname: ai-gateway-controller.envoy-ai-gateway-system.svc.cluster.local
      port: 1063
gateway:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
logging:
  level:
    default: info
provider:
  kubernetes:
    rateLimitDeployment:
      replicas: ${RATELIMIT_REPLICAS}
      container:
        image: docker.io/envoyproxy/ratelimit:5ae0682e
      patch:
        type: StrategicMerge
        value:
          spec:
            template:
              spec:
                containers:
                - imagePullPolicy: IfNotPresent
                  name: envoy-ratelimit
                  env:
                  - name: REDIS_AUTH
                    valueFrom:
                      secretKeyRef:
                        name: ${RATELIMIT_REDIS_SECRET}
                        key: password
    shutdownManager:
      image: envoyproxy/gateway:v1.10.0
  type: Kubernetes
rateLimit:
  failClosed: ${RATELIMIT_FAIL_CLOSED}
  backend:
    type: Redis
    redis:
      url: envoy-ratelimit-redis.envoy-gateway-system.svc:6379
EOF
}

EG_CM_BODY="$(render_eg_config)"

# Valkey for rate-limit counters. Only envoy-ratelimit may connect (NetworkPolicy) and it must
# authenticate (requirepass; the password lives only in the Secret). maxmemory + noeviction:
# a full store refuses writes instead of silently dropping budget counters.
render_ratelimit_redis() {
  local kind=Deployment volume_mounts="" claims="" spec_extra=""
  local store_args=(--save "" --appendonly no)
  if [[ "$RATELIMIT_STORE" == "persistent" ]]; then
    kind=StatefulSet
    store_args=(--dir /data --appendonly yes --appendfsync everysec)
    spec_extra="  serviceName: envoy-ratelimit-redis"
    volume_mounts=$'          volumeMounts:\n            - name: data\n              mountPath: /data'
    claims=$'  volumeClaimTemplates:\n    - metadata:\n        name: data\n      spec:\n        accessModes: ["ReadWriteOnce"]'
    [[ -n "$RATELIMIT_REDIS_STORAGE_CLASS" ]] && claims+=$'\n'"        storageClassName: ${RATELIMIT_REDIS_STORAGE_CLASS}"
    claims+=$'\n        resources:\n          requests:\n'"            storage: ${RATELIMIT_REDIS_STORAGE}"
  fi
  local reader_from=""
  if [[ -n "$RATELIMIT_READER_NAMESPACE" ]]; then
    reader_from=$'\n        - namespaceSelector:\n            matchLabels:\n'"              kubernetes.io/metadata.name: ${RATELIMIT_READER_NAMESPACE}"$'\n          podSelector:\n            matchLabels:\n              zelkor.io/ratelimit-reader: "true"'
  fi
  local extra_args="" arg
  for arg in "${store_args[@]}"; do
    extra_args+=$'\n'"            - \"${arg}\""
  done
  cat <<EOF
apiVersion: v1
kind: Service
metadata:
  name: envoy-ratelimit-redis
  namespace: envoy-gateway-system
  labels:
    app.kubernetes.io/name: envoy-ratelimit-redis
    app.kubernetes.io/part-of: zelkor
spec:
  selector:
    app.kubernetes.io/name: envoy-ratelimit-redis
  ports:
    - name: redis
      port: 6379
      targetPort: 6379
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: envoy-ratelimit-redis-ingress
  namespace: envoy-gateway-system
  labels:
    app.kubernetes.io/name: envoy-ratelimit-redis
    app.kubernetes.io/part-of: zelkor
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: envoy-ratelimit-redis
  policyTypes: [Ingress]
  ingress:
    - from:
        - podSelector:
            matchLabels:
              app.kubernetes.io/name: envoy-ratelimit${reader_from}
      ports:
        - protocol: TCP
          port: 6379
---
apiVersion: apps/v1
kind: ${kind}
metadata:
  name: envoy-ratelimit-redis
  namespace: envoy-gateway-system
  labels:
    app.kubernetes.io/name: envoy-ratelimit-redis
    app.kubernetes.io/part-of: zelkor
    zelkor.io/ratelimit-store: ${RATELIMIT_STORE}
spec:
  replicas: 1
${spec_extra}
  selector:
    matchLabels:
      app.kubernetes.io/name: envoy-ratelimit-redis
  template:
    metadata:
      labels:
        app.kubernetes.io/name: envoy-ratelimit-redis
        app.kubernetes.io/part-of: zelkor
    spec:
      securityContext:
        runAsNonRoot: true
        runAsUser: 999
        runAsGroup: 1000
        fsGroup: 1000
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: redis
          image: docker.io/valkey/valkey:9.1.2-alpine
          imagePullPolicy: IfNotPresent
          # Passwords go into a 0600 config file, not argv (visible in ps).
          command: ["sh", "-c"]
          args:
            - umask 077 && printf 'requirepass %s\nuser ratelimit-reader on >%s ~* resetchannels -@all +get +mget +scan +ttl +pttl +ping\n' "\$REDIS_PASSWORD" "\$READER_PASSWORD" > /tmp/auth.conf && exec valkey-server /tmp/auth.conf "\$@"
            - valkey-server
            - "--maxmemory"
            - "96mb"
            - "--maxmemory-policy"
            - "noeviction"${extra_args}
          env:
            - name: REDIS_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${RATELIMIT_REDIS_SECRET}
                  key: password
            - name: READER_PASSWORD
              valueFrom:
                secretKeyRef:
                  name: ${RATELIMIT_READER_SECRET}
                  key: password
          securityContext:
            allowPrivilegeEscalation: false
            capabilities:
              drop: ["ALL"]
          ports:
            - containerPort: 6379
              name: redis
${volume_mounts}
          resources:
            requests:
              cpu: 25m
              memory: 32Mi
            limits:
              cpu: 200m
              memory: 128Mi
          livenessProbe:
            tcpSocket:
              port: 6379
            initialDelaySeconds: 5
            periodSeconds: 10
          readinessProbe:
            tcpSocket:
              port: 6379
            initialDelaySeconds: 2
            periodSeconds: 5
${claims}
EOF
  if [[ "$RATELIMIT_STORE" == "persistent" ]]; then
    cat <<'EOF'
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: envoy-ratelimit
  namespace: envoy-gateway-system
  labels:
    app.kubernetes.io/part-of: zelkor
spec:
  minAvailable: 1
  selector:
    matchLabels:
      app.kubernetes.io/name: envoy-ratelimit
EOF
  fi
}

ensure_password_secret() {
  local name="$1"
  if kubectl "${KUBECTL_ARGS[@]}" get secret "$name" -n envoy-gateway-system >/dev/null 2>&1; then
    return 0
  fi
  echo "Creating rate-limit Redis password Secret (${name})..."
  # Hex only: envoyproxy/ratelimit reads REDIS_AUTH "user:password" when it contains a colon.
  python3 -c 'import secrets; print(secrets.token_hex(24), end="")' \
    | kubectl "${KUBECTL_ARGS[@]}" create secret generic "$name" \
        -n envoy-gateway-system --from-file=password=/dev/stdin >/dev/null
  kubectl "${KUBECTL_ARGS[@]}" label secret "$name" -n envoy-gateway-system \
    app.kubernetes.io/part-of=zelkor --overwrite >/dev/null
}

apply_ratelimit_redis() {
  # persistent is sticky: an ephemeral re-run never replaces the StatefulSet and its PVC.
  if [[ "$RATELIMIT_STORE" == "ephemeral" ]] \
    && kubectl "${KUBECTL_ARGS[@]}" get statefulset envoy-ratelimit-redis -n envoy-gateway-system >/dev/null 2>&1; then
    echo "Rate-limit Redis is persistent on this cluster; keeping it (pass --ratelimit-store persistent)"
    RATELIMIT_STORE=persistent RATELIMIT_FAIL_CLOSED=true RATELIMIT_REPLICAS=2
    EG_CM_BODY="$(render_eg_config)"
  fi
  echo "Ensuring Envoy Gateway rate-limit Redis (envoy-ratelimit-redis, ${RATELIMIT_STORE})..."
  ensure_password_secret "$RATELIMIT_REDIS_SECRET"
  ensure_password_secret "$RATELIMIT_READER_SECRET"
  if [[ "$RATELIMIT_STORE" == "persistent" ]]; then
    kubectl "${KUBECTL_ARGS[@]}" delete deployment envoy-ratelimit-redis -n envoy-gateway-system --ignore-not-found
  fi
  render_ratelimit_redis | kubectl "${KUBECTL_ARGS[@]}" apply -f -
  if [[ "$RATELIMIT_STORE" == "persistent" ]]; then
    kubectl "${KUBECTL_ARGS[@]}" rollout status statefulset/envoy-ratelimit-redis -n envoy-gateway-system \
      --timeout="$ROLLOUT_WAIT_TIMEOUT"
  else
    wait_rollout envoy-gateway-system envoy-ratelimit-redis
  fi
}

apply_extension_config() {
  apply_ratelimit_redis
  local eg_cm_current
  eg_cm_current=$(kubectl "${KUBECTL_ARGS[@]}" get configmap envoy-gateway-config -n envoy-gateway-system \
    -o jsonpath='{.data.envoy-gateway\.yaml}' 2>/dev/null || true)

  if [[ "${eg_cm_current%$'\n'}" == "${EG_CM_BODY%$'\n'}" ]]; then
    echo "Envoy Gateway extension config unchanged; skipping patch"
    return 0
  fi

  echo "Applying Envoy Gateway AI extension config..."
  kubectl "${KUBECTL_ARGS[@]}" apply -f - <<EOF
apiVersion: v1
kind: ConfigMap
metadata:
  name: envoy-gateway-config
  namespace: envoy-gateway-system
data:
  envoy-gateway.yaml: |
$(printf '%s\n' "$EG_CM_BODY" | sed 's/^/    /')
EOF
  echo "Restarting Envoy Gateway controller..."
  kubectl "${KUBECTL_ARGS[@]}" rollout restart deployment/envoy-gateway -n envoy-gateway-system
  wait_rollout envoy-gateway-system envoy-gateway
}

if [[ "$PRINT_CONFIG" -eq 1 ]]; then
  printf '%s\n---\n' "$EG_CM_BODY"
  render_ratelimit_redis
  printf -- '---\n# zelkor-gateway-policies values\n'
  gateway_policies_monitoring_sets
  exit 0
fi

need kubectl
need helm

if [[ "$SKIP_ENVOY_GATEWAY" -eq 0 ]]; then
  eg_ready=0
  if deployment_available envoy-gateway-system envoy-gateway; then
    eg_ready=1
  fi
  eg_owned=0
  if zelkor_ownership_owns envoy-gateway || zelkor_ownership_ns_owned envoy-gateway-system; then
    eg_owned=1
  fi
  eg_action="$(zelkor_eg_patch_action "$eg_ready" "$eg_owned" "$PATCH_EXTENSION_MANAGER" "$SKIP_AI_GATEWAY")"

  if [[ "$eg_ready" -eq 0 ]]; then
    echo "Deploying Envoy Gateway ${ENVOY_GATEWAY_VERSION}..."
    kubectl "${KUBECTL_ARGS[@]}" apply --server-side -f \
      "https://github.com/envoyproxy/gateway/releases/download/${ENVOY_GATEWAY_VERSION}/install.yaml"
    zelkor_ownership_annotate_ns envoy-gateway-system
    zelkor_ownership_record envoy-gateway
    apply_extension_config
  elif [[ "$eg_action" == "apply" ]]; then
    if [[ "$eg_owned" -eq 1 ]]; then
      echo "Envoy Gateway already ready (Zelkor-owned); ensuring extension config"
    else
      echo "WARNING: --patch-extension-manager replaces envoy-gateway-config and restarts Envoy Gateway (cluster ingress)."
    fi
    apply_extension_config
  elif [[ "$eg_action" == "fail" ]]; then
    cat >&2 <<'EOF'
error: Envoy Gateway is already running and was not installed by Zelkor.
Refusing to replace envoy-gateway-config (that restarts EG and can take down cluster ingress).

  Layered (your ingress fronts a Zelkor ClusterIP Gateway; no EG ConfigMap patch):
    ./scripts/bootstrap-gateway.sh --skip-envoy-gateway
    ./scripts/install-production.sh --topology layered --hosts-agents ... --hosts-langfuse ...

  Shared / attach to existing Gateway:
    ./scripts/bootstrap-gateway.sh --skip-envoy-gateway --skip-ai-gateway
    ./scripts/install-quickstart.sh --topology shared --gateway-class ... --parent-ref-name ... --parent-ref-namespace ...

  Explicitly add the AI Gateway hook (mutates their EG ConfigMap):
    ./scripts/bootstrap-gateway.sh --skip-envoy-gateway --patch-extension-manager
EOF
    exit 1
  else
    echo "Envoy Gateway already ready (not Zelkor-owned); not patching envoy-gateway-config"
  fi

  if ! deployment_available envoy-gateway-system envoy-gateway; then
    wait_rollout envoy-gateway-system envoy-gateway
  fi
elif [[ "$PATCH_EXTENSION_MANAGER" -eq 1 ]]; then
  echo "WARNING: --patch-extension-manager replaces envoy-gateway-config and restarts Envoy Gateway (cluster ingress)."
  apply_extension_config
else
  echo "skip Envoy Gateway (--skip-envoy-gateway)"
fi

if [[ "$SKIP_AI_GATEWAY" -eq 0 ]]; then
  if deployment_available envoy-ai-gateway-system ai-gateway-controller; then
    echo "Envoy AI Gateway already ready; skipping Helm install"
  else
    echo "Deploying Envoy AI Gateway ${AI_GATEWAY_HELM_VERSION}..."
    helm upgrade -i aieg-crd oci://docker.io/envoyproxy/ai-gateway-crds-helm \
      "${HELM_ARGS[@]}" \
      --version "$AI_GATEWAY_HELM_VERSION" \
      --namespace envoy-ai-gateway-system \
      --create-namespace \
      --timeout "$HELM_INSTALL_TIMEOUT"

    helm upgrade -i aieg oci://docker.io/envoyproxy/ai-gateway-helm \
      "${HELM_ARGS[@]}" \
      --version "$AI_GATEWAY_HELM_VERSION" \
      --namespace envoy-ai-gateway-system \
      --create-namespace \
      --wait \
      --timeout "$HELM_INSTALL_TIMEOUT"

    zelkor_ownership_annotate_ns envoy-ai-gateway-system
    zelkor_ownership_record ai-gateway
    wait_rollout envoy-ai-gateway-system ai-gateway-controller
  fi
else
  echo "skip Envoy AI Gateway (--skip-ai-gateway)"
fi

_install_gateway_policies
_ensure_aigw_mcp_session_seed

echo "bootstrap-gateway: done"
