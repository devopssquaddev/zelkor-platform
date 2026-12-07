#!/usr/bin/env bash
# Deploy Zelkor CE production (operator-cr + HA) onto an existing Kubernetes cluster.
# Does not create kind, install FinServe, or apply values-local.yaml.
#
#   OPENAI_API_KEY=sk-... ./scripts/install-production.sh \
#     --hosts-agents agents.example.com --hosts-langfuse langfuse.example.com
#
#   INSTALL_LOG_FILE=/tmp/zelkor-install.log   # default; INSTALL_LOG_FILE=off to disable
set -euo pipefail

ZELKOR_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=lib/cluster-install.sh
source "${ZELKOR_REPO_ROOT}/scripts/lib/cluster-install.sh"

cluster_install_init

SKIP_OPERATORS=0
GENERATE_PASSWORDS=0
TLS_ENABLED=0
CLUSTER_ISSUER=""
SERVICE_MONITOR=0

usage() {
  cat <<'EOF'
Usage: ./scripts/install-production.sh --hosts-agents HOST --hosts-langfuse HOST [OPTIONS]
       ./scripts/install-production.sh --profile perimeter --hosts-agents HOST [OPTIONS]

Deploy Zelkor Community Edition (production) onto an existing cluster.
Uses profiles/values-production.yaml (operator-cr, HA, NetworkPolicies).

Required:
  --hosts-agents HOST
  --hosts-langfuse HOST        (not with --profile perimeter)
  --jwt-issuer URL             Customer IdP issuer (platform.tenants.jwt.issuer)
  --jwks-file PATH             JWKS JSON file (platform.tenants.jwt.jwks)
  --jwt-audience AUD           Expected JWT audience (platform.tenants.jwt.audiences[0])

Options:
  --profile full|perimeter     Product mode (default full). perimeter layers
                               profiles/values-perimeter.yaml: gateway + MCP
                               only, no datastores, operators or Langfuse
  --with-guardrails            Perimeter opt-in: NeMo guardrails on /v1
  --with-sandbox               Perimeter opt-in: gVisor code sandbox tool
                               (uses the --install-gvisor / --skip-gvisor
                               choice like the full profile)
  --namespace NAME             Release namespace (default: zelkor)
  --release NAME               Helm release name (default: zelkor-platform)
  --topology greenfield|layered|shared
  --parent-ref-name NAME       Required for --topology shared
  --parent-ref-namespace NS    Required for --topology shared
  --gateway-class NAME         Required for --topology shared
  --install-ai-gateway         Shared topology: install AI Gateway + patch EG
  --skip-operators             Do not run bootstrap-operators.sh
  --generate-passwords         Print generated install secrets once (always
                               generated into cluster Secrets if env is unset)
  --tls                        Enable Gateway HTTPS
  --cluster-issuer NAME        cert-manager ClusterIssuer (with --tls)
  --service-monitor            Enable Prometheus ServiceMonitors
  --image-pull-secret NAME     Optional. CE GHCR images are public. Use for a
                               private mirror or a licensed image later.
  --strict                     Fail on preflight warnings (metrics-server)
  --install-gvisor             Install runsc on selected nodes and restart
                               their container runtime. Requires
                               security.sandbox.nodes.selector on a
                               multi-node cluster.
  --skip-gvisor                Do not install gVisor. Generated code is not
                               kernel-isolated.
  --kubeconfig PATH
  --kube-context NAME
  --set key=value              Extra Helm --set (repeatable)
  --dry-run                    Print bootstrap + helm argv; do not apply
  -h, --help

Storage (hard-fail before Helm; not a --strict warning):
  Leave all three empty to use the default StorageClass only when that
  class can provision. If you set any, set all three:
    --set databases.postgresql.storage.storageClass=CLASS
    --set databases.clickhouse.storage.storageClass=CLASS
    --set seaweedfs.persistence.storageClass=CLASS
  databases.postgresql.instances stays 3 unless fewer Ready nodes can
  provision the Postgres class. The installer then tells you to pass
  --set databases.postgresql.instances=N or to choose another class.
  A CSI class is rejected when its topology keys are set on a Ready node
  that does not list that driver.

Layered topology prints an Ingress example (it does not apply it) and:
  SCHEME://<agents-host>/health
  SCHEME://<langfuse-host>/api/public/health

Install secrets (generated if unset; stored in cluster Secrets):
  POSTGRES_PASSWORD, CLICKHOUSE_PASSWORD, VALKEY_PASSWORD,
  SEAWEEDFS_ACCESS_KEY, SEAWEEDFS_SECRET_KEY, WORKER_TOKEN
  LANGFUSE_NEXTAUTH_SECRET, LANGFUSE_SALT, LANGFUSE_ENCRYPTION_KEY

LLM provider (at least one env):
  OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY,
  OLLAMA_API_KEY, OLLAMA_LOCAL_HOST, VLLM_BACKEND_URL
EOF
}

while [[ $# -gt 0 ]]; do
  if cluster_install_try_common "$1" "${2:-}"; then
    shift "$CLUSTER_INSTALL_SHIFT"
    continue
  fi
  case "$1" in
    --skip-operators) SKIP_OPERATORS=1; shift ;;
    --profile)
      [[ $# -ge 2 ]] || cluster_install_die "missing value for --profile"
      case "$2" in
        full|perimeter) CLUSTER_INSTALL_PROFILE="$2" ;;
        *) cluster_install_die "--profile must be full or perimeter (got $2)" ;;
      esac
      shift 2
      ;;
    --with-guardrails) CLUSTER_INSTALL_PERIMETER_GUARDRAILS=1; shift ;;
    --with-sandbox) CLUSTER_INSTALL_PERIMETER_SANDBOX=1; shift ;;
    --generate-passwords) GENERATE_PASSWORDS=1; shift ;;
    --tls) TLS_ENABLED=1; shift ;;
    --cluster-issuer)
      [[ $# -ge 2 ]] || cluster_install_die "missing value for --cluster-issuer"
      CLUSTER_ISSUER="$2"
      shift 2
      ;;
    --service-monitor) SERVICE_MONITOR=1; shift ;;
    --install-gvisor|--skip-gvisor)
      cluster_install_try_gvisor_flag "$1"
      shift
      ;;
    --jwt-issuer)
      [[ $# -ge 2 ]] || cluster_install_die "missing value for --jwt-issuer"
      JWT_ISSUER="$2"
      shift 2
      ;;
    --jwks-file)
      [[ $# -ge 2 ]] || cluster_install_die "missing value for --jwks-file"
      JWKS_FILE="$2"
      shift 2
      ;;
    --jwt-audience)
      [[ $# -ge 2 ]] || cluster_install_die "missing value for --jwt-audience"
      JWT_AUDIENCE="$2"
      shift 2
      ;;
    -h|--help) usage; exit 0 ;;
    *) cluster_install_die "unknown flag: $1" ;;
  esac
done

PERIMETER=0
if [[ "$CLUSTER_INSTALL_PROFILE" == "perimeter" ]]; then
  PERIMETER=1
  SKIP_OPERATORS=1  # no datastores: no CNPG / ClickHouse operators
  CLUSTER_INSTALL_ENFORCE_STORAGE=0
  CLUSTER_INSTALL_EXTRA_VALUES+=("${ZELKOR_REPO_ROOT}/profiles/values-perimeter.yaml")
  CLUSTER_INSTALL_HELM_SETS+=(
    --set "perimeter.guardrails=$([[ "$CLUSTER_INSTALL_PERIMETER_GUARDRAILS" -eq 1 ]] && echo true || echo false)"
    --set "perimeter.sandbox=$([[ "$CLUSTER_INSTALL_PERIMETER_SANDBOX" -eq 1 ]] && echo true || echo false)"
  )
  [[ -n "$HOSTS_AGENTS" ]] || cluster_install_die "--hosts-agents is required (no .localhost defaults)"
elif [[ "$CLUSTER_INSTALL_PERIMETER_GUARDRAILS" -eq 1 || "$CLUSTER_INSTALL_PERIMETER_SANDBOX" -eq 1 ]]; then
  cluster_install_die "--with-guardrails / --with-sandbox apply to --profile perimeter (the full profile ships both)"
elif [[ -z "$HOSTS_AGENTS" || -z "$HOSTS_LANGFUSE" ]]; then
  cluster_install_die "--hosts-agents and --hosts-langfuse are required (no .localhost defaults)"
fi
if [[ "$HOSTS_AGENTS" == *.localhost || "$HOSTS_LANGFUSE" == *.localhost ]]; then
  cluster_install_die "production hosts must not use *.localhost"
fi
if [[ "$HOSTS_AGENTS" == *.zelkor.local || "$HOSTS_LANGFUSE" == *.zelkor.local ]]; then
  cluster_install_die "production hosts must not use *.zelkor.local; pass real DNS names"
fi

if [[ "$TLS_ENABLED" -eq 1 && -z "$CLUSTER_ISSUER" ]]; then
  cluster_install_die "--tls requires --cluster-issuer"
fi

CLUSTER_INSTALL_NEXTAUTH_SCHEME=https
CLUSTER_INSTALL_PG_INSTANCES=3
CLUSTER_INSTALL_EXPECT_HA=1
# Production keeps rate-limit counters across restarts and fails closed when the store is down.
CLUSTER_INSTALL_RATELIMIT_STORE="${ZELKOR_RATELIMIT_STORE:-persistent}"
CLUSTER_INSTALL_ENFORCE_STORAGE=1

PRODUCTION_VALUES="${ZELKOR_REPO_ROOT}/profiles/values-production.yaml"
cluster_install_apply_jwt_cli_flags
cluster_install_require_external_jwt "$PRODUCTION_VALUES"

cluster_install_setup_log
if [[ "$CLUSTER_INSTALL_GVISOR_INSTALL" -eq 1 ]]; then
  export GVISOR_INSTALL_OPT_IN=true
fi
cluster_install_prepare
if [[ "$PERIMETER" -eq 0 || "$CLUSTER_INSTALL_PERIMETER_SANDBOX" -eq 1 ]]; then
  cluster_install_gvisor_choose  # perimeter: only with --with-sandbox
fi

if [[ "$TLS_ENABLED" -eq 1 ]]; then
  CLUSTER_INSTALL_HELM_SETS+=(
    --set "gateway.tls.enabled=true"
    --set "gateway.tls.clusterIssuer=${CLUSTER_ISSUER}"
  )
fi
if [[ "$SERVICE_MONITOR" -eq 1 ]]; then
  CLUSTER_INSTALL_HELM_SETS+=(--set "observability.serviceMonitor.enabled=true")
fi

echo "install-production: topology=${CLUSTER_INSTALL_TOPOLOGY} namespace=${CLUSTER_INSTALL_NAMESPACE} release=${CLUSTER_INSTALL_RELEASE}"
echo "install-production: LLM providers: ${LLM_PROVIDER_SUMMARY} (DEFAULT_LLM_MODEL=${DEFAULT_LLM_MODEL})"
echo "install-production: profile=${CLUSTER_INSTALL_PROFILE} hosts agents=${HOSTS_AGENTS}${HOSTS_LANGFUSE:+ langfuse=${HOSTS_LANGFUSE}}"

if [[ "$SKIP_OPERATORS" -eq 0 ]]; then
  ops=("${ZELKOR_REPO_ROOT}/scripts/bootstrap-operators.sh")
  if [[ -n "$KUBECONFIG_FILE" ]]; then
    ops+=(--kubeconfig "$KUBECONFIG_FILE")
  fi
  if [[ -n "$KUBE_CONTEXT" ]]; then
    ops+=(--kube-context "$KUBE_CONTEXT")
  fi
  cluster_install_print_or_run BOOTSTRAP_OPERATORS "${ops[@]}"
else
  echo "install-production: skip operators"
fi

cluster_install_run_bootstrap_gateway
cluster_install_run_helm "$PRODUCTION_VALUES"

if [[ "$GENERATE_PASSWORDS" -eq 1 && "$PERIMETER" -eq 0 ]]; then
  echo
  echo "Generated install secrets (store these; they are not shown again):"
  echo "  POSTGRES_PASSWORD=${POSTGRES_PASSWORD}"
  echo "  CLICKHOUSE_PASSWORD=${CLICKHOUSE_PASSWORD}"
  echo "  VALKEY_PASSWORD=${VALKEY_PASSWORD}"
  echo "  SEAWEEDFS_ACCESS_KEY=${SEAWEEDFS_ACCESS_KEY}"
  echo "  SEAWEEDFS_SECRET_KEY=${SEAWEEDFS_SECRET_KEY}"
  echo "  WORKER_TOKEN=${WORKER_TOKEN}"
fi

if [[ "$CLUSTER_INSTALL_DRY_RUN" -eq 1 ]]; then
  echo "install-production: dry-run done"
  exit 0
fi

cluster_install_print_dataplane
cluster_install_wait_mcp_dataplane
cluster_install_wait_langfuse
cluster_install_wait_langfuse_bootstrap
cluster_install_enable_langfuse_public_route "$PRODUCTION_VALUES"
cluster_install_print_secret_howto

echo
echo "Zelkor production release is applied (profile=${CLUSTER_INSTALL_PROFILE})."
if [[ "$PERIMETER" -eq 1 ]]; then
  echo "  Deploy an agent from its project directory: zelkor deploy --tools <mcp-prefix>"
  echo "  Call it through https://${HOSTS_AGENTS} (zelkor run --input \"...\")"
else
  echo "  kubectl get cluster,clickhouseinstallation -n ${CLUSTER_INSTALL_NAMESPACE}"
  echo
  echo "Langfuse admin:"
  echo "  kubectl ${KUBECTL_ARGS[*]:-} -n ${CLUSTER_INSTALL_NAMESPACE} get secret ${CLUSTER_INSTALL_RELEASE}-langfuse-admin -o jsonpath='{.data.email}' | base64 -d; echo"
  echo "  kubectl ${KUBECTL_ARGS[*]:-} -n ${CLUSTER_INSTALL_NAMESPACE} get secret ${CLUSTER_INSTALL_RELEASE}-langfuse-admin -o jsonpath='{.data.password}' | base64 -d; echo"
fi
echo
ctx_flag=""
if [[ -n "$KUBE_CONTEXT" ]]; then
  ctx_flag=" --kube-context ${KUBE_CONTEXT}"
fi
echo "  zelkor env add production${ctx_flag} --namespace ${CLUSTER_INSTALL_NAMESPACE}"
echo "install-production: done"
