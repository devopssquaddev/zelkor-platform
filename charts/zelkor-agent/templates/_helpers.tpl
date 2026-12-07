{{- define "zelkor-agent.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "zelkor-agent.fullname" -}}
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

{{- define "zelkor-agent.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "zelkor-agent.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/component: aegra
zelkor.io/workload-type: agent
{{- end }}

{{- define "zelkor-agent.selectorLabels" -}}
app.kubernetes.io/name: {{ include "zelkor-agent.fullname" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: aegra
{{- end }}

{{- define "zelkor-agent.primaryGraphId" -}}
{{- $ids := .Values.graphIds | default list -}}
{{- if $ids -}}
{{- first $ids -}}
{{- else if .Values.graphId -}}
{{- .Values.graphId -}}
{{- else -}}
{{- fail "graphId or graphIds must be set (the independently released graph id(s))" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.redisPrefix" -}}
{{- $explicit := ((.Values.redis).prefix | default "") | toString | trimSuffix ":" -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else -}}
{{- printf "aegra:%s" (include "zelkor-agent.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.redisChannelPrefix" -}}
{{- $v := ((.Values.redis).channelPrefix | default "") | toString -}}
{{- if $v -}}
{{- $v -}}
{{- else -}}
{{- printf "%s:run:" (include "zelkor-agent.redisPrefix" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.workerQueueKey" -}}
{{- $v := ((.Values.redis).queueKey | default "") | toString -}}
{{- if $v -}}
{{- $v -}}
{{- else -}}
{{- printf "%s:jobs" (include "zelkor-agent.redisPrefix" .) -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.image" -}}
{{- $img := . -}}
{{- if and $img.digest (ne $img.digest "") -}}
{{- printf "%s@%s" $img.repository $img.digest -}}
{{- else -}}
{{- printf "%s:%s" $img.repository ($img.tag | default "1.0.0") -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.logLevel" -}}
{{- $c := .Values.logging | default dict -}}
{{- $c.level | default "INFO" | upper -}}
{{- end }}

{{- define "zelkor-agent.logFormat" -}}
{{- $c := .Values.logging | default dict -}}
{{- $c.format | default "json" | lower -}}
{{- end }}

{{- define "zelkor-agent.platformReleaseName" -}}
{{- ((.Values.platform).releaseName | default "") | toString -}}
{{- end }}

{{- define "zelkor-agent.platformNamespace" -}}
{{- $ns := ((.Values.platform).namespace | default "") | toString | trim -}}
{{- if $ns -}}
{{- $ns -}}
{{- else -}}
{{- .Release.Namespace -}}
{{- end -}}
{{- end }}

{{/*
Datastores this pod talks to: none (stateless sidecar), postgres (stateful sidecar store),
postgres-valkey (Aegra runtime: checkpointer + broker). Pod label zelkor.io/datastores; the
agent's egress policy opens exactly these, and the platform's Aegra egress skips such pods.
*/}}
{{- define "zelkor-agent.datastores" -}}
{{- $rt := (.Values.runtime | default "aegra") | toString | trim | lower -}}
{{- if or ((.Values.sidecar).stateless | default false) (eq $rt "app") -}}none
{{- else if eq $rt "aegra" -}}postgres-valkey
{{- else -}}postgres
{{- end -}}
{{- end }}

{{- define "zelkor-agent.crossNamespace" -}}
{{- if ne (include "zelkor-agent.platformNamespace" .) .Release.Namespace -}}true{{- else -}}false{{- end -}}
{{- end }}

{{- define "zelkor-agent.clusterHost" -}}
{{- $name := .name -}}
{{- $root := .root -}}
{{- $pns := include "zelkor-agent.platformNamespace" $root -}}
{{- if eq $pns $root.Release.Namespace -}}
{{- $name -}}
{{- else -}}
{{- printf "%s.%s.svc.cluster.local" $name $pns -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.openaiBaseUrl" -}}
{{- $explicit := ((.Values.platform).openaiBaseUrl | default "") | toString -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if (include "zelkor-agent.platformReleaseName" .) -}}
{{- $host := include "zelkor-agent.clusterHost" (dict "root" . "name" (printf "%s-ai-gateway" (include "zelkor-agent.platformReleaseName" .))) -}}
{{- printf "http://%s:80/v1" $host -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.mcpUrl" -}}
{{- $explicit := ((.Values.platform).mcpUrl | default "") | toString -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if (include "zelkor-agent.platformReleaseName" .) -}}
{{- $host := include "zelkor-agent.clusterHost" (dict "root" . "name" (printf "%s-mcp" (include "zelkor-agent.platformReleaseName" .))) -}}
{{- printf "http://%s" $host -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.sharedRouteGatewayName" -}}
{{- $sr := .Values.sharedRoute | default dict -}}
{{- $explicit := ($sr.gatewayName | default "") | toString -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if (include "zelkor-agent.platformReleaseName" .) -}}
{{- printf "%s-gateway" (include "zelkor-agent.platformReleaseName" .) -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.langfuseBaseUrl" -}}
{{- $explicit := ((.Values.platform).langfuseBaseUrl | default "") | toString -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if (include "zelkor-agent.platformReleaseName" .) -}}
{{- $host := include "zelkor-agent.clusterHost" (dict "root" . "name" (printf "%s-langfuse" (include "zelkor-agent.platformReleaseName" .))) -}}
{{- printf "http://%s:3000" $host -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.langfuseOtelSecretName" -}}
{{- $release := include "zelkor-agent.platformReleaseName" . -}}
{{- if $release -}}
{{- printf "%s-langfuse-otel" $release -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{/*
OTEL env. Explicit platform.langfuse* wins over envFrom of {release}-langfuse-otel.
*/}}
{{- define "zelkor-agent.langfuseEnv" -}}
{{- $url := include "zelkor-agent.langfuseBaseUrl" . -}}
{{- if $url }}
- name: OTEL_TARGETS
  value: {{ .Values.platform.otelTargets | default "LANGFUSE" | quote }}
- name: LANGFUSE_BASE_URL
  value: {{ $url | quote }}
{{- if .Values.platform.langfusePublicKey }}
- name: LANGFUSE_PUBLIC_KEY
  value: {{ .Values.platform.langfusePublicKey | quote }}
- name: LANGFUSE_SECRET_KEY
  value: {{ .Values.platform.langfuseSecretKey | quote }}
{{- end }}
{{- end }}
{{- end }}

{{- define "zelkor-agent.logEnv" -}}
- name: ZELKOR_LOG_LEVEL
  value: {{ include "zelkor-agent.logLevel" . | quote }}
- name: ZELKOR_LOG_FORMAT
  value: {{ include "zelkor-agent.logFormat" . | quote }}
- name: ZELKOR_LOG_COMPONENT
  value: "zelkor-aegra"
{{- end }}

{{- define "zelkor-agent.aegraDatastoreSecretName" -}}
{{- $rel := include "zelkor-agent.platformReleaseName" . -}}
{{- if $rel -}}
{{- printf "%s-aegra-datastore" $rel -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.tenantJwtConfigMapName" -}}
{{- $rel := include "zelkor-agent.platformReleaseName" . -}}
{{- if $rel -}}
{{- printf "%s-tenant-jwt" $rel -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.validateDatastoreAttach" -}}
{{- $db := ((.Values.platform).databaseUrl | default "") | toString | trim -}}
{{- $vk := ((.Values.platform).valkeyUrl | default "") | toString | trim -}}
{{- $rel := include "zelkor-agent.platformReleaseName" . -}}
{{- if and (not $db) (not $rel) -}}
{{- fail "platform.databaseUrl must be set, or platform.releaseName set to inherit {release}-aegra-datastore" -}}
{{- end -}}
{{- if and (not $vk) (not $rel) -}}
{{- fail "platform.valkeyUrl must be set, or platform.releaseName set to inherit {release}-aegra-datastore" -}}
{{- end -}}
{{- end }}

{{- /* Fail at render instead of a crash-looping pod: the stateless sidecar keeps runs in pod
     memory and wraps a sidecar runtime only; a perimeter platform (contract PROFILE, read in
     this namespace at install time — `helm template` skips it) has no database to attach. */ -}}
{{- define "zelkor-agent.validateRuntimeShape" -}}
{{- $stateless := ((.Values.sidecar).stateless | default false) -}}
{{- $runtime := (.Values.runtime | default "aegra") | toString | lower -}}
{{- if eq $runtime "app" -}}
{{- if $stateless -}}
{{- fail "sidecar.stateless does not apply to runtime: app (an app runs without a sidecar)" -}}
{{- end -}}
{{- $port := int ((.Values.app).port | default 0) -}}
{{- if or (lt $port 1) (gt $port 65535) -}}
{{- fail "runtime: app needs app.port (the port the app serves HTTP on, 1-65535)" -}}
{{- end -}}
{{- if eq ((.Values.image).repository | default "") "ghcr.io/devopssquaddev/zelkor-aegra" -}}
{{- fail "runtime: app needs image.repository (your app image, not zelkor-aegra)" -}}
{{- end -}}
{{- if ((.Values.app).identity).sidecar -}}
{{- if has $port (list 8001 8002) -}}
{{- fail "app.port 8001 and 8002 are the identity sidecar's ports: pick another app.port" -}}
{{- end -}}
{{- if not (include "zelkor-agent.platformReleaseName" .) -}}
{{- fail "app.identity.sidecar needs platform.releaseName (the per-app key lives in {release}-ai-gateway-consumer)" -}}
{{- end -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$" (include "zelkor-agent.appConsumer" .)) -}}
{{- fail (printf "app.identity.consumer %q must be a lower-case DNS label of at most 40 characters (the platform's workspace.models.appConsumers entry)" (include "zelkor-agent.appConsumer" .)) -}}
{{- end -}}
{{- end -}}
{{- if not (include "zelkor-agent.openaiBaseUrl" .) -}}
{{- fail "runtime: app needs platform.releaseName (or platform.openaiBaseUrl) for its AI Gateway URL" -}}
{{- end -}}
{{- else -}}
{{- if and $stateless (eq $runtime "aegra") -}}
{{- fail "sidecar.stateless needs a sidecar runtime (runtime: a2a or opencode): Aegra always needs a database" -}}
{{- end -}}
{{- if and $stateless (or (gt (int (.Values.replicaCount | default 1)) 1) ((.Values.autoscaling).enabled | default false)) -}}
{{- fail "sidecar.stateless keeps runs in pod memory: run one replica (replicaCount: 1, autoscaling off)" -}}
{{- end -}}
{{- $contract := lookup "v1" "ConfigMap" .Release.Namespace "zelkor-platform-contract" -}}
{{- if and (not $stateless) (eq ((($contract).data).PROFILE | default "") "perimeter") -}}
{{- fail "the platform runs profile=perimeter (no database): set sidecar.stateless=true with runtime a2a or opencode (zelkor deploy does this)" -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* H2: the platform appConsumers entry this app's key belongs to (default: the release name). */}}
{{- define "zelkor-agent.validateConsumer" -}}
{{- with .Values.platform.consumer -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$" (toString .)) -}}
{{- fail (printf "platform.consumer %q must be a lower-case DNS label of at most 40 characters (the platform's workspace.models.appConsumers entry)" (toString .)) -}}
{{- end -}}
{{- if not (include "zelkor-agent.platformReleaseName" $) -}}
{{- fail "platform.consumer needs platform.releaseName (the key lives in {release}-ai-gateway-consumer)" -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.appConsumer" -}}
{{- (((.Values.app).identity).consumer | default .Release.Name) | toString | trim -}}
{{- end }}

{{/* H1: probes for runtime: app on app.port. app.healthPath set → HTTP GET; empty → TCP connect. */}}
{{- define "zelkor-agent.appProbes" -}}
{{- $port := int .Values.app.port -}}
{{- $path := (.Values.app.healthPath | default "") | toString | trim -}}
{{- $check := ternary (dict "httpGet" (dict "path" $path "port" $port)) (dict "tcpSocket" (dict "port" $port)) (ne $path "") -}}
startupProbe:
  {{- toYaml (merge (dict "periodSeconds" 5 "timeoutSeconds" 5 "failureThreshold" 24) $check) | nindent 2 }}
livenessProbe:
  {{- toYaml (merge (dict "periodSeconds" 10 "timeoutSeconds" 5 "failureThreshold" 3) $check) | nindent 2 }}
readinessProbe:
  {{- toYaml (merge (dict "periodSeconds" 5 "timeoutSeconds" 3 "failureThreshold" 3) $check) | nindent 2 }}
{{- end }}

{{- define "zelkor-agent.tenantJwksConfigMapName" -}}
{{- $auth := .Values.auth | default dict -}}
{{- $explicit := ($auth.jwksConfigMap | default "") | trim -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else if (include "zelkor-agent.platformReleaseName" .) -}}
{{- printf "%s-tenant-jwks" (include "zelkor-agent.platformReleaseName" .) -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "zelkor-agent.tenantAuthEnv" -}}
{{- $auth := .Values.auth | default dict -}}
{{- $issuer := ($auth.issuer | default "") | trim -}}
{{- if not $issuer -}}
{{- $rel := include "zelkor-agent.platformReleaseName" . | trim -}}
{{- if not $rel -}}
{{- fail "auth.issuer must be set, or platform.releaseName set to inherit {release}-tenant-jwt" -}}
{{- end -}}
{{- else -}}
{{- $audiences := $auth.audiences | default list -}}
{{- $claims := $auth.tenantClaims | default list -}}
{{- if eq (len $claims) 0 -}}
{{- $claims = list "tenant_id" "org_id" "sub" -}}
{{- end -}}
{{- $remote := ($auth.jwksUri | default "") | trim -}}
{{- if eq (len $audiences) 0 -}}
{{- fail "auth.audiences must be a non-empty list" -}}
{{- end -}}
{{- if and (not $remote) (not (include "zelkor-agent.tenantJwksConfigMapName" .)) -}}
{{- fail "auth.jwksUri or auth.jwksConfigMap (or platform.releaseName for default JWKS ConfigMap) is required" -}}
{{- end -}}
{{- if $remote }}
- name: AUTH_JWKS_URI
  value: {{ $remote | quote }}
{{- else }}
- name: AUTH_JWKS_PATH
  value: "/etc/zelkor/tenant-jwks"
{{- end }}
- name: AUTH_JWT_ISSUER
  value: {{ $issuer | quote }}
- name: AUTH_JWT_AUDIENCES
  value: {{ $audiences | toJson | quote }}
- name: AUTH_TENANT_CLAIMS
  value: {{ $claims | toJson | quote }}
- name: TENANT_ORG_MAPPINGS
  value: {{ ($auth.orgMappings | default dict) | toJson | quote }}
{{- end }}
{{- end }}

{{- define "zelkor-agent.tenantAuthVolumeMount" -}}
{{- $auth := .Values.auth | default dict -}}
{{- $remote := ($auth.jwksUri | default "") | trim -}}
{{- if not $remote }}
- name: tenant-jwks
  mountPath: /etc/zelkor/tenant-jwks
  readOnly: true
{{- end }}
{{- end }}

{{- define "zelkor-agent.tenantAuthVolume" -}}
{{- $auth := .Values.auth | default dict -}}
{{- $remote := ($auth.jwksUri | default "") | trim -}}
{{- $cm := include "zelkor-agent.tenantJwksConfigMapName" . | trim -}}
{{- if and (not $remote) $cm }}
- name: tenant-jwks
  configMap:
    name: {{ $cm | quote }}
{{- end }}
{{- end }}

{{/*
Render startup/liveness/readiness probes from chart values.
Usage: {{ include "zelkor-agent.containerProbes" (dict "root" . "values" .Values) | nindent 12 }}
Set a probe to null in values to omit it. Strings inside probes are tpl-evaluated against root.
*/}}
{{- define "zelkor-agent.containerProbes" -}}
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
{{- end }}

{{/*
CE-14 runtime: aegra (in-process, unchanged) | a2a | opencode (behind zelkor-sidecar) |
app (H1: a plain LLM-calling container, no sidecar, no datastores).
*/}}
{{- define "zelkor-agent.runtime" -}}
{{- $rt := (.Values.runtime | default "aegra") | toString | trim | lower -}}
{{- if not (has $rt (list "aegra" "a2a" "opencode" "app")) -}}
{{- fail (printf "runtime must be aegra, a2a, opencode or app (got %q)" $rt) -}}
{{- end -}}
{{- $rt -}}
{{- end }}

{{- define "zelkor-agent.a2aPublicUrl" -}}
{{- $explicit := ((.Values.sidecar).a2a).publicUrl | default "" | toString | trim -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else -}}
{{- $host := ((.Values.sharedRoute).host | default "") | toString | trim -}}
{{- if $host -}}
{{- printf "https://%s/a2a?graph_id=%s" $host (include "zelkor-agent.primaryGraphId" .) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* Hardened container securityContext for the sidecar and non-Aegra runtimes. */}}
{{- define "zelkor-agent.restrictedSecurityContext" -}}
securityContext:
  runAsNonRoot: true
  runAsUser: 1000
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities:
    drop: ["ALL"]
  seccompProfile:
    type: RuntimeDefault
{{- end }}

{{/*
Gateway client id whose key this pod holds; the gateway names it in x-zelkor-caller.
H2 identity sidecar → app-<app.identity.consumer>; platform.consumer → app-<consumer> (its own key,
listed in the platform's workspace.models.appConsumers); else the shared `agents` key.
*/}}
{{- define "zelkor-agent.consumerKeyName" -}}
{{- if and (eq (.Values.runtime | default "aegra") "app") ((.Values.app).identity).sidecar -}}
{{- printf "app-%s" (include "zelkor-agent.appConsumer" .) -}}
{{- else if .Values.platform.consumer -}}
{{- printf "app-%s" (.Values.platform.consumer | toString | trim) -}}
{{- else -}}
agents
{{- end -}}
{{- end }}

{{/* Secret holding that key: platform.consumerSecret (zelkor deploy's per-agent copy in another
     namespace, holding only this agent's key) or the platform's {releaseName}-ai-gateway-consumer. */}}
{{- define "zelkor-agent.consumerSecretName" -}}
{{- .Values.platform.consumerSecret | default (printf "%s-ai-gateway-consumer" (include "zelkor-agent.platformReleaseName" .)) -}}
{{- end }}

{{/*
AI Gateway caller key (the gateway refuses /v1 without it). Explicit platform.consumerKey wins;
else the key named by consumerKeyName, by reference.
*/}}
{{- define "zelkor-agent.consumerKeyEnv" -}}
{{- $rel := include "zelkor-agent.platformReleaseName" .root -}}
- name: {{ .name }}
{{- if .root.Values.platform.consumerKey }}
  value: {{ .root.Values.platform.consumerKey | quote }}
{{- else if $rel }}
  valueFrom:
    secretKeyRef:
      name: {{ include "zelkor-agent.consumerSecretName" .root | quote }}
      key: {{ include "zelkor-agent.consumerKeyName" .root | quote }}
{{- else }}
  value: ""
{{- end }}
{{- end }}

{{- define "zelkor-agent.consumerKeyChecksum" -}}
{{- /* Restarts the agent on its next upgrade after its key was rotated (the platform keeps the
     previous `agents` key valid until then). Empty under `helm template` (no cluster lookup). */ -}}
{{- $rel := include "zelkor-agent.platformReleaseName" . -}}
{{- if .Values.platform.consumerKey -}}
{{- .Values.platform.consumerKey | sha256sum | trunc 16 -}}
{{- else if $rel -}}
{{- $s := lookup "v1" "Secret" .Release.Namespace (include "zelkor-agent.consumerSecretName" .) -}}
{{- if and $s $s.data -}}{{- index $s.data (include "zelkor-agent.consumerKeyName" .) | default "" | sha256sum | trunc 16 -}}{{- end -}}
{{- end -}}
{{- end }}

{{/*
CE-21 lockdown mode for this pod:
"map"      the platform admission policy (K8s >= 1.36) locks it at create: the pod asks with
           dns-lockdown=requested and keeps DNS until the policy flips the label to "on".
"true"     older clusters: `zelkor deploy` supplied platform.hostAliases; the chart locks it.
"inactive" lockdown on, but nothing can fill its hostAliases: DNS stays, marked for `zelkor verify`.
"false"    off.
*/}}
{{- define "zelkor-agent.dnsLockdown" -}}
{{- $on := (((.Values.security).dnsLockdown).enabled) | default false -}}
{{- $aliases := ((.Values.platform).hostAliases) | default list -}}
{{- $map := and (.Capabilities.APIVersions.Has "admissionregistration.k8s.io/v1/MutatingAdmissionPolicy") (include "zelkor-agent.platformReleaseName" .) -}}
{{- if not $on -}}
false
{{- else if $map -}}
map
{{- else if $aliases -}}
true
{{- else -}}
inactive
{{- end -}}
{{- end }}
