{{/*
V2 compiler: map platform.* / workspace.* / workload.* onto the internal flat tree used by templates.
Idempotent; call via include "zelkor-platform.compile" . at the top of each template file.
*/}}
{{- define "zelkor-platform.compile" -}}
{{- if not (hasKey .Values "__compiled") -}}
{{- if hasKey .Values "aiGateway" -}}
{{- fail "aiGateway.* was removed in V2. Declare models under workspace.models. See docs/adding-llm-providers-and-models.md." -}}
{{- end -}}
{{- if hasKey .Values "auth" -}}
{{- fail "auth.* was removed in V2. Declare tenants under platform.tenants. See docs/helm-install.md." -}}
{{- end -}}
{{- if hasKey .Values "langfuse" -}}
{{- fail "langfuse.* was removed in V2. Declare observability under platform.telemetry.langfuse. See docs/helm-install.md." -}}
{{- end -}}
{{- if hasKey .Values "aegra" -}}
{{- fail "aegra.* was removed in V2. Declare agents under workload.agents. See docs/agent-deploy.md." -}}
{{- end -}}
{{- if hasKey .Values "guardrails" -}}
{{- fail "guardrails.* was removed in V2. Declare policies under workspace.policies. See docs/helm-install.md." -}}
{{- end -}}
{{- if hasKey .Values "mcp" -}}
{{- fail "mcp.* was removed in V2. Declare tools under workspace.tools. See docs/helm-install.md." -}}
{{- end -}}
{{- if hasKey .Values "logging" -}}
{{- fail "logging.* was removed in V2. Declare telemetry under platform.telemetry (level/format). See docs/helm-install.md." -}}
{{- end -}}
{{- $_ := set .Values "__compiled" true -}}
{{- include "zelkor-platform.compile.profile" . -}}
{{- include "zelkor-platform.compile.telemetry" . -}}
{{- include "zelkor-platform.compile.tenants" . -}}
{{- include "zelkor-platform.compile.models" . -}}
{{- include "zelkor-platform.compile.policies" . -}}
{{- include "zelkor-platform.compile.tools" . -}}
{{- include "zelkor-platform.compile.workload" . -}}
{{- include "zelkor-platform.compile.intent" . -}}
{{- end -}}
{{- end }}

{{/*
CE-15a perimeter profile. profile=perimeter compiles a zero-DB Envoy AI & MCP egress boundary:
keep the gateway, Envoy AI Gateway, MCP gateway (CE-9 deny/RPM/audit), aigateway MCP, and the
default-deny NetworkPolicy; disable every stateful plane. NeMo (perimeter.guardrails), the gVisor
sandbox (perimeter.sandbox) and the Postgres / Qdrant data tools on the customer's own databases
(perimeter.dataTools.*) stay off unless opted in; none needs a platform datastore. Runs before the V2 downcast so the
flipped workspace.* / workload.* / platform.* enables propagate to the flat tree.
*/}}
{{- define "zelkor-platform.compile.profile" -}}
{{- $profile := ($.Values.profile | default "") | toString | trim -}}
{{- if eq $profile "perimeter" -}}
{{- range $k := (list "postgresql" "clickhouse" "valkey" "qdrant" "seaweedfs") -}}
{{- $d := (index $.Values $k) | default dict -}}
{{- $_ := set $d "enabled" false -}}
{{- $_ := set $.Values $k $d -}}
{{- end -}}
{{- $tel := ($.Values.platform.telemetry | default dict) -}}
{{- $lf := ($tel.langfuse | default dict) -}}
{{- $_ := set $lf "enabled" false -}}
{{- $lfw := ($lf.worker | default dict) -}}
{{- $_ := set $lfw "enabled" false -}}
{{- $_ := set $lf "worker" $lfw -}}
{{- $_ := set $tel "langfuse" $lf -}}
{{- $_ := set $.Values.platform "telemetry" $tel -}}
{{- $agents := ($.Values.workload.agents | default dict) -}}
{{- $_ := set $agents "enabled" false -}}
{{- $_ := set $.Values.workload "agents" $agents -}}
{{- $optIn := ($.Values.perimeter | default dict) -}}
{{- $sec := ($.Values.security | default dict) -}}
{{- if not $optIn.sandbox -}}
{{- $sb := ($sec.sandbox | default dict) -}}
{{- $_ := set $sb "enabled" false -}}
{{- $_ := set $sec "sandbox" $sb -}}
{{- end -}}
{{- $np := ($sec.networkPolicies | default dict) -}}
{{- $_ := set $np "enabled" true -}}
{{- $_ := set $sec "networkPolicies" $np -}}
{{- $_ := set $.Values "security" $sec -}}
{{- if not $optIn.guardrails -}}
{{- $pol := ($.Values.workspace.policies | default dict) -}}
{{- $nemo := ($pol.nemo | default dict) -}}
{{- $_ := set $nemo "enabled" false -}}
{{- $_ := set $pol "nemo" $nemo -}}
{{- $_ := set $.Values.workspace "policies" $pol -}}
{{- end -}}
{{- $tools := ($.Values.workspace.tools | default dict) -}}
{{- $data := ($optIn.dataTools | default dict) -}}
{{- $offTools := list "objectMCP" -}}
{{- if not $optIn.sandbox -}}{{- $offTools = append $offTools "sandboxMCP" -}}{{- end -}}
{{- if not $data.postgres -}}{{- $offTools = append $offTools "postgresMCP" -}}{{- else -}}
{{- $pg := (index $tools "postgresMCP") | default dict -}}
{{- if not (or ($pg.databaseUrl | default "" | trim) ((($pg.databaseUrlSecretRef | default dict).name) | default "" | trim)) -}}
{{- fail "perimeter.dataTools.postgres needs workspace.tools.postgresMCP.databaseUrlSecretRef (or databaseUrl): the perimeter installs no database, point it at yours" -}}
{{- end -}}
{{- end -}}
{{- if not $data.qdrant -}}{{- $offTools = append $offTools "qdrantMCP" -}}{{- else -}}
{{- if not (((index $tools "qdrantMCP") | default dict).url | default "" | trim) -}}
{{- fail "perimeter.dataTools.qdrant needs workspace.tools.qdrantMCP.url: the perimeter installs no Qdrant, point it at yours" -}}
{{- end -}}
{{- end -}}
{{- range $t := $offTools -}}
{{- $td := (index $tools $t) | default dict -}}
{{- $_ := set $td "enabled" false -}}
{{- $_ := set $tools $t $td -}}
{{- end -}}
{{- $_ := set $.Values.workspace "tools" $tools -}}
{{- /* The gateway is perimeter's only plane: emit its EnvoyProxy (dataplane Service +
     llm_access / mcp_access logs) unless the install rides an external Gateway that owns one. */ -}}
{{- $gw := ($.Values.gateway | default dict) -}}
{{- $external := or (($gw.parentRef | default dict).name) ((($.Values.workspace.models | default dict).inClusterService | default dict).targetHost) -}}
{{- if not $external -}}
{{- $ep := ($gw.envoyProxy | default dict) -}}
{{- $_ := set $ep "enabled" true -}}
{{- $_ := set $gw "envoyProxy" $ep -}}
{{- $_ := set $.Values "gateway" $gw -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
CE-15a-3: token-cost metadata for the /v1 AIGatewayRoute(s). The gateway writes each
cost into dynamic metadata io.envoy.ai_gateway:<metadataKey>, which the EnvoyProxy
llm_access log reads. Always on (no bodies) so perimeter (Langfuse off) still has
per-/v1 token visibility.
*/}}
{{- define "zelkor-platform.llmRequestCosts" -}}
- metadataKey: llm_input_token
  type: InputToken
- metadataKey: llm_output_token
  type: OutputToken
- metadataKey: llm_total_token
  type: TotalToken
{{- range (include "zelkor-platform.extraRequestCosts" . | fromJsonArray) }}
- metadataKey: {{ .metadataKey }}
  type: CEL
  cel: {{ .cel | quote }}
{{- end }}
{{- end }}

{{/*
G3 socket: workspace.models.requestCosts -> extra CEL llmRequestCosts entries (validated JSON list).
Each value lands in io.envoy.ai_gateway dynamic metadata, the llm_access log, and is usable as a
rate-limit cost (workspace.models.rateLimit.extraRules).
*/}}
{{- define "zelkor-platform.extraRequestCosts" -}}
{{- $out := list -}}
{{- $seen := dict "llm_input_token" true "llm_output_token" true "llm_total_token" true -}}
{{- range $i, $c := ((.Values.aiGateway).requestCosts | default list) -}}
{{- $key := ($c.metadataKey | default "") | toString -}}
{{- if not (regexMatch "^[a-z][a-z0-9_]{0,62}$" $key) -}}
{{- fail (printf "workspace.models.requestCosts[%d].metadataKey %q: use lower_snake_case (max 63)" $i $key) -}}
{{- end -}}
{{- if index $seen $key -}}
{{- fail (printf "workspace.models.requestCosts[%d].metadataKey %q is already used" $i $key) -}}
{{- end -}}
{{- $_ := set $seen $key true -}}
{{- $cel := ($c.cel | default "") | toString | trim -}}
{{- if not $cel -}}
{{- fail (printf "workspace.models.requestCosts %q needs cel (a CEL expression over input_tokens, output_tokens, model, backend, ...)" $key) -}}
{{- end -}}
{{- $out = append $out (dict "metadataKey" $key "cel" $cel) -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{/*
CE-15a-3b: opt-in BYO OTLP export via a GatewayConfig. Active only when a collector
endpoint is set AND bundled Langfuse is off (single-sink CE gate). Requires compile to
have run so .Values.langfuse reflects the telemetry downcast.
*/}}
{{- define "zelkor-platform.gatewayOtlpConfigName" -}}
{{- printf "%s-gateway-config" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.gatewayOtlpEnabled" -}}
{{- $otlp := ((.Values.platform.telemetry).otlp | default dict) -}}
{{- if and .Values.gateway.enabled ($otlp.endpoint | default "" | trim) (not (.Values.langfuse).enabled) -}}
true
{{- end -}}
{{- end }}

{{- /* Port of a URL, or .default when it has none. sprig urlParse has no port key, so read
     it from host ("name:port"). Usage: include "zelkor-platform.urlPort" (dict "url" $u "default" 443) */}}
{{- define "zelkor-platform.urlPort" -}}
{{- regexFind "[0-9]+$" (regexFind ":[0-9]+$" (urlParse .url).host) | default .default -}}
{{- end }}

{{- /* OTLP relay: agents export traces through the gateway (consumer-key auth), so their egress
     stays gateway + DNS. Needs the AI gateway for the consumer key Secret. */}}
{{- define "zelkor-platform.otlpRelayEnabled" -}}
{{- if and (eq (include "zelkor-platform.gatewayOtlpEnabled" .) "true") .Values.aiGateway.enabled -}}
true
{{- end -}}
{{- end }}

{{- define "zelkor-platform.compile.telemetry" -}}
{{- $p := .Values.platform | default dict -}}
{{- $tel := $p.telemetry | default dict -}}
{{- $_ := set .Values "logging" (dict "level" ($tel.level | default "INFO") "format" ($tel.format | default "json")) -}}
{{- if $tel.langfuse -}}
{{- $_ := set .Values "langfuse" $tel.langfuse -}}
{{- end -}}
{{- $agents := (.Values.workload.agents | default dict) -}}
{{- if $tel.aegraOtelTargets -}}
{{- $_ := set $agents "otelTargets" $tel.aegraOtelTargets -}}
{{- $_ := set .Values.workload "agents" $agents -}}
{{- end -}}
{{- $no := $tel.nemoOtel | default dict -}}
{{- $pol := (.Values.workspace.policies | default dict) -}}
{{- $nemo := $pol.nemo | default dict -}}
{{- $obs := $nemo.observability | default dict -}}
{{- $existing := $obs.otel | default dict -}}
{{- $enabled := $no.enabled | default false -}}
{{- if hasKey $existing "enabled" -}}
{{- $enabled = and $enabled $existing.enabled -}}
{{- end -}}
{{- $capture := or ($no.captureContent | default false) ($existing.captureContent | default false) -}}
{{- $_ := set $obs "otel" (dict "enabled" $enabled "captureContent" $capture) -}}
{{- $_ := set $nemo "observability" $obs -}}
{{- $_ := set $pol "nemo" $nemo -}}
{{- $_ := set .Values.workspace "policies" $pol -}}
{{- if $p.mTLS -}}
{{- $sec := .Values.security | default dict -}}
{{- $_ := set $sec "mTLS" $p.mTLS -}}
{{- $_ := set .Values "security" $sec -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.compile.tenants" -}}
{{- $t := (.Values.platform.tenants | default dict) -}}
{{- $jwt := ($t.jwt | default dict) -}}
{{- $_ := set .Values "auth" (dict "sso" ($t.sso | default dict) "jwt" $jwt) -}}
{{- $agents := (.Values.workload.agents | default dict) -}}
{{- if $t.orgMappings -}}
{{- $_ := set $agents "tenantOrgMappings" $t.orgMappings -}}
{{- else -}}
{{- $_ := set $agents "tenantOrgMappings" ($agents.tenantOrgMappings | default dict) -}}
{{- end -}}
{{- $_ := set .Values.workload "agents" $agents -}}
{{- end }}

{{- define "zelkor-platform.compile.models" -}}
{{- $m := (.Values.workspace.models | default dict) -}}
{{- if $m -}}
{{- $_ := set .Values "aiGateway" $m -}}
{{- end -}}
{{- $defaultModel := ((.Values.aiGateway).defaultModel | default "") | toString | trim -}}
{{- if and $defaultModel (ne (include "zelkor-platform.aiGatewayHasProviders" .) "true") -}}
{{- fail "workspace.models.defaultModel is set but no workspace.models.providers credential is present (empty apiKey in an overlay replaces a previous secret). Set a provider key or omit defaultModel." -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.compile.policies" -}}
{{- $pol := (.Values.workspace.policies | default dict) -}}
{{- if $pol -}}
{{- $_ := set .Values "guardrails" $pol -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.compile.tools" -}}
{{- $tools := (.Values.workspace.tools | default dict) -}}
{{- if $tools -}}
{{- $_ := set .Values "mcp" $tools -}}
{{- end -}}
{{- $mcp := .Values.mcp | default dict -}}
{{- $gwMr := (.Values.gateway.mcproute | default dict) -}}
{{- if $gwMr -}}
{{- $_ := set $mcp "mcproute" $gwMr -}}
{{- $_ := set .Values "mcp" $mcp -}}
{{- end -}}
{{- include "zelkor-platform.compile.mcpExtraBackends" . -}}
{{- include "zelkor-platform.compile.objectMCP" . -}}
{{- include "zelkor-platform.compile.mcpInterpose" . -}}
{{- include "zelkor-platform.compile.httpApis" . -}}
{{- end }}

{{- define "zelkor-platform.compile.workload" -}}
{{- $agents := (.Values.workload.agents | default dict) -}}
{{- if $agents -}}
{{- $_ := set .Values "aegra" $agents -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.isolationAgentNamespaces" -}}
{{- $iso := ((.Values.platform).isolation | default dict) -}}
{{- if $iso.agentNamespaces -}}true{{- else -}}false{{- end -}}
{{- end }}

{{- define "zelkor-platform.operatorCr" -}}
{{- if eq ((.Values.databases).mode | default "") "operator-cr" -}}true{{- else -}}false{{- end -}}
{{- end }}

{{- define "zelkor-platform.envoyDataplaneNamespace" -}}
{{- ((.Values.gateway.dataplane).namespace | default "envoy-gateway-system") -}}
{{- end }}

{{- define "zelkor-platform.destDenySameNsAgentPeers" -}}
- podSelector:
    matchLabels:
      zelkor.io/workload-type: agent
{{- end }}

{{- define "zelkor-platform.destDenySameNsInitPeers" -}}
- podSelector:
    matchLabels:
      zelkor.io/workload-type: datastore-init
{{- end }}

{{- define "zelkor-platform.destDenyAgentPeers" -}}
- namespaceSelector:
    matchLabels:
      zelkor.io/namespace-role: agent
  podSelector:
    matchLabels:
      zelkor.io/workload-type: agent
- namespaceSelector:
    matchLabels:
      zelkor.io/namespace-role: agent
  podSelector:
    matchLabels:
      app.kubernetes.io/component: aegra
{{- end }}

{{- define "zelkor-platform.compile.intent" -}}
{{- $intent := (.Values.workload.intent | default dict) -}}
{{- $_ := set .Values "__workloadIntent" $intent -}}
{{- end }}

{{/*
Expand the name of the chart.
*/}}
{{- define "zelkor-platform.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "zelkor-platform.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "zelkor-platform.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels. Pass (dict "root" . "intent" "postgresql") to set zelkor.io/intent; plain . omits intent.
*/}}
{{- define "zelkor-platform.labels" -}}
{{- $root := . -}}
{{- $intent := "" -}}
{{- if kindIs "map" . -}}
{{- if hasKey . "root" -}}{{- $root = .root -}}{{- end -}}
{{- if hasKey . "intent" -}}{{- $intent = .intent -}}{{- end -}}
{{- end -}}
helm.sh/chart: {{ include "zelkor-platform.chart" $root }}
{{ include "zelkor-platform.selectorLabels" $root }}
{{- if $root.Chart.AppVersion }}
app.kubernetes.io/version: {{ $root.Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ $root.Release.Service }}
{{- if $intent }}
zelkor.io/intent: {{ $intent | quote }}
{{- end }}
{{- end }}

{{/*
Tier gate: true when umbrella listed entitlement suppresses a CE reserved-key fail.
*/}}
{{- define "zelkor-platform.hasEntitlement" -}}
{{- $name := .name -}}
{{- $ents := list -}}
{{- if and .Values.global.zelkor (kindIs "map" .Values.global.zelkor) .Values.global.zelkor.entitlements -}}
{{- $ents = .Values.global.zelkor.entitlements -}}
{{- end -}}
{{- if has $name $ents -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
Process log level. Per-workload <component>.logging.level overrides logging.level.
*/}}
{{- define "zelkor-platform.logLevel" -}}
{{- $root := .root -}}
{{- $c := .component | default dict -}}
{{- if not (kindIs "map" $c) -}}
{{- $c = dict -}}
{{- end -}}
{{- $cl := $c.logging | default dict -}}
{{- $gl := $root.Values.logging | default dict -}}
{{- $cl.level | default $gl.level | default "INFO" | upper -}}
{{- end }}

{{- define "zelkor-platform.logFormat" -}}
{{- $root := .root -}}
{{- $c := .component | default dict -}}
{{- if not (kindIs "map" $c) -}}
{{- $c = dict -}}
{{- end -}}
{{- $cl := $c.logging | default dict -}}
{{- $gl := $root.Values.logging | default dict -}}
{{- $cl.format | default $gl.format | default "json" | lower -}}
{{- end }}

{{/*
ZELKOR_LOG_* for first-party containers.
Usage: {{ include "zelkor-platform.logEnv" (dict "root" . "component" .Values.aegra "name" "zelkor-aegra") }}
*/}}
{{- define "zelkor-platform.logEnv" -}}
- name: ZELKOR_LOG_LEVEL
  value: {{ include "zelkor-platform.logLevel" . | quote }}
- name: ZELKOR_LOG_FORMAT
  value: {{ include "zelkor-platform.logFormat" . | quote }}
{{- if .name }}
- name: ZELKOR_LOG_COMPONENT
  value: {{ .name | quote }}
{{- end }}
{{- end }}

{{/*
Map platform logging.level onto a vendor knob.
vendor: langfuse | postgres | qdrant | valkey | envoy | clickhouse | seaweedfs
*/}}
{{- define "zelkor-platform.vendorLogLevel" -}}
{{- $level := include "zelkor-platform.logLevel" (dict "root" .root "component" (.component | default dict)) -}}
{{- $v := .vendor -}}
{{- if eq $v "postgres" -}}
{{- if eq $level "DEBUG" }}debug1{{ else if eq $level "INFO" }}info{{ else if eq $level "WARNING" }}warning{{ else if eq $level "ERROR" }}error{{ else }}fatal{{ end -}}
{{- else if eq $v "qdrant" -}}
{{- if eq $level "WARNING" }}WARN{{ else if eq $level "CRITICAL" }}ERROR{{ else }}{{ $level }}{{ end -}}
{{- else if eq $v "langfuse" -}}
{{- if eq $level "WARNING" }}warn{{ else if eq $level "CRITICAL" }}error{{ else }}{{ $level | lower }}{{ end -}}
{{- else if eq $v "valkey" -}}
{{- if eq $level "DEBUG" }}verbose{{ else if eq $level "INFO" }}notice{{ else }}warning{{ end -}}
{{- else if eq $v "envoy" -}}
{{- /* Envoy debug dumps request headers (tenant JWTs, consumer and provider keys), so DEBUG stops at
info for Envoy (P11). Debug a proxy with an EnvoyProxy override outside the chart. */ -}}
{{- if eq $level "DEBUG" }}info{{ else if eq $level "WARNING" }}warn{{ else if eq $level "CRITICAL" }}error{{ else }}{{ $level | lower }}{{ end -}}
{{- else if eq $v "clickhouse" -}}
{{- if eq $level "DEBUG" }}debug{{ else if eq $level "INFO" }}information{{ else if eq $level "WARNING" }}warning{{ else if eq $level "ERROR" }}error{{ else }}fatal{{ end -}}
{{- else if eq $v "seaweedfs" -}}
{{- if eq $level "DEBUG" }}2{{ else }}0{{ end -}}
{{- else -}}
{{- $level | lower -}}
{{- end -}}
{{- end }}

{{/*
Tenant JWT verification env for Aegra and native MCP backends (JWKS, iss, aud, claims).
*/}}
{{- define "zelkor-platform.tenantJwksConfigMapName" -}}
{{- $jwt := ((.Values.platform.tenants).jwt | default dict) -}}
{{- $jwt.jwksConfigMap | default (printf "%s-tenant-jwks" (include "zelkor-platform.fullname" .)) -}}
{{- end }}

{{- define "zelkor-platform.tenantAuthEnv" -}}
{{- $jwt := ((.Values.platform.tenants).jwt | default dict) -}}
{{- $remote := $jwt.remoteJwksUri | default "" | trim -}}
{{- if $remote }}
- name: AUTH_JWKS_URI
  value: {{ $remote | quote }}
{{- else }}
- name: AUTH_JWKS_PATH
  value: "/etc/zelkor/tenant-jwks"
{{- end }}
- name: AUTH_JWT_ISSUER
  value: {{ $jwt.issuer | default "" | quote }}
- name: AUTH_JWT_AUDIENCES
  value: {{ $jwt.audiences | default list | toJson | quote }}
- name: AUTH_TENANT_CLAIMS
  value: {{ $jwt.tenantClaims | default (list "tenant_id" "org_id" "sub") | toJson | quote }}
- name: TENANT_ORG_MAPPINGS
  value: {{ .Values.aegra.tenantOrgMappings | default dict | toJson | quote }}
- name: AUTH_JWKS_CACHE_SECONDS
  value: {{ $jwt.jwksCacheSeconds | default 30 | quote }}
{{- end }}

{{- define "zelkor-platform.tenantAuthVolumeMount" -}}
{{- $jwt := ((.Values.platform.tenants).jwt | default dict) -}}
{{- $remote := $jwt.remoteJwksUri | default "" | trim -}}
{{- if not $remote }}
- name: tenant-jwks
  mountPath: /etc/zelkor/tenant-jwks
  readOnly: true
{{- end }}
{{- end }}

{{- define "zelkor-platform.tenantAuthVolume" -}}
{{- $jwt := ((.Values.platform.tenants).jwt | default dict) -}}
{{- $remote := $jwt.remoteJwksUri | default "" | trim -}}
{{- if not $remote }}
- name: tenant-jwks
  configMap:
    name: {{ include "zelkor-platform.tenantJwksConfigMapName" . }}
{{- end }}
{{- end }}

{{/*
Drop kubelet/health probes from OTEL (FastAPI, ASGI, and the global fallback).
*/}}
{{- define "zelkor-platform.otelProbeExcludeEnv" -}}
- name: OTEL_PYTHON_EXCLUDED_URLS
  value: "/health,/live,/ready,/v1/health"
- name: OTEL_PYTHON_FASTAPI_EXCLUDED_URLS
  value: "/health,/live,/ready,/v1/health"
- name: OTEL_PYTHON_ASGI_EXCLUDED_URLS
  value: "/health,/live,/ready,/v1/health"
{{- end }}

{{/*
Aegra OTel → Langfuse. When langfuse.init is enabled, envFrom {release}-langfuse-otel supplies OTEL_TARGETS and LANGFUSE_*.
Optional aegra.otelTargets overrides OTEL_TARGETS when set.
*/}}
{{- define "zelkor-platform.aegraOtelEnv" -}}
{{- $targets := (.Values.aegra.otelTargets | default "") | toString | trim -}}
{{- if $targets }}
- name: OTEL_TARGETS
  value: {{ $targets | quote }}
{{- end }}
{{ include "zelkor-platform.otelProbeExcludeEnv" . }}
{{- end }}

{{- define "zelkor-platform.aegraLangfuseOtelEnvFrom" -}}
{{- $init := .Values.langfuse.init | default dict -}}
{{- if and .Values.langfuse.enabled $init.enabled }}
- secretRef:
    name: {{ include "zelkor-platform.langfuseOtelSecretName" . }}
{{- end }}
{{- end }}

{{- define "zelkor-platform.dbMode" -}}
{{- .Values.databases.mode | default "in-cluster-basic" -}}
{{- end }}

{{- define "zelkor-platform.postgresPassword" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- $ext := ((.Values.databases.postgresql).external) | default dict -}}
{{- if and (eq $mode "external") $ext.password -}}
{{- $ext.password -}}
{{- else -}}
{{- required "postgresql.auth.password must be set in a values overlay. The chart ships no default password." .Values.postgresql.auth.password -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.postgresHost" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- if eq $mode "external" -}}
{{- required "databases.postgresql.external.host must be set when databases.mode is external" ((.Values.databases.postgresql).external).host -}}
{{- else -}}
{{- printf "%s-postgresql" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.postgresPort" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- if eq $mode "external" -}}
{{- $p := ((.Values.databases.postgresql).external).port | default 5432 -}}
{{- $p -}}
{{- else -}}
5432
{{- end -}}
{{- end }}

{{- define "zelkor-platform.postgresUrl" -}}
{{- $db := index . 1 -}}
{{- $root := index . 0 -}}
{{- $mode := include "zelkor-platform.dbMode" $root -}}
{{- $user := $root.Values.postgresql.auth.username -}}
{{- $ext := (($root.Values.databases.postgresql).external) | default dict -}}
{{- if and (eq $mode "external") $ext.username -}}
{{- $user = $ext.username -}}
{{- end -}}
{{- $pass := include "zelkor-platform.postgresPassword" $root | urlquery -}}
{{- printf "postgresql://%s:%s@%s:%v/%s" $user $pass (include "zelkor-platform.postgresHost" $root) (include "zelkor-platform.postgresPort" $root) $db -}}
{{- end }}

{{- define "zelkor-platform.clickhousePassword" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- $ext := ((.Values.databases.clickhouse).external) | default dict -}}
{{- if and (eq $mode "external") $ext.password -}}
{{- $ext.password -}}
{{- else -}}
{{- required "clickhouse.auth.password must be set in a values overlay. The chart ships no default password." .Values.clickhouse.auth.password -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.clickhouseClientNetworks" -}}
{{- $nets := ((.Values.databases.clickhouse).clientNetworks) | default list -}}
{{- if $nets -}}
{{- range $nets }}
        - {{ . | quote }}
{{- end }}
{{- else }}
        - "10.0.0.0/8"
        - "172.16.0.0/12"
        - "192.168.0.0/16"
{{- end }}
{{- end }}

{{- define "zelkor-platform.clickhouseHost" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- if eq $mode "external" -}}
{{- required "databases.clickhouse.external.host must be set when databases.mode is external" ((.Values.databases.clickhouse).external).host -}}
{{- else -}}
{{- printf "%s-clickhouse" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.clickhouseHttpPort" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- if eq $mode "external" -}}
{{- ((.Values.databases.clickhouse).external).httpPort | default 8123 -}}
{{- else -}}
8123
{{- end -}}
{{- end }}

{{- define "zelkor-platform.clickhouseNativePort" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- if eq $mode "external" -}}
{{- ((.Values.databases.clickhouse).external).nativePort | default 9000 -}}
{{- else -}}
9000
{{- end -}}
{{- end }}

{{- define "zelkor-platform.valkeyPassword" -}}
{{- .Values.valkey.auth.password | default "" -}}
{{- end }}

{{- define "zelkor-platform.valkeyHost" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- if eq $mode "external" -}}
{{- required "databases.valkey.external.host must be set when databases.mode is external" ((.Values.databases.valkey).external).host -}}
{{- else -}}
{{- printf "%s-valkey" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.valkeyPort" -}}
{{- $mode := include "zelkor-platform.dbMode" . -}}
{{- if eq $mode "external" -}}
{{- ((.Values.databases.valkey).external).port | default 6379 -}}
{{- else -}}
6379
{{- end -}}
{{- end }}

{{- define "zelkor-platform.valkeyUrl" -}}
{{- $pass := include "zelkor-platform.valkeyPassword" . -}}
{{- $host := include "zelkor-platform.valkeyHost" . -}}
{{- $port := include "zelkor-platform.valkeyPort" . -}}
{{- if $pass -}}
{{- printf "redis://:%s@%s:%v/0" $pass $host $port -}}
{{- else -}}
{{- printf "redis://%s:%v/0" $host $port -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.seaweedfsAccessKey" -}}
{{- required "seaweedfs.auth.accessKey must be set in a values overlay. The chart ships no default credentials." .Values.seaweedfs.auth.accessKey -}}
{{- end }}

{{- define "zelkor-platform.seaweedfsSecretKey" -}}
{{- required "seaweedfs.auth.secretKey must be set in a values overlay. The chart ships no default credentials." .Values.seaweedfs.auth.secretKey -}}
{{- end }}

{{- define "zelkor-platform.seaweedfsEndpoint" -}}
{{- printf "http://%s-seaweedfs:8333" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.langfuseS3Env" -}}
{{- $bucket := .Values.langfuse.s3.bucket | default "langfuse" -}}
{{- $region := .Values.langfuse.s3.region | default "auto" -}}
{{- $endpoint := include "zelkor-platform.seaweedfsEndpoint" . -}}
{{- $accessKey := include "zelkor-platform.seaweedfsAccessKey" . -}}
{{- $secretKey := include "zelkor-platform.seaweedfsSecretKey" . -}}
- name: LANGFUSE_S3_EVENT_UPLOAD_BUCKET
  value: {{ $bucket | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_PREFIX
  value: "events/"
- name: LANGFUSE_S3_EVENT_UPLOAD_REGION
  value: {{ $region | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT
  value: {{ $endpoint | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID
  value: {{ $accessKey | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY
  value: {{ $secretKey | quote }}
- name: LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE
  value: "true"
- name: LANGFUSE_S3_MEDIA_UPLOAD_BUCKET
  value: {{ $bucket | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_PREFIX
  value: "media/"
- name: LANGFUSE_S3_MEDIA_UPLOAD_REGION
  value: {{ $region | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT
  value: {{ $endpoint | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID
  value: {{ $accessKey | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY
  value: {{ $secretKey | quote }}
- name: LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE
  value: "true"
{{- end }}

{{- define "zelkor-platform.langfuseCoreEnv" -}}
- name: DATABASE_URL
  value: {{ include "zelkor-platform.postgresUrl" (list . "langfuse") | quote }}
- name: CLICKHOUSE_URL
  value: {{ printf "http://%s:%v" (include "zelkor-platform.clickhouseHost" .) (include "zelkor-platform.clickhouseHttpPort" .) | quote }}
- name: CLICKHOUSE_MIGRATION_URL
  value: {{ printf "clickhouse://%s:%v/default" (include "zelkor-platform.clickhouseHost" .) (include "zelkor-platform.clickhouseNativePort" .) | quote }}
- name: CLICKHOUSE_USER
  value: {{ .Values.clickhouse.auth.username | default "clickhouse" | quote }}
- name: CLICKHOUSE_PASSWORD
  value: {{ include "zelkor-platform.clickhousePassword" . | quote }}
- name: CLICKHOUSE_DB
  value: "default"
- name: CLICKHOUSE_CLUSTER_ENABLED
  value: "false"
- name: REDIS_HOST
  value: {{ include "zelkor-platform.valkeyHost" . | quote }}
- name: REDIS_PORT
  value: {{ include "zelkor-platform.valkeyPort" . | quote }}
{{- $redisPass := include "zelkor-platform.valkeyPassword" . -}}
{{- if $redisPass }}
- name: REDIS_AUTH
  value: {{ $redisPass | quote }}
{{- end }}
- name: SALT
  valueFrom:
    secretKeyRef:
      name: {{ include "zelkor-platform.fullname" . }}-langfuse
      key: salt
- name: ENCRYPTION_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "zelkor-platform.fullname" . }}-langfuse
      key: encryption-key
- name: TELEMETRY_ENABLED
  value: "false"
- name: LANGFUSE_MIGRATION_V4_WRITE_MODE
  value: {{ .Values.langfuse.migration.v4WriteMode | default "events_only" | quote }}
{{- $surfaces := .Values.langfuse.surfaces | default dict }}
{{- $llmConn := $surfaces.llmConnection | default dict }}
{{- if $llmConn.enabled }}
- name: LANGFUSE_LLM_CONNECTION_WHITELISTED_HOST
  value: {{ printf "%s-ai-gateway,%s-ai-gateway.%s.svc.cluster.local" (include "zelkor-platform.fullname" .) (include "zelkor-platform.fullname" .) .Release.Namespace | quote }}
{{- end }}
- name: LANGFUSE_BACKGROUND_MIGRATION_V4_ENABLE_HISTORIC_BACKFILL
  value: {{ .Values.langfuse.migration.enableHistoricBackfill | default false | quote }}
- name: LANGFUSE_MIGRATION_V4_NATIVE_OTEL_BEHAVIOUR
  value: {{ .Values.langfuse.migration.nativeOtelBehaviour | default "direct" | quote }}
- name: LANGFUSE_MIGRATION_V4_ALLOW_PREVIEW_OPT_IN
  value: {{ .Values.langfuse.migration.allowPreviewOptIn | default true | quote }}
{{- $evalSeed := $surfaces.evaluators | default dict }}
{{- if $evalSeed.seedCode }}
- name: LANGFUSE_CODE_EVAL_DISPATCHER
  value: "insecure-local"
- name: QUEUE_CONSUMER_CODE_EVAL_EXECUTION_QUEUE_IS_ENABLED
  value: "true"
{{- end }}
- name: LANGFUSE_LOG_LEVEL
  value: {{ include "zelkor-platform.vendorLogLevel" (dict "root" . "component" .Values.langfuse "vendor" "langfuse") | quote }}
{{ include "zelkor-platform.langfuseS3Env" . }}
{{- end }}

{{- define "zelkor-platform.langfuseWaitScript" -}}
until nc -z -w 2 {{ include "zelkor-platform.postgresHost" . }} {{ include "zelkor-platform.postgresPort" . }}; do
  echo "Waiting for postgresql..."
  sleep 1
done
until nc -z -w 2 {{ include "zelkor-platform.clickhouseHost" . }} {{ include "zelkor-platform.clickhouseHttpPort" . }}; do
  echo "Waiting for clickhouse..."
  sleep 1
done
until nc -z -w 2 {{ include "zelkor-platform.valkeyHost" . }} {{ include "zelkor-platform.valkeyPort" . }}; do
  echo "Waiting for valkey..."
  sleep 1
done
{{- if eq (include "zelkor-platform.seaweedfsRender" .) "true" }}
until nc -z -w 2 {{ include "zelkor-platform.fullname" . }}-seaweedfs 8333; do
  echo "Waiting for seaweedfs..."
  sleep 1
done
{{- end }}
echo "Dependencies ready."
{{- end }}

{{- define "zelkor-platform.qdrantUrl" -}}
{{- $override := .Values.mcp.qdrantMCP.url | default "" -}}
{{- if $override -}}
{{- $override -}}
{{- else -}}
{{- printf "http://%s-qdrant:6333" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{/*
True when NeMo I/O intercept is active on default /v1 traffic.
Defaults to true when guardrails.nemo.enabled unless explicitly disabled.
*/}}
{{- define "zelkor-platform.nemoInterceptEnabled" -}}
{{- if not .Values.guardrails.nemo.enabled -}}
false
{{- else if hasKey (.Values.guardrails.nemo.intercept | default dict) "enabled" -}}
{{- .Values.guardrails.nemo.intercept.enabled | toString -}}
{{- else -}}
true
{{- end -}}
{{- end }}

{{/*
LLM self-check I/O rails on content_safety (Yes/No completions via the gateway).
Chart default true. false omits those flows; intercept and extra* overlays remain.
*/}}
{{- define "zelkor-platform.nemoSelfCheckEnabled" -}}
{{- $sc := .Values.guardrails.nemo.selfCheck | default dict -}}
{{- if hasKey $sc "enabled" -}}
{{- $sc.enabled | toString -}}
{{- else -}}
true
{{- end -}}
{{- end }}

{{/*
Self-check mode for one side (.side = input|output): log records the verdict and never refuses,
block refuses on a block verdict, none skips the check. Defaults: input log, output none.
*/}}
{{- define "zelkor-platform.nemoSelfCheckMode" -}}
{{- $sc := .root.Values.guardrails.nemo.selfCheck | default dict -}}
{{- $mode := ternary "log" "none" (eq .side "input") -}}
{{- if hasKey $sc .side -}}{{- $mode = index $sc .side | toString -}}{{- end -}}
{{- if not (has $mode (list "log" "block" "none")) -}}
{{- fail (printf "workspace.policies.nemo.selfCheck.%s must be log, block or none (got %q)" .side $mode) -}}
{{- end -}}
{{- if eq (include "zelkor-platform.nemoSelfCheckEnabled" .root) "true" -}}{{ $mode }}{{- else -}}none{{- end -}}
{{- end }}

{{/*
Default model id from enabled providers. Matches scripts/lib/cluster-install.sh DEFAULT_LLM_MODEL precedence.
*/}}
{{- define "zelkor-platform.aiGatewayDerivedDefaultModel" -}}
{{- $p := .Values.aiGateway.providers | default dict -}}
{{- if $p.openai.apiKey -}}
openai/gpt-4o-mini
{{- else if $p.ollamaCloud.apiKey -}}
gpt-oss:20b
{{- else if $p.ollamaLocal.host -}}
ollama/llama3.2
{{- else if $p.anthropic.apiKey -}}
anthropic/claude-3-5-sonnet
{{- else if $p.gemini.apiKey -}}
gemini/gemini-2.0-flash
{{- else if $p.vllm.backendUrl -}}
vllm/default
{{- else if eq (include "zelkor-platform.aiGatewayAzureEnabled" .) "true" -}}
azure/gpt-4o-mini
{{- else if eq (include "zelkor-platform.aiGatewayBedrockEnabled" .) "true" -}}
bedrock/amazon.titan-text-lite-v1
{{- else if eq (include "zelkor-platform.aiGatewayVertexEnabled" .) "true" -}}
vertex/gemini-2.0-flash
{{- else if eq (include "zelkor-platform.aiGatewayCohereEnabled" .) "true" -}}
cohere/command-r
{{- end -}}
{{- end }}

{{/*
Pinned NeMo main/self-check model: nemo.model, aiGateway.defaultModel, provider-derived, else openai/gpt-4o-mini.
Request model injects onto type=main only at runtime and must not change this.
*/}}
{{- define "zelkor-platform.nemoEffectiveModel" -}}
{{- $explicit := .Values.guardrails.nemo.model | default "" -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else -}}
{{- $default := .Values.aiGateway.defaultModel | default "" -}}
{{- if $default -}}
{{- $default -}}
{{- else -}}
{{- $derived := include "zelkor-platform.aiGatewayDerivedDefaultModel" . -}}
{{- if $derived -}}
{{- $derived -}}
{{- else -}}
openai/gpt-4o-mini
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Model id for self-check Yes/No rails. selfCheck.model, else nemoEffectiveModel.
*/}}
{{- define "zelkor-platform.nemoSelfCheckModel" -}}
{{- $sc := .Values.guardrails.nemo.selfCheck | default dict -}}
{{- $explicit := $sc.model | default "" -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else -}}
{{- include "zelkor-platform.nemoEffectiveModel" . -}}
{{- end -}}
{{- end }}

{{/*
NeMo AIServiceBackend is required for intercept or legacy nemo/* prefix routing.
*/}}
{{- define "zelkor-platform.nemoAiGatewayBackendEnabled" -}}
{{- if not .Values.guardrails.nemo.enabled -}}
false
{{- else if eq (include "zelkor-platform.nemoInterceptEnabled" .) "true" -}}
true
{{- else -}}
{{- (.Values.guardrails.nemo.aiGatewayRoute.enabled | default false) | toString -}}
{{- end -}}
{{- end }}

{{/*
Public Agent Protocol hostname. Prefer gateway.hosts.agents (product-neutral).
gateway.hosts.aegra is a one-upgrade fallback for existing overlays.
*/}}
{{- define "zelkor-platform.agentsHost" -}}
{{- $h := "" -}}
{{- if and (hasKey .Values.gateway "hosts") (hasKey .Values.gateway.hosts "agents") -}}
{{- $h = .Values.gateway.hosts.agents | default "" -}}
{{- end -}}
{{- if and (not $h) (hasKey .Values.gateway "hosts") (hasKey .Values.gateway.hosts "aegra") -}}
{{- $h = .Values.gateway.hosts.aegra | default "" -}}
{{- end -}}
{{- $h -}}
{{- end }}

{{/*
Helm `default` treats false as empty. Use hasKey for create* flags.
*/}}
{{- define "zelkor-platform.gatewayCreateGatewayClass" -}}
{{- if hasKey .Values.gateway "createGatewayClass" -}}
{{- .Values.gateway.createGatewayClass -}}
{{- else -}}
true
{{- end -}}
{{- end }}
{{- define "zelkor-platform.gatewayCreateGateway" -}}
{{- if hasKey .Values.gateway "createGateway" -}}
{{- .Values.gateway.createGateway -}}
{{- else -}}
true
{{- end -}}
{{- end }}

{{- define "zelkor-platform.gatewayClassName" -}}
{{- .Values.gateway.gatewayClassName | default "eg" -}}
{{- end }}

{{- define "zelkor-platform.envoyDataplaneServiceName" -}}
{{- $ep := .Values.gateway.envoyProxy | default dict -}}
{{- $svc := $ep.service | default dict -}}
{{- $explicit := $svc.name | default "" -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else -}}
{{- printf "%s-%s-dataplane" .Release.Namespace (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.envoyDataplaneHost" -}}
{{- $override := ((.Values.aiGateway.inClusterService).targetHost) | default "" -}}
{{- if $override -}}
{{- $override -}}
{{- else if eq (include "zelkor-platform.envoyProxyEmit" . | trim) "true" -}}
{{- printf "%s.envoy-gateway-system.svc.cluster.local" (include "zelkor-platform.envoyDataplaneServiceName" .) -}}
{{- end -}}
{{- end }}

{{/*
parentRefs target: overlay gateway.parentRef or this release's Gateway.
*/}}
{{- define "zelkor-platform.gatewayParentRef" -}}
{{- $pr := .Values.gateway.parentRef | default dict -}}
{{- $name := $pr.name | default "" -}}
{{- if not $name -}}
{{- $name = printf "%s-gateway" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- $ns := $pr.namespace | default "" -}}
{{- if not $ns -}}
{{- $ns = .Release.Namespace -}}
{{- end -}}
- group: gateway.networking.k8s.io
  kind: Gateway
  name: {{ $name | quote }}
  namespace: {{ $ns | quote }}
{{- with $pr.sectionName }}
  sectionName: {{ . | quote }}
{{- end }}
{{- end }}

{{/*
Hostnames accepted by AIGatewayRoute (external dev + in-cluster service DNS).
*/}}
{{- define "zelkor-platform.aiGatewayHostnames" -}}
{{- $hosts := list -}}
{{- if .Values.gateway.hosts.aiGateway -}}
{{- $hosts = append $hosts .Values.gateway.hosts.aiGateway -}}
{{- end -}}
{{- if .Values.aiGateway.inClusterService.enabled -}}
{{- $short := printf "%s-ai-gateway" (include "zelkor-platform.fullname" .) -}}
{{- $fqdn := printf "%s.%s.svc.cluster.local" $short .Release.Namespace -}}
{{- $hosts = append $hosts $short -}}
{{- $hosts = append $hosts $fqdn -}}
{{- end -}}
{{- $hosts | uniq | toJson -}}
{{- end }}

{{/*
OpenAI-compatible base URL for in-cluster agent runtimes (Aegra, MCP).
*/}}
{{- define "zelkor-platform.openAiBaseUrl" -}}
{{- /* Prefer *-ai-gateway Service DNS (Host matches AIGatewayRoute). internalUrl is the Envoy
     data-plane FQDN for NeMo, which sets Host: gateway.hosts.aiGateway separately. */ -}}
{{- if .Values.aiGateway.inClusterService.enabled -}}
{{- $port := .Values.aiGateway.inClusterService.port | default 80 -}}
{{- printf "http://%s-ai-gateway:%v/v1" (include "zelkor-platform.fullname" .) $port -}}
{{- else if .Values.aiGateway.internalUrl -}}
{{- .Values.aiGateway.internalUrl -}}
{{- else -}}
{{- printf "http://%s-ai-gateway:8080/v1" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.mcpUrl" -}}
{{- printf "http://%s-mcp" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.mcpHostnames" -}}
{{- $hosts := list -}}
{{- if .Values.gateway.hosts.mcp -}}
{{- $hosts = append $hosts .Values.gateway.hosts.mcp -}}
{{- end -}}
{{- $short := printf "%s-mcp" (include "zelkor-platform.fullname" .) -}}
{{- $fqdn := printf "%s.%s.svc.cluster.local" $short .Release.Namespace -}}
{{- $hosts = append $hosts $short -}}
{{- $hosts = append $hosts $fqdn -}}
{{- $hosts | uniq | toJson -}}
{{- end }}

{{- define "zelkor-platform.gatewayDataplaneNamespace" -}}
{{- $dp := (.Values.gateway.dataplane | default dict) -}}
{{- $dp.namespace | default "envoy-gateway-system" -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayInternalUrl" -}}
{{- /* Same Host as AIGatewayRoute (*-ai-gateway). Envoy dataplane FQDN 404s. */ -}}
{{- if .Values.aiGateway.inClusterService.enabled -}}
{{- $port := .Values.aiGateway.inClusterService.port | default 80 -}}
{{- printf "http://%s-ai-gateway:%v/v1" (include "zelkor-platform.fullname" .) $port -}}
{{- else -}}
{{- $override := .Values.aiGateway.internalUrl | default "" -}}
{{- if not $override -}}
{{- $override = .Values.mcp.qdrantMCP.aiGatewayUrl | default "" -}}
{{- end -}}
{{- if $override -}}
{{- $override -}}
{{- else -}}
{{- printf "http://%s:80/v1" (include "zelkor-platform.envoyDataplaneHost" .) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- /* NeMo trace sink: "langfuse" (bundled Langfuse init project) or "otlp" (the platform's
     single-sink OTLP relay, e.g. profile=perimeter with perimeter.guardrails); "" = off. */}}
{{- define "zelkor-platform.nemoOtelMode" -}}
{{- $init := .Values.langfuse.init | default dict -}}
{{- if .Values.guardrails.nemo.observability.otel.enabled -}}
{{- if and .Values.langfuse.enabled $init.enabled -}}
langfuse
{{- else if eq (include "zelkor-platform.otlpRelayEnabled" .) "true" -}}
otlp
{{- end -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.nemoOtelEnabled" -}}
{{- if include "zelkor-platform.nemoOtelMode" . -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.nemoOtelCaptureContent" -}}
{{- if eq (include "zelkor-platform.nemoOtelMode" .) "otlp" -}}
{{- ((.Values.platform.telemetry).otlp).captureContent | default false -}}
{{- else -}}
{{- .Values.guardrails.nemo.observability.otel.captureContent | default false -}}
{{- end -}}
{{- end }}

{{/*
Resolved Langfuse ingest keys for init project (values, BYO secret, or cluster init secret).
*/}}
{{- define "zelkor-platform.langfuseInitIngestCredentials" -}}
{{- $init := .Values.langfuse.init | default dict -}}
{{- $pk := $init.projectPublicKey | default "" | toString | trim -}}
{{- $sk := $init.projectSecretKey | default "" | toString | trim -}}
{{- $initSecretName := include "zelkor-platform.langfuseInitSecretName" . -}}
{{- if and (not $pk) (not $sk) $init.existingSecret }}
{{- $byo := lookup "v1" "Secret" .Release.Namespace $init.existingSecret -}}
{{- if and $byo $byo.data (index $byo.data "publicKey") (index $byo.data "secretKey") }}
{{- $pk = index $byo.data "publicKey" | b64dec -}}
{{- $sk = index $byo.data "secretKey" | b64dec -}}
{{- end }}
{{- end }}
{{- if and (not $pk) (not $sk) (not $init.existingSecret) }}
{{- $existing := lookup "v1" "Secret" .Release.Namespace $initSecretName -}}
{{- if and $existing $existing.data (index $existing.data "publicKey") (index $existing.data "secretKey") }}
{{- $pk = index $existing.data "publicKey" | b64dec -}}
{{- $sk = index $existing.data "secretKey" | b64dec -}}
{{- end }}
{{- end }}
{{- printf "publicKey: %s\nsecretKey: %s" $pk $sk -}}
{{- end }}

{{- define "zelkor-platform.nemoOtelEnv" -}}
{{- if eq (include "zelkor-platform.nemoOtelEnabled" .) "true" }}
{{- $creds := include "zelkor-platform.langfuseInitIngestCredentials" . | fromYaml -}}
- name: OTEL_SERVICE_NAME
  value: {{ printf "%s-nemo" (include "zelkor-platform.fullname" .) | quote }}
- name: OTEL_TRACES_EXPORTER
  value: otlp
- name: OTEL_METRICS_EXPORTER
  value: none
- name: OTEL_LOGS_EXPORTER
  value: none
- name: OTEL_EXPORTER_OTLP_PROTOCOL
  value: http/protobuf
{{- if eq (include "zelkor-platform.nemoOtelMode" .) "otlp" }}
{{- /* Same path as wrapped agents: the gateway's OTLP relay, authenticated with the consumer key. */}}
{{- include "zelkor-platform.aiGatewayKeyEnv" (dict "root" . "name" "ZELKOR_CONSUMER_KEY" "secret" (include "zelkor-platform.aiGatewayConsumerSecret" .) "key" "agents") | nindent 0 }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ printf "http://%s-otlp.%s.svc.cluster.local:%v" (include "zelkor-platform.fullname" .) .Release.Namespace (.Values.aiGateway.inClusterService.port | default 80) | quote }}
- name: OTEL_EXPORTER_OTLP_HEADERS
  value: "authorization=Bearer%20$(ZELKOR_CONSUMER_KEY)"
{{- else }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ printf "http://%s-langfuse:3000/api/public/otel" (include "zelkor-platform.fullname" .) | quote }}
{{- if and $creds.publicKey $creds.secretKey }}
- name: OTEL_EXPORTER_OTLP_HEADERS
  value: {{ printf "Authorization=Basic %s" (b64enc (printf "%s:%s" $creds.publicKey $creds.secretKey)) | quote }}
{{- end }}
- name: LANGFUSE_EXTRA_OTLP
  value: {{ (.Values.langfuse.extraProjects | default list) | toJson | quote }}
{{- end }}
{{- end }}
{{- end }}

{{- define "zelkor-platform.nemoLangfuseOtelEnvFrom" -}}
{{- if eq (include "zelkor-platform.nemoOtelMode" .) "langfuse" }}
- secretRef:
    name: {{ include "zelkor-platform.langfuseOtelSecretName" . }}
{{- end }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "zelkor-platform.selectorLabels" -}}
app.kubernetes.io/name: {{ include "zelkor-platform.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Render a container image from {repository, tag, digest}. Digest wins when set.
Usage: {{ include "zelkor-platform.image" .Values.aegra.image }}
*/}}
{{- define "zelkor-platform.image" -}}
{{- $img := . -}}
{{- if and $img.digest (ne $img.digest "") -}}
{{- printf "%s@%s" $img.repository $img.digest -}}
{{- else -}}
{{- printf "%s:%s" $img.repository ($img.tag | default "1.0.0") -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.langfuseInitKeysConfigured" -}}
{{- $init := .Values.langfuse.init | default dict -}}
{{- if and .Values.langfuse.enabled $init.enabled -}}
true
{{- end -}}
{{- end }}

{{- define "zelkor-platform.langfuseInitSecretName" -}}
{{- $init := .Values.langfuse.init | default dict -}}
{{- if $init.existingSecret -}}
{{- $init.existingSecret -}}
{{- else -}}
{{- printf "%s-langfuse-init" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.langfuseBootstrapWaitInitContainer" -}}
{{- if eq (include "zelkor-platform.langfuseInitKeysConfigured" .) "true" }}
{{- $init := .Values.langfuse.init | default dict -}}
{{- $pk := $init.projectPublicKey | default "" | toString | trim -}}
{{- $sk := $init.projectSecretKey | default "" | toString | trim -}}
{{- $lfHost := printf "http://%s-langfuse:3000" (include "zelkor-platform.fullname" .) -}}
- name: wait-langfuse-bootstrap
  image: {{ .Values.global.initContainerImage | default "busybox:1.38.0" | quote }}
  env:
    - name: LANGFUSE_HOST
      value: {{ $lfHost | quote }}
    {{- if and $pk $sk }}
    - name: LANGFUSE_PUBLIC_KEY
      value: {{ $pk | quote }}
    - name: LANGFUSE_SECRET_KEY
      value: {{ $sk | quote }}
    {{- else }}
    - name: LANGFUSE_PUBLIC_KEY
      valueFrom:
        secretKeyRef:
          name: {{ include "zelkor-platform.langfuseInitSecretName" . }}
          key: publicKey
    - name: LANGFUSE_SECRET_KEY
      valueFrom:
        secretKeyRef:
          name: {{ include "zelkor-platform.langfuseInitSecretName" . }}
          key: secretKey
    {{- end }}
  command:
    - sh
    - -c
    - |
      set -e
      deadline=$(( $(date +%s) + 1200 ))
      while [ "$(date +%s)" -lt "$deadline" ]; do
        if wget -q -O /dev/null "${LANGFUSE_HOST}/api/public/health" 2>/dev/null; then
          auth=$(printf '%s:%s' "${LANGFUSE_PUBLIC_KEY}" "${LANGFUSE_SECRET_KEY}" | base64 | tr -d '\n')
          if wget -q -O /dev/null --header="Authorization: Basic ${auth}" "${LANGFUSE_HOST}/api/public/llm-connections" 2>/dev/null; then
            echo "Langfuse init project API ready"
            exit 0
          fi
        fi
        sleep 5
      done
      echo "Timed out waiting for Langfuse bootstrap (init project API)" >&2
      exit 1
{{- end }}
{{- end }}

{{- define "zelkor-platform.langfuseAdminSecretName" -}}
{{- $a := .Values.langfuse.admin | default dict -}}
{{- if $a.existingSecret -}}
{{- $a.existingSecret -}}
{{- else -}}
{{- printf "%s-langfuse-admin" (include "zelkor-platform.fullname" .) -}}
{{- end -}}
{{- end }}

{{/*
OTEL ingest keys for GitOps zelkor-agent workers (envFrom). Same gate as aegraOtelEnv.
*/}}
{{- define "zelkor-platform.langfuseOtelSecretName" -}}
{{- printf "%s-langfuse-otel" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.langfuseAdminEmailHost" -}}
{{- $host := .Values.gateway.hosts.langfuse | default "" -}}
{{- if not $host -}}
{{- $u := .Values.langfuse.nextauthUrl | default "" -}}
{{- $u = trimPrefix "https://" $u -}}
{{- $u = trimPrefix "http://" $u -}}
{{- $host = index (splitList "/" $u) 0 -}}
{{- $host = index (splitList ":" $host) 0 -}}
{{- end -}}
{{- if not $host -}}
{{- $host = "localhost" -}}
{{- end -}}
{{- $host -}}
{{- end }}

{{- define "zelkor-platform.imagePullPolicy" -}}
{{- $img := .image | default dict -}}
{{- $root := .root -}}
{{- $img.pullPolicy | default $root.Values.global.imagePullPolicy | default "IfNotPresent" -}}
{{- end }}

{{- define "zelkor-platform.imagePullSecrets" -}}
{{- with .Values.global.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
Render startup/liveness/readiness probes and resources from a component values object.
Usage: {{ include "zelkor-platform.containerProbes" (dict "root" . "values" .Values.aegra) | nindent 10 }}
Set a probe to null in values to omit it. Strings inside probes are tpl-evaluated against root.
*/}}
{{- define "zelkor-platform.containerProbes" -}}
{{- $root := .root -}}
{{- $v := .values -}}
{{- with $v.startupProbe }}
startupProbe:
  {{- tpl (toYaml .) $root | nindent 2 }}
{{- end }}
{{- with $v.livenessProbe }}
livenessProbe:
  {{- tpl (toYaml .) $root | nindent 2 }}
{{- end }}
{{- with $v.readinessProbe }}
readinessProbe:
  {{- tpl (toYaml .) $root | nindent 2 }}
{{- end }}
{{- with $v.resources }}
resources:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
gVisor provisioning mode. auto does not install runsc. Preflight or an explicit
mode=daemonset opt-in selects the node installer.
*/}}
{{- define "zelkor-platform.gvisorProvisioningMode" -}}
{{- $prov := .Values.security.sandbox.provisioning | default dict -}}
{{- $mode := $prov.mode | default "auto" -}}
{{- if eq $mode "auto" -}}
auto
{{- else -}}
{{ $mode }}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.gvisorInstallerEnabled" -}}
{{- if .Values.security.sandbox.enabled -}}
{{- eq (include "zelkor-platform.gvisorProvisioningMode" .) "daemonset" -}}
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.gvisorCreateRuntimeClass" -}}
{{- if kindIs "bool" .Values.security.sandbox.createRuntimeClass -}}
{{- if .Values.security.sandbox.createRuntimeClass -}}true{{- else -}}false{{- end -}}
{{- else -}}
true
{{- end -}}
{{- end }}

{{- define "zelkor-platform.gvisorRuntimeClassEnabled" -}}
{{- if and .Values.security.sandbox.enabled (ne (include "zelkor-platform.gvisorProvisioningMode" .) "none") (eq (include "zelkor-platform.gvisorCreateRuntimeClass" .) "true") -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.gvisorVerifyHookEnabled" -}}
{{- $verify := .Values.security.sandbox.provisioning.verify | default dict -}}
{{- if kindIs "bool" $verify.enabled -}}
{{- if $verify.enabled -}}true{{- else -}}false{{- end -}}
{{- else -}}
true
{{- end -}}
{{- end }}

{{- define "zelkor-platform.gvisorVerifyEnabled" -}}
{{- if and (eq (include "zelkor-platform.gvisorRuntimeClassEnabled" .) "true") (eq (include "zelkor-platform.gvisorVerifyHookEnabled" .) "true") -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.gvisorRelease" -}}
{{- $prov := .Values.security.sandbox.provisioning | default dict -}}
{{ $prov.gvisorRelease | default "20261019" }}
{{- end }}

{{- define "zelkor-platform.gvisorRuntimeClassName" -}}
{{ .Values.security.sandbox.runtimeClass | default "gvisor" }}
{{- end }}

{{/*
Shared nodeSelector / tolerations for gVisor installer DaemonSet pod spec (indented under spec:).
*/}}
{{- define "zelkor-platform.gvisorNodeScheduling" }}
{{- $nodes := .Values.security.sandbox.nodes | default dict }}
{{- $selector := $nodes.selector | default dict }}
{{- if $selector }}
nodeSelector:
{{ toYaml $selector | indent 2 }}
{{- end }}
{{- $tols := $nodes.tolerations | default list }}
{{- if $tols }}
tolerations:
{{ toYaml $tols | indent 2 }}
{{- end }}
{{- end }}

{{/*
Label the installer sets on a node after runsc is in the effective containerd config.
RuntimeClass scheduling requires it in daemonset mode so workers skip nodes where install failed.
*/}}
{{- define "zelkor-platform.gvisorReadyLabelKey" -}}
zelkor.io/gvisor-ready
{{- end }}

{{/*
RuntimeClass scheduling block (indented under RuntimeClass spec).
*/}}
{{- define "zelkor-platform.gvisorRuntimeClassScheduling" }}
{{- $nodes := .Values.security.sandbox.nodes | default dict }}
{{- $selector := $nodes.selector | default dict }}
{{- $tols := $nodes.tolerations | default list }}
{{- $ready := eq (include "zelkor-platform.gvisorInstallerEnabled" .) "true" }}
{{- if or $selector $tols $ready }}
scheduling:
{{- if or $selector $ready }}
  nodeSelector:
{{- if $selector }}
{{ toYaml $selector | indent 4 }}
{{- end }}
{{- if $ready }}
    {{ include "zelkor-platform.gvisorReadyLabelKey" . }}: "true"
{{- end }}
{{- end }}
{{- if $tols }}
  tolerations:
{{ toYaml $tols | indent 4 }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Sandbox execution log env (orchestrator + worker).
Usage: {{ include "zelkor-platform.sandboxExecutionLogEnv" . | nindent 12 }}
*/}}
{{- define "zelkor-platform.sandboxExecutionLogEnv" -}}
{{- $log := .Values.security.sandbox.executionLog | default dict -}}
- name: SANDBOX_EXECUTION_LOG_ENABLED
  value: {{ ternary "true" "false" ($log.enabled | default true) | quote }}
- name: SANDBOX_INCLUDE_STDOUT_PREVIEW
  value: {{ ternary "true" "false" ($log.includeStdoutPreview | default false) | quote }}
- name: SANDBOX_SUSPICIOUS_ON_PROBE_PLUS_ERROR
  value: {{ ternary "true" "false" ($log.suspiciousOnProbePlusError | default true) | quote }}
{{- end }}

{{/*
Path B HA. Chart default false.
*/}}
{{- define "zelkor-platform.haEnabled" -}}
{{- $ha := .Values.highAvailability | default dict -}}
{{- if $ha.enabled -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.serviceMonitorEnabled" -}}
{{- $obs := .Values.observability | default dict -}}
{{- $sm := $obs.serviceMonitor | default dict -}}
{{- if $sm.enabled -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.envoyProxyEmit" -}}
{{- $ep := .Values.gateway.envoyProxy | default dict -}}
{{- if or $ep.enabled (eq (include "zelkor-platform.haEnabled" . | trim) "true") -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayAzureEnabled" -}}
{{- $a := .Values.aiGateway.providers.azure | default dict -}}
{{- if and $a.apiKey $a.endpoint -}}true{{- else -}}false{{- end -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayBedrockEnabled" -}}
{{- $b := .Values.aiGateway.providers.bedrock | default dict -}}
{{- if and $b.accessKeyId $b.secretAccessKey -}}true{{- else -}}false{{- end -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayVertexEnabled" -}}
{{- $v := .Values.aiGateway.providers.vertex | default dict -}}
{{- if and $v.project $v.region -}}true{{- else -}}false{{- end -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayCohereEnabled" -}}
{{- $c := .Values.aiGateway.providers.cohere | default dict -}}
{{- if $c.apiKey -}}true{{- else -}}false{{- end -}}
{{- end }}

{{- define "zelkor-platform.azureHostname" -}}
{{- $ep := (.Values.aiGateway.providers.azure.endpoint | default "") -}}
{{- if not (contains "://" $ep) -}}
{{- $ep = printf "https://%s" $ep -}}
{{- end -}}
{{- (urlParse $ep).hostname | required "aiGateway.providers.azure.endpoint must include a hostname" -}}
{{- end }}

{{- define "zelkor-platform.vertexAnthropicRegion" -}}
{{- $v := .Values.aiGateway.providers.vertex | default dict -}}
{{- $v.anthropicRegion | default $v.region -}}
{{- end }}

{{/* GCP global location uses aiplatform.googleapis.com, not global-aiplatform.googleapis.com */}}
{{- define "zelkor-platform.vertexAIHostname" -}}
{{- $region := . | required "vertexAIHostname: region is required" -}}
{{- if eq $region "global" -}}
aiplatform.googleapis.com
{{- else -}}
{{- printf "%s-aiplatform.googleapis.com" $region -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.jwksEgressRules" -}}
{{- $jwt := ((.Values.platform.tenants).jwt | default dict) -}}
{{- range $jwt.jwksEgressCIDRs | default list }}
- to:
    - ipBlock:
        cidr: {{ . | quote }}
  ports:
    - protocol: TCP
      port: 443
{{- end }}
{{- end }}

{{- define "zelkor-platform.aiGatewayHasProviders" -}}
{{- $p := .Values.aiGateway.providers | default dict -}}
{{- $compat := $p.openaiCompat | default list -}}
{{- $n := 0 -}}
{{- if $p.openai.apiKey }}{{ $n = add $n 1 }}{{ end -}}
{{- if $p.anthropic.apiKey }}{{ $n = add $n 1 }}{{ end -}}
{{- if $p.gemini.apiKey }}{{ $n = add $n 1 }}{{ end -}}
{{- if $p.vllm.backendUrl }}{{ $n = add $n 1 }}{{ end -}}
{{- if $p.ollamaCloud.apiKey }}{{ $n = add $n 1 }}{{ end -}}
{{- if $p.ollamaLocal.host }}{{ $n = add $n 1 }}{{ end -}}
{{- if eq (include "zelkor-platform.aiGatewayAzureEnabled" .) "true" }}{{ $n = add $n 1 }}{{ end -}}
{{- if eq (include "zelkor-platform.aiGatewayBedrockEnabled" .) "true" }}{{ $n = add $n 1 }}{{ end -}}
{{- if eq (include "zelkor-platform.aiGatewayVertexEnabled" .) "true" }}{{ $n = add $n 1 }}{{ end -}}
{{- if eq (include "zelkor-platform.aiGatewayCohereEnabled" .) "true" }}{{ $n = add $n 1 }}{{ end -}}
{{- range $compat -}}
{{- if and .name .host .modelMatch }}{{ $n = add $n 1 }}{{ end -}}
{{- end -}}
{{- if gt $n 0 -}}true{{- else -}}false{{- end -}}
{{- end }}

{{/*
JSON array of backend+match pairs for AIGatewayRoute. Prefix-namespaced ids avoid gemini/claude collisions.
*/}}
{{- define "zelkor-platform.aiGatewayProviderMatches" -}}
{{- $p := .Values.aiGateway.providers | default dict -}}
{{- $full := include "zelkor-platform.fullname" . -}}
{{- $rules := list -}}
{{- if $p.openai.apiKey -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-openai" $full) "match" "^(openai/.*|gpt-[0-9].*|o1.*|o3.*|text-embedding.*|chatgpt-.*)") -}}
{{- end -}}
{{- if $p.anthropic.apiKey -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-anthropic" $full) "match" "^(anthropic/.*|claude-.*)") -}}
{{- end -}}
{{- if $p.gemini.apiKey -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-gemini" $full) "match" "^(gemini/.*|gemini-.*)") -}}
{{- end -}}
{{- if $p.vllm.backendUrl -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-vllm" $full) "match" "^(vllm/.*)") -}}
{{- end -}}
{{- if $p.ollamaCloud.apiKey -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-ollama-cloud" $full) "match" "^(gpt-oss.*|deepseek-r1.*|qwen3.*|gemma4.*|gemma.*)") -}}
{{- end -}}
{{- if $p.ollamaLocal.host -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-ollama-local" $full) "match" "^(ollama/.*|llama.*|deepseek.*|qwen.*|mistral.*|phi.*|codellama.*)") -}}
{{- end -}}
{{- if eq (include "zelkor-platform.aiGatewayAzureEnabled" .) "true" -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-azure" $full) "match" "^(azure/.*)") -}}
{{- end -}}
{{- if eq (include "zelkor-platform.aiGatewayBedrockEnabled" .) "true" -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-bedrock" $full) "match" "^(bedrock/.*)") -}}
{{- if $p.bedrock.anthropic -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-bedrock-anthropic" $full) "match" "^(bedrock-anthropic/.*)") -}}
{{- end -}}
{{- end -}}
{{- if eq (include "zelkor-platform.aiGatewayVertexEnabled" .) "true" -}}
{{- /* Envoy GCPVertexAI uses the request model id in the Vertex URL; vertex/ prefix is routing-only and must not be sent. */ -}}
{{- $vertexMatch := "^(vertex/.*)" -}}
{{- if not $p.gemini.apiKey -}}
{{- $vertexMatch = "^(gemini-.*)" -}}
{{- end -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-vertex" $full) "match" $vertexMatch) -}}
{{- if $p.vertex.anthropic -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-vertex-anthropic" $full) "match" "^(vertex-anthropic/.*)") -}}
{{- end -}}
{{- end -}}
{{- if eq (include "zelkor-platform.aiGatewayCohereEnabled" .) "true" -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-cohere" $full) "match" "^(cohere/.*)") -}}
{{- end -}}
{{- range $p.openaiCompat | default list -}}
{{- if and .name .host .modelMatch -}}
{{- $rules = append $rules (dict "backend" (printf "%s-backend-compat-%s" $full .name) "match" .modelMatch) -}}
{{- end -}}
{{- end -}}
{{- $rules | toJson -}}
{{- end }}

{{/*
Model names under "zelkor/" belong to Zelkor Pro's routing route. No CE model name, provider model id
or provider match may take one, so a Pro rule never ties with a CE rule.
*/}}
{{- define "zelkor-platform.aiGatewayReservedPrefix" -}}
{{- $m := .Values.aiGateway | default dict -}}
{{- $names := list ($m.defaultModel | default "") -}}
{{- range ($m.virtualModels | default list) }}{{ $names = append $names (.name | default "") }}{{ end -}}
{{- range $key, $prov := ($m.providers | default dict) -}}
{{- if kindIs "map" $prov }}{{ range ($prov.models | default list) }}{{ $names = append $names . }}{{ end }}{{ end -}}
{{- end -}}
{{- range $names -}}
{{- if hasPrefix "zelkor/" (. | toString | trim) -}}
{{- fail (printf "workspace.models: %q uses the reserved prefix zelkor/ (Zelkor Pro routing). Pick another name." (. | toString | trim)) -}}
{{- end -}}
{{- end -}}
{{- range (include "zelkor-platform.aiGatewayProviderMatches" . | fromJsonArray) -}}
{{- if regexMatch .match "zelkor/reserved" -}}
{{- fail (printf "workspace.models: the model match %q of %s also matches zelkor/ names (reserved for Zelkor Pro routing). Narrow it." .match .backend) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Exact x-ai-eg-model ids for the Envoy AI Gateway v1.1 catalog (/v1/models).
Regex matches alone are not listed; completions then 500 with an empty body.
*/}}
{{- define "zelkor-platform.aiGatewayExactModelMatches" -}}
{{- $matches := include "zelkor-platform.aiGatewayProviderMatches" . | fromJsonArray -}}
{{- $seen := dict -}}
{{- /* A virtual model name (also usable as defaultModel) has its own rule, never a provider one. */ -}}
{{- range (.Values.aiGateway.virtualModels | default list) }}{{ $_ := set $seen ((.name | default "") | toString | trim) true }}{{ end -}}
{{- $out := list -}}
{{- $candidates := list -}}
{{- $dm := (.Values.aiGateway.defaultModel | default "") | toString | trim -}}
{{- if $dm -}}
{{- $candidates = append $candidates $dm -}}
{{- end -}}
{{- $derived := include "zelkor-platform.aiGatewayDerivedDefaultModel" . | toString | trim -}}
{{- if $derived -}}
{{- $candidates = append $candidates $derived -}}
{{- end -}}
{{- range $key, $prov := (.Values.aiGateway.providers | default dict) -}}
{{- if kindIs "map" $prov -}}
{{- range ($prov.models | default list) -}}
{{- $id := . | toString | trim -}}
{{- if and $id (ne $id "*") -}}
{{- $candidates = append $candidates $id -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- range $candidates -}}
{{- $model := . -}}
{{- if not (index $seen $model) -}}
{{- $_ := set $seen $model true -}}
{{- $backend := "" -}}
{{- range $matches -}}
{{- if and (eq $backend "") (regexMatch .match $model) -}}
{{- $backend = .backend -}}
{{- end -}}
{{- end -}}
{{- if $backend -}}
{{- $out = append $out (dict "backend" $backend "model" $model) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{/*
G4a: workspace.models.virtualModels -> JSON [{name, backends: [{backend, model}]}].
Each model id resolves to its provider backend like a direct call; list order = fallback order.
*/}}
{{- define "zelkor-platform.aiGatewayVirtualModels" -}}
{{- $matches := include "zelkor-platform.aiGatewayProviderMatches" . | fromJsonArray -}}
{{- /* Names a provider already lists (defaultModel may name a virtual model on purpose). */ -}}
{{- $taken := dict -}}
{{- $derived := include "zelkor-platform.aiGatewayDerivedDefaultModel" . | toString | trim -}}
{{- if $derived }}{{ $_ := set $taken $derived true }}{{ end -}}
{{- range $key, $prov := (.Values.aiGateway.providers | default dict) -}}
{{- if kindIs "map" $prov -}}
{{- range ($prov.models | default list) }}{{ $_ := set $taken (. | toString | trim) true }}{{ end -}}
{{- end -}}
{{- end -}}
{{- $out := list -}}
{{- range $i, $vm := (.Values.aiGateway.virtualModels | default list) -}}
{{- $name := ($vm.name | default "") | toString | trim -}}
{{- if not (regexMatch "^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$" $name) -}}
{{- fail (printf "workspace.models.virtualModels[%d].name %q: use letters, digits and . _ : / - (max 128)" $i $name) -}}
{{- end -}}
{{- if index $taken $name -}}
{{- fail (printf "workspace.models.virtualModels[%d].name %q is already a model id on this gateway" $i $name) -}}
{{- end -}}
{{- $_ := set $taken $name true -}}
{{- $models := $vm.models | default list -}}
{{- if not $models -}}
{{- fail (printf "workspace.models.virtualModels %q needs models: an ordered list of model ids (first = primary)" $name) -}}
{{- end -}}
{{- $backends := list -}}
{{- range $models -}}
{{- $model := . | toString | trim -}}
{{- $backend := "" -}}
{{- range $matches -}}
{{- if and (eq $backend "") (regexMatch .match $model) -}}
{{- $backend = .backend -}}
{{- end -}}
{{- end -}}
{{- if not $backend -}}
{{- fail (printf "workspace.models.virtualModels %q: model %q matches no enabled provider" $name $model) -}}
{{- end -}}
{{- $backends = append $backends (dict "backend" $backend "model" $model) -}}
{{- end -}}
{{- $out = append $out (dict "name" $name "backends" $backends) -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{/*
backendRefs for one virtual model: priority = list position; the backend gets the real model id.
Fallback to the next priority is the retry on the AI gateway BackendTrafficPolicy.
*/}}
{{- define "zelkor-platform.virtualModelBackendRefs" -}}
{{- range $i, $b := .backends }}
- name: {{ $b.backend }}
  modelNameOverride: {{ $b.model | quote }}
  priority: {{ $i }}
{{- end }}
{{- end }}

{{- define "zelkor-platform.aiGatewayDefaultBackend" -}}
{{- $p := .Values.aiGateway.providers | default dict -}}
{{- $full := include "zelkor-platform.fullname" . -}}
{{- if $p.openai.apiKey -}}
{{- printf "%s-backend-openai" $full -}}
{{- else if $p.ollamaCloud.apiKey -}}
{{- printf "%s-backend-ollama-cloud" $full -}}
{{- else if $p.ollamaLocal.host -}}
{{- printf "%s-backend-ollama-local" $full -}}
{{- else if $p.anthropic.apiKey -}}
{{- printf "%s-backend-anthropic" $full -}}
{{- else if $p.gemini.apiKey -}}
{{- printf "%s-backend-gemini" $full -}}
{{- else if $p.vllm.backendUrl -}}
{{- printf "%s-backend-vllm" $full -}}
{{- else if eq (include "zelkor-platform.aiGatewayAzureEnabled" .) "true" -}}
{{- printf "%s-backend-azure" $full -}}
{{- else if eq (include "zelkor-platform.aiGatewayBedrockEnabled" .) "true" -}}
{{- printf "%s-backend-bedrock" $full -}}
{{- else if eq (include "zelkor-platform.aiGatewayVertexEnabled" .) "true" -}}
{{- printf "%s-backend-vertex" $full -}}
{{- else if eq (include "zelkor-platform.aiGatewayCohereEnabled" .) "true" -}}
{{- printf "%s-backend-cohere" $full -}}
{{- else -}}
{{- $found := "" -}}
{{- range $p.openaiCompat | default list -}}
{{- if and (not $found) .name .host .modelMatch -}}
{{- $found = printf "%s-backend-compat-%s" $full .name -}}
{{- end -}}
{{- end -}}
{{- $found -}}
{{- end -}}
{{- end }}


{{/*
AI Gateway caller auth. Agents present the consumer key on the agent route (every rule -> NeMo).
Only NeMo's own key opens the provider route on its separate hostname, so the bypass header grants nothing.
*/}}
{{- define "zelkor-platform.aiGatewayConsumerSecret" -}}
{{- printf "%s-ai-gateway-consumer" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayDeveloperSecret" -}}
{{- /* Developer keys (dev-<name>): accepted on the AI gateway route, and on relays that list them (R2). */ -}}
{{- printf "%s-ai-gateway-developers" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayNemoSecret" -}}
{{- printf "%s-ai-gateway-nemo" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayNemoHost" -}}
{{- printf "%s-ai-gateway-nemo" (include "zelkor-platform.fullname" .) -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayNemoHostnames" -}}
{{- $short := include "zelkor-platform.aiGatewayNemoHost" . -}}
{{- list $short (printf "%s.%s.svc.cluster.local" $short .Release.Namespace) | toJson -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayNemoUrl" -}}
{{- if .Values.aiGateway.inClusterService.enabled -}}
{{- printf "http://%s:%v/v1" (include "zelkor-platform.aiGatewayNemoHost" .) (.Values.aiGateway.inClusterService.port | default 80) -}}
{{- else -}}
{{- include "zelkor-platform.aiGatewayInternalUrl" . -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.aiGatewaySecretKey" -}}
{{- /* dict root name secret key value: explicit value, else the existing Secret, else generated. */ -}}
{{- $v := .value | default "" -}}
{{- if not $v -}}
{{- $s := lookup "v1" "Secret" .root.Release.Namespace .secret -}}
{{- if and $s $s.data (index $s.data .key) -}}
{{- $v = index $s.data .key | b64dec -}}
{{- end -}}
{{- end -}}
{{- if not $v -}}
{{- $v = randAlphaNum 48 -}}
{{- end -}}
{{- $v -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayKeyEnv" -}}
{{- /* dict root name secret key: env var from a caller-auth Secret (empty when the AI Gateway is off). */ -}}
- name: {{ .name }}
{{- if .root.Values.aiGateway.enabled }}
  valueFrom:
    secretKeyRef:
      name: {{ .secret }}
      key: {{ .key }}
{{- else }}
  value: ""
{{- end }}
{{- end }}

{{- define "zelkor-platform.aiGatewayKeys" -}}
{{- /* Resolved once per render (JSON): agents, nemo, previous. "previous" keeps the last consumer
     key valid after a rotation, so pods and agent releases that have not restarted yet still work. */ -}}
{{- if not (hasKey .Values "_zelkorAiGatewayKeys") -}}
{{- $consumer := include "zelkor-platform.aiGatewayConsumerSecret" . -}}
{{- $agents := include "zelkor-platform.aiGatewaySecretKey" (dict "root" . "secret" $consumer "key" "agents" "value" .Values.aiGateway.consumerKey) -}}
{{- $nemo := include "zelkor-platform.aiGatewaySecretKey" (dict "root" . "secret" (include "zelkor-platform.aiGatewayNemoSecret" .) "key" "nemo") -}}
{{- $previous := "" -}}
{{- $s := lookup "v1" "Secret" .Release.Namespace $consumer -}}
{{- if and $s $s.data -}}
{{- $old := index $s.data "agents" | default "" | b64dec -}}
{{- if and $old (ne $old $agents) -}}
{{- $previous = $old -}}
{{- else -}}
{{- $previous = index $s.data "agents-previous" | default "" | b64dec -}}
{{- end -}}
{{- end -}}
{{- $apps := dict -}}
{{- range ((.Values.aiGateway).appConsumers | default list) -}}
{{- $_ := set $apps . (include "zelkor-platform.aiGatewaySecretKey" (dict "root" $ "secret" $consumer "key" (printf "app-%s" .))) -}}
{{- end -}}
{{- $devs := dict -}}
{{- $devSecret := include "zelkor-platform.aiGatewayDeveloperSecret" . -}}
{{- range ((.Values.aiGateway).developerConsumers | default list) -}}
{{- $_ := set $devs . (include "zelkor-platform.aiGatewaySecretKey" (dict "root" $ "secret" $devSecret "key" (printf "dev-%s" .))) -}}
{{- end -}}
{{- $_ := set .Values "_zelkorAiGatewayKeys" (dict "agents" $agents "nemo" $nemo "previous" $previous "apps" $apps "developers" $devs) -}}
{{- end -}}
{{- index .Values "_zelkorAiGatewayKeys" | toJson -}}
{{- end }}

{{- define "zelkor-platform.aiGatewayKeyChecksum" -}}
{{- /* dict root key: restarts the pods that read this key when it rotates. */ -}}
{{- $keys := include "zelkor-platform.aiGatewayKeys" .root | fromJson -}}
{{- index $keys .key | sha256sum | trunc 16 -}}
{{- end }}


{{/*
Egress rules for a data tool: the listed destinations (egressTo), else the release's own datastore.
Usage: include "zelkor-platform.dataToolEgress" (dict "egressTo" list "component" "postgresql" "port" 5432)
*/}}
{{- define "zelkor-platform.dataToolEgress" -}}
{{- $rules := list -}}
{{- range (.egressTo | default list) -}}
{{- $peer := dict -}}
{{- if .cidr -}}
{{- $_ := set $peer "ipBlock" (dict "cidr" .cidr) -}}
{{- else -}}
{{- if .namespace -}}{{- $_ := set $peer "namespaceSelector" (dict "matchLabels" (dict "kubernetes.io/metadata.name" .namespace)) -}}{{- end -}}
{{- if .podSelector -}}{{- $_ := set $peer "podSelector" (dict "matchLabels" .podSelector) -}}{{- end -}}
{{- if not (or .namespace .podSelector) -}}{{- $_ := set $peer "podSelector" (dict) -}}{{- end -}}
{{- end -}}
{{- $rules = append $rules (dict "to" (list $peer) "ports" (list (dict "protocol" "TCP" "port" (int .port)))) -}}
{{- end -}}
{{- if not $rules -}}
{{- $rules = list (dict "to" (list (dict "podSelector" (dict "matchLabels" (dict "app.kubernetes.io/component" .component)))) "ports" (list (dict "protocol" "TCP" "port" (int .port)))) -}}
{{- end -}}
{{- toYaml $rules -}}
{{- end }}

{{/*
CE-21 agent DNS lockdown, nil-safe: `helm upgrade --reuse-values` from a release that predates the
key carries no security.dnsLockdown, and the lockdown must still default on.
*/}}
{{- define "zelkor-platform.dnsLockdownEnabled" -}}
{{- $dl := (.Values.security | default dict).dnsLockdown | default dict -}}
{{- if hasKey $dl "enabled" -}}{{- ternary "true" "false" (eq (toString $dl.enabled) "true") -}}{{- else -}}true{{- end -}}
{{- end }}

{{- define "zelkor-platform.dnsLockdownWriterDeadline" -}}
{{- (((.Values.security | default dict).dnsLockdown | default dict).writerDeadlineSeconds | default 900) | int -}}
{{- end }}

{{/*
CE-21 second slice: how the platform Aegra gets its hostAliases.
"map"      K8s >= 1.36: the admission policy injects them at pod create.
"lookup"   older clusters: the host map already exists (Helm lookup at upgrade time).
"inactive" lockdown on, but no policy and no map yet (first install): Aegra keeps DNS.
"false"    lockdown off, or security.dnsLockdown.aegra=false.
*/}}
{{- define "zelkor-platform.aegraDnsLockdown" -}}
{{- $dl := (.Values.security | default dict).dnsLockdown | default dict -}}
{{- $aegraOn := ternary true (eq (toString $dl.aegra) "true") (not (hasKey $dl "aegra")) -}}
{{- if or (ne (include "zelkor-platform.dnsLockdownEnabled" .) "true") (not $aegraOn) -}}
false
{{- else if .Capabilities.APIVersions.Has "admissionregistration.k8s.io/v1/MutatingAdmissionPolicy" -}}
map
{{- else if eq (include "zelkor-platform.aegraHostsComplete" .) "true" -}}
lookup
{{- else -}}
inactive
{{- end -}}
{{- end }}

{{/* The live host map as {"data": {...}} (empty under `helm template`). */}}
{{- define "zelkor-platform.agentHostsLookup" -}}
{{- $cm := lookup "v1" "ConfigMap" .Release.Namespace (printf "%s-agent-hosts" (include "zelkor-platform.fullname" .)) -}}
{{- dict "data" (($cm | default dict).data | default dict) | toJson -}}
{{- end }}

{{/* hostAliases from the live host map, one entry per IP (older clusters, platform Aegra). */}}
{{- define "zelkor-platform.agentHostAliases" -}}
{{- $data := (include "zelkor-platform.agentHostsLookup" . | fromJson).data -}}
{{- $byIp := dict -}}
{{- range $host, $ip := $data -}}
{{- $_ := set $byIp $ip (append (get $byIp $ip | default list) $host) -}}
{{- end -}}
{{- range $ip := keys $byIp | sortAlpha }}
- ip: {{ $ip | quote }}
  hostnames:
    {{- range (get $byIp $ip | sortAlpha) }}
    - {{ . | quote }}
    {{- end }}
{{- end -}}
{{- end }}

{{/*
"true" when the live host map already holds every platform name the Aegra pod calls. A map written
by an older revision can lack a Service this revision added (qdrant, in 2.6.0); locking Aegra on it
would cut that name until the next upgrade, so Aegra stays inactive for one more round instead.
*/}}
{{- define "zelkor-platform.aegraHostsComplete" -}}
{{- $data := (include "zelkor-platform.agentHostsLookup" . | fromJson).data -}}
{{- $fn := include "zelkor-platform.fullname" . -}}
{{- $need := list -}}
{{- if and .Values.aiGateway.enabled .Values.aiGateway.inClusterService.enabled -}}{{- $need = append $need (printf "%s-ai-gateway" $fn) -}}{{- end -}}
{{- if eq (include "zelkor-platform.mcpMcprouteEnabled" .) "true" -}}{{- $need = append $need (printf "%s-mcp" $fn) -}}{{- end -}}
{{- if (.Values.postgresql).enabled -}}{{- $need = append $need (printf "%s-postgresql" $fn) -}}{{- end -}}
{{- if (.Values.valkey).enabled -}}{{- $need = append $need (printf "%s-valkey" $fn) -}}{{- end -}}
{{- if (.Values.qdrant).enabled -}}{{- $need = append $need (printf "%s-qdrant" $fn) -}}{{- end -}}
{{- $ok := and $data true -}}
{{- range $need -}}{{- if not (hasKey $data .) -}}{{- $ok = false -}}{{- end -}}{{- end -}}
{{- ternary "true" "false" (and $ok true) -}}
{{- end }}
