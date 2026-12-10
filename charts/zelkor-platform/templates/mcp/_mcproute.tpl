{{/*
MCPRoute helpers: native/extra backend refs, compile extras for Langfuse seed.
CE does not emit Envoy egress NetworkPolicies from extra FQDN CIDRs.
*/}}
{{- define "zelkor-platform.mcpReservedBackendNames" -}}
postgres,qdrant,sandbox,aigateway,nemo,aegra,langfuse,object
{{- end }}

{{- define "zelkor-platform.mcpMcprouteEnabled" -}}
{{- if and .Values.mcp.enabled (or .Values.gateway.enabled ((.Values.gateway.parentRef).name | default "")) -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.mcpNativeBackends" -}}
{{- $fn := include "zelkor-platform.fullname" . -}}
{{- $ns := .Release.Namespace -}}
{{- $list := list -}}
{{- if (.Values.mcp.postgresMCP).enabled -}}
{{- $list = append $list (dict "name" "postgres" "hostname" (printf "%s-mcp-postgres.%s.svc.cluster.local" $fn $ns)) -}}
{{- end -}}
{{- if (.Values.mcp.qdrantMCP).enabled -}}
{{- $list = append $list (dict "name" "qdrant" "hostname" (printf "%s-mcp-qdrant.%s.svc.cluster.local" $fn $ns)) -}}
{{- end -}}
{{- if (.Values.mcp.sandboxMCP).enabled -}}
{{- $list = append $list (dict "name" "sandbox" "hostname" (printf "%s-mcp-sandbox.%s.svc.cluster.local" $fn $ns)) -}}
{{- end -}}
{{- if (.Values.mcp.aigatewayMCP).enabled -}}
{{- $list = append $list (dict "name" "aigateway" "hostname" (printf "%s-mcp-aigateway.%s.svc.cluster.local" $fn $ns)) -}}
{{- end -}}
{{- if (.Values.mcp.objectMCP).enabled -}}
{{- $list = append $list (dict "name" "object" "hostname" (printf "%s-mcp-object.%s.svc.cluster.local" $fn $ns)) -}}
{{- end -}}
{{- $list | toJson -}}
{{- end }}

{{- define "zelkor-platform.compile.mcpExtraBackends" -}}
{{- $root := . -}}
{{- $items := (.Values.mcp.extraBackends | default list) -}}
{{- $reserved := splitList "," (include "zelkor-platform.mcpReservedBackendNames" .) -}}
{{- $seed := list -}}
{{- range $idx, $item := $items -}}
{{- if not (kindIs "map" $item) -}}
{{- fail (printf "workspace.tools.extraBackends[%d] must be an object" $idx) -}}
{{- end -}}
{{- $allowed := list "name" "service" "fqdn" "path" "apiKey" "tls" "toolSelector" "forwardHeaders" "egress" -}}
{{- range $k, $_ := $item -}}
{{- if not (has $k $allowed) -}}
{{- fail (printf "workspace.tools.extraBackends[%d]: unknown key %q (allowed: %s)" $idx $k (join ", " $allowed)) -}}
{{- end -}}
{{- end -}}
{{- $name := ($item.name | default "" | trim) -}}
{{- if not $name -}}{{- fail (printf "workspace.tools.extraBackends[%d].name is required" $idx) -}}{{- end -}}
{{- if has $name $reserved -}}{{- fail (printf "workspace.tools.extraBackends[%d].name %q is reserved" $idx $name) -}}{{- end -}}
{{- $svc := $item.service | default dict -}}
{{- $fqdn := $item.fqdn | default dict -}}
{{- $svcPort := $svc.port | default 0 | int -}}
{{- $fqdnPort := $fqdn.port | default 0 | int -}}
{{- $hasSvc := and ($svc.name | default "") (ne $svcPort 0) -}}
{{- $hasFqdn := and ($fqdn.hostname | default "") (ne $fqdnPort 0) -}}
{{- if and $hasSvc $hasFqdn -}}{{- fail (printf "workspace.tools.extraBackends[%d]: set exactly one of service or fqdn" $idx) -}}{{- end -}}
{{- if not (or $hasSvc $hasFqdn) -}}{{- fail (printf "workspace.tools.extraBackends[%d]: service or fqdn is required" $idx) -}}{{- end -}}
{{- if and $hasSvc (ne (toString $svc.name) $name) -}}
{{- fail (printf "workspace.tools.extraBackends[%d]: service.name %q must equal name %q (the gateway routes to the Service named after the backend, in the release namespace)" $idx (toString $svc.name) $name) -}}
{{- end -}}
{{- range $fh := $item.forwardHeaders | default list -}}
{{- $hn := $fh -}}
{{- if kindIs "map" $fh -}}{{- $hn = $fh.name | default "" -}}{{- end -}}
{{- if eq (lower (trim (toString $hn))) "authorization" -}}
{{- fail (printf "workspace.tools.extraBackends[%d]: forwardHeaders must not include Authorization" $idx) -}}
{{- end -}}
{{- end -}}
{{- $seed = append $seed (dict "name" $name "path" ($item.path | default "/mcp")) -}}
{{- end -}}
{{- $_ := set $root.Values "__mcpExtraBackendSeedJson" ($seed | toJson) -}}
{{- end -}}

{{- define "zelkor-platform.objectStoreInCluster" -}}
{{- $obj := (.Values.mcp.objectMCP | default dict) -}}
{{- $endpoint := (($obj.s3).endpoint | default "") -}}
{{- $host := printf "%s-seaweedfs" (include "zelkor-platform.fullname" .) -}}
{{- $epHost := $endpoint | trimPrefix "http://" | trimPrefix "https://" -}}
{{- $epHost = splitList "/" $epHost | first -}}
{{- $epHost = splitList ":" $epHost | first -}}
{{- if and $obj.enabled (or (contains $host $endpoint) (and (not (contains "." $epHost)) (hasSuffix "-seaweedfs" $epHost))) -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.seaweedfsRender" -}}
{{- $inCluster := eq (include "zelkor-platform.objectStoreInCluster" .) "true" -}}
{{- if and .Values.seaweedfs.enabled (or .Values.langfuse.enabled $inCluster) -}}
true
{{- else -}}
false
{{- end -}}
{{- end }}

{{- define "zelkor-platform.compile.objectMCP" -}}
{{- $obj := (.Values.mcp.objectMCP | default dict) -}}
{{- if $obj.enabled -}}
{{- $s3 := $obj.s3 | default dict -}}
{{- $endpoint := $s3.endpoint | default "" | trim -}}
{{- $bucket := $s3.bucket | default "" | trim -}}
{{- if not $endpoint -}}{{- fail "workspace.tools.objectMCP.s3.endpoint is required when objectMCP.enabled" -}}{{- end -}}
{{- if not $bucket -}}{{- fail "workspace.tools.objectMCP.s3.bucket is required when objectMCP.enabled" -}}{{- end -}}
{{- if not (regexMatch "^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$" $bucket) -}}
{{- fail "workspace.tools.objectMCP.s3.bucket must be a DNS-style S3 bucket name" -}}
{{- end -}}
{{- $auth := $s3.auth | default dict -}}
{{- $ref := $auth.secretRef | default "" | trim -}}
{{- $ak := $auth.accessKey | default "" | trim -}}
{{- $sk := $auth.secretKey | default "" | trim -}}
{{- if and $ref (or $ak $sk) -}}
{{- fail "workspace.tools.objectMCP.s3.auth: set secretRef or accessKey and secretKey, not both" -}}
{{- end -}}
{{- if and (not $ref) (or (not $ak) (not $sk)) -}}
{{- fail "workspace.tools.objectMCP.s3.auth.accessKey and secretKey are required when secretRef is empty" -}}
{{- end -}}
{{- $inCluster := eq (include "zelkor-platform.objectStoreInCluster" .) "true" -}}
{{- if $inCluster -}}
{{- if not .Values.seaweedfs.enabled -}}
{{- fail "seaweedfs.enabled must be true when objectMCP.s3.endpoint points at in-cluster SeaweedFS" -}}
{{- end -}}
{{- $ident := .Values.seaweedfs.objectIdentity | default dict -}}
{{- if or (not ($ident.accessKey | default "" | trim)) (not ($ident.secretKey | default "" | trim)) -}}
{{- fail "seaweedfs.objectIdentity.accessKey and secretKey are required when objectMCP uses in-cluster SeaweedFS" -}}
{{- end -}}
{{- if and (not $ref) (or (ne $ak ($ident.accessKey | trim)) (ne $sk ($ident.secretKey | trim))) -}}
{{- fail "workspace.tools.objectMCP.s3.auth must match seaweedfs.objectIdentity when using in-cluster SeaweedFS" -}}
{{- end -}}
{{- end -}}
{{- if and (not $inCluster) .Values.security.networkPolicies.enabled (eq (len ($s3.egressCIDRs | default list)) 0) -}}
{{- fail "workspace.tools.objectMCP.s3.egressCIDRs is required for an external S3 endpoint when security.networkPolicies.enabled" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "zelkor-platform.tenantJwtValidate" -}}
{{- $jwt := ((.Values.platform.tenants).jwt | default dict) -}}
{{- $issuer := $jwt.issuer | default "" | trim -}}
{{- $audiences := $jwt.audiences | default list -}}
{{- $ls := ($jwt.localSigning | default dict) -}}
{{- $sources := 0 -}}
{{- $rawJwks := $jwt.jwks | default "" -}}
{{- $inlineJwks := false -}}
{{- if kindIs "string" $rawJwks -}}
{{- if $rawJwks | trim -}}{{- $inlineJwks = true -}}{{- end -}}
{{- else if $rawJwks -}}{{- $inlineJwks = true -}}{{- end -}}
{{- if and $inlineJwks (not $ls.enabled) -}}{{- $sources = add $sources 1 -}}{{- end -}}
{{- if $jwt.jwksConfigMap | default "" | trim -}}{{- $sources = add $sources 1 -}}{{- end -}}
{{- if $jwt.remoteJwksUri | default "" | trim -}}{{- $sources = add $sources 1 -}}{{- end -}}
{{- if $ls.enabled -}}{{- $sources = add $sources 1 -}}{{- end -}}
{{- if or (not $issuer) (eq (len $audiences) 0) (eq $sources 0) -}}
{{- fail "platform.tenants.jwt requires issuer, non-empty audiences, and one JWKS source (jwks, jwksConfigMap, remoteJwksUri, or localSigning.enabled)" -}}
{{- end -}}
{{- if gt $sources 1 -}}
{{- fail "platform.tenants.jwt: only one JWKS source may be set" -}}
{{- end -}}
{{- if and ($jwt.remoteJwksUri | default "" | trim) .Values.security.networkPolicies.enabled (eq (len ($jwt.jwksEgressCIDRs | default list)) 0) -}}
{{- fail "platform.tenants.jwt.remoteJwksUri requires jwksEgressCIDRs when security.networkPolicies.enabled" -}}
{{- end -}}
{{- $lfTools := ((.Values.langfuse | default dict).surfaces | default dict).tools | default dict -}}
{{- if and ($ls.enabled) (not ($ls.seedTenant | default "" | trim)) ($lfTools.seedFromMcp | default false) -}}
{{- fail "platform.tenants.jwt.localSigning.seedTenant is required when langfuse surfaces seed MCP tools" -}}
{{- end -}}
{{- end -}}

{{- define "zelkor-platform.mcpRouteValidate" -}}
{{- if not (eq (include "zelkor-platform.mcpMcprouteEnabled" .) "true") -}}
{{- if .Values.mcp.enabled -}}
{{- fail "mcp.enabled requires gateway.enabled or gateway.parentRef.name for MCPRoute" -}}
{{- end -}}
{{- else -}}
{{- include "zelkor-platform.tenantJwtValidate" . -}}
{{- $pr := (.Values.gateway.parentRef | default dict) -}}
{{- $ownsGw := or .Values.gateway.enabled (eq (include "zelkor-platform.envoyProxyEmit" . | trim) "true") -}}
{{- if and (not $ownsGw) ($pr.name | default "") (not (.Values.mcp.mcproute.sharedGatewayAck | default false)) -}}
{{- fail "shared Gateway topology requires gateway.mcproute.sharedGatewayAck: true" -}}
{{- end -}}
{{- $target := include "zelkor-platform.envoyDataplaneHost" . | trim -}}
{{- if and (not $target) (not (.Values.security.mcp.acceptUnprotectedBackends | default false)) -}}
{{- fail "aiGateway.inClusterService.targetHost must be set when the chart does not emit EnvoyProxy (or set security.mcp.acceptUnprotectedBackends for lab overlays)" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- /*
CE-9 tool policy. workspace.tools.policy.deny entries are agent-visible names:
"<backend>__<tool>", "<backend>__<prefix>*" or "<backend>__*". Returns JSON
{"exact": [{backend, tool}], "prefixes": [{backend, prefix}], "all": [backend]}.
*/}}
{{- define "zelkor-platform.mcpToolPolicy" -}}
{{- $policy := (.Values.mcp.policy | default dict) -}}
{{- $exact := list -}}
{{- $prefixes := list -}}
{{- $all := list -}}
{{- range $idx, $raw := ($policy.deny | default list) -}}
{{- $entry := toString $raw | trim -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]*[a-z0-9])?__([A-Za-z0-9_.-]+\\*?|\\*)$" $entry) -}}
{{- fail (printf "workspace.tools.policy.deny[%d] %q must be \"<backend>__<tool>\", \"<backend>__<prefix>*\" or \"<backend>__*\"" $idx $entry) -}}
{{- end -}}
{{- $parts := splitn "__" 2 $entry -}}
{{- $backend := $parts._0 -}}
{{- $tool := $parts._1 -}}
{{- if eq $tool "*" -}}
{{- $all = append $all $backend -}}
{{- else if hasSuffix "*" $tool -}}
{{- $prefixes = append $prefixes (dict "backend" $backend "prefix" (trimSuffix "*" $tool)) -}}
{{- else -}}
{{- $exact = append $exact (dict "backend" $backend "tool" $tool) -}}
{{- end -}}
{{- end -}}
{{- dict "exact" $exact "prefixes" $prefixes "all" $all | toJson -}}
{{- end }}

{{- /* Bare deny patterns for one native backend (MCP_DENY_TOOLS). Pass dict "root" . "backend" "<name>". */}}
{{- define "zelkor-platform.mcpDenyToolsEnv" -}}
{{- $p := include "zelkor-platform.mcpToolPolicy" .root | fromJson -}}
{{- $out := list -}}
{{- range $p.all }}{{- if eq . $.backend }}{{- $out = append $out "*" -}}{{- end }}{{- end -}}
{{- range $p.exact }}{{- if eq .backend $.backend }}{{- $out = append $out .tool -}}{{- end }}{{- end -}}
{{- range $p.prefixes }}{{- if eq .backend $.backend }}{{- $out = append $out (printf "%s*" .prefix) -}}{{- end }}{{- end -}}
{{- join "," $out -}}
{{- end }}

{{- /* MCP_RATE_LIMIT_PER_MINUTE: 0 when disabled. */}}
{{- define "zelkor-platform.mcpRateLimitEnv" -}}
{{- $rl := ((.Values.mcp.policy | default dict).rateLimit | default dict) -}}
{{- $on := ternary $rl.enabled true (hasKey $rl "enabled") -}}
{{- if $on -}}
{{- $n := (hasKey $rl "callsPerMinute") | ternary ($rl.callsPerMinute | int) 60 -}}
{{- if lt $n 1 -}}
{{- fail "workspace.tools.policy.rateLimit.callsPerMinute must be >= 1 when rateLimit.enabled is true" -}}
{{- end -}}
{{- $n -}}
{{- else -}}
0
{{- end -}}
{{- end }}

{{- /* Shared env for every native MCP Deployment. Pass dict "root" . "backend" "<name>". */}}
{{- define "zelkor-platform.mcpPolicyEnv" -}}
- name: MCP_DENY_TOOLS
  value: {{ include "zelkor-platform.mcpDenyToolsEnv" . | quote }}
- name: MCP_RATE_LIMIT_PER_MINUTE
  value: {{ include "zelkor-platform.mcpRateLimitEnv" .root | quote }}
{{- end }}

{{- /*
G5 socket workspace.tools.interpose {service, port, backends}: the listed backends ("*" = all)
are routed through an MCP proxy Service in the release namespace at /mcp/<backend> (approval
gate, firewall, DLP, audit). Returns JSON {} when off, else {service, port, host, backends}.
The proxy reaches the real backends from MCP_BACKEND_UPSTREAMS (contract).
*/}}
{{- define "zelkor-platform.mcpInterpose" -}}
{{- $ip := (.Values.mcp.interpose | default dict) -}}
{{- $svc := ($ip.service | default "" | toString | trim) -}}
{{- if not $svc -}}
{{- dict | toJson -}}
{{- else -}}
{{- $known := list -}}
{{- range (include "zelkor-platform.mcpNativeBackends" . | fromJsonArray) }}{{- $known = append $known .name -}}{{- end -}}
{{- range (.Values.mcp.extraBackends | default list) }}{{- $known = append $known .name -}}{{- end -}}
{{- $want := $ip.backends | default list -}}
{{- $names := list -}}
{{- if has "*" $want -}}{{- $names = $known -}}{{- else -}}{{- $names = $want -}}{{- end -}}
{{- dict "service" $svc "port" (int $ip.port) "host" (printf "%s.%s.svc.cluster.local" $svc .Release.Namespace) "backends" $names | toJson -}}
{{- end -}}
{{- end }}

{{- define "zelkor-platform.compile.mcpInterpose" -}}
{{- $ip := (.Values.mcp.interpose | default dict) -}}
{{- if not (kindIs "map" $ip) -}}{{- fail "workspace.tools.interpose must be an object" -}}{{- end -}}
{{- range $k, $_ := $ip -}}
{{- if not (has $k (list "service" "port" "backends")) -}}
{{- fail (printf "workspace.tools.interpose: unknown key %q (allowed: service, port, backends)" $k) -}}
{{- end -}}
{{- end -}}
{{- $svc := ($ip.service | default "" | toString | trim) -}}
{{- $want := $ip.backends | default list -}}
{{- if $svc -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$" $svc) -}}
{{- fail (printf "workspace.tools.interpose.service %q must be a Service name (DNS label) in the release namespace" $svc) -}}
{{- end -}}
{{- $port := int ($ip.port | default 0) -}}
{{- if or (lt $port 1) (gt $port 65535) -}}{{- fail "workspace.tools.interpose.port is required (1-65535) when service is set" -}}{{- end -}}
{{- if eq (len $want) 0 -}}{{- fail "workspace.tools.interpose.backends must list at least one backend (or \"*\") when service is set" -}}{{- end -}}
{{- $natives := list -}}
{{- range (include "zelkor-platform.mcpNativeBackends" . | fromJsonArray) }}{{- $natives = append $natives .name -}}{{- end -}}
{{- $known := $natives -}}
{{- range (.Values.mcp.extraBackends | default list) }}{{- $known = append $known .name -}}{{- end -}}
{{- if and (has "*" $want) (gt (len $want) 1) -}}{{- fail "workspace.tools.interpose.backends: \"*\" must be the only entry" -}}{{- end -}}
{{- range $i, $b := $want -}}
{{- if and (ne (toString $b) "*") (not (has (toString $b) $known)) -}}
{{- fail (printf "workspace.tools.interpose.backends[%d] %q is not an enabled native or extra backend" $i (toString $b)) -}}
{{- end -}}
{{- end -}}
{{- $refKind := ((.Values.mcp.mcproute | default dict).nativeRefKind | default "Backend") | trim -}}
{{- if eq $refKind "Service" -}}
{{- range $want -}}
{{- if or (eq (toString .) "*") (has (toString .) $natives) -}}
{{- fail "workspace.tools.interpose: native backends need gateway.mcproute.nativeRefKind Backend" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else if gt (len $want) 0 -}}
{{- fail "workspace.tools.interpose.backends needs interpose.service" -}}
{{- end -}}
{{- end -}}

{{- /*
Contract MCP_BACKEND_UPSTREAMS for the interpose proxy: the real address of each interposed
backend and where its credential lives (never the credential itself). JSON list.
*/}}
{{- define "zelkor-platform.mcpBackendUpstreams" -}}
{{- $ip := include "zelkor-platform.mcpInterpose" . | fromJson -}}
{{- $out := list -}}
{{- if $ip.service -}}
{{- $ns := .Release.Namespace -}}
{{- $fn := include "zelkor-platform.fullname" . -}}
{{- range (include "zelkor-platform.mcpNativeBackends" . | fromJsonArray) -}}
{{- if has .name $ip.backends -}}
{{- $out = append $out (dict "name" .name "url" (printf "http://%s:8080/mcp" .hostname) "forwardHeaders" (list "Authorization" "traceparent" "tracestate")) -}}
{{- end -}}
{{- end -}}
{{- range (.Values.mcp.extraBackends | default list) -}}
{{- if has .name $ip.backends -}}
{{- $svc := .service | default dict -}}
{{- $fqdn := .fqdn | default dict -}}
{{- $path := .path | default "/mcp" -}}
{{- $u := dict "name" .name -}}
{{- if $svc.name -}}
{{- $_ := set $u "url" (printf "http://%s.%s.svc.cluster.local:%v%s" $svc.name $ns ($svc.port | default 8080) $path) -}}
{{- else -}}
{{- $_ := set $u "url" (printf "https://%s:%v%s" $fqdn.hostname ($fqdn.port | default 443) $path) -}}
{{- if (.tls).caSecretRef -}}{{- $_ := set $u "caSecretRef" .tls.caSecretRef -}}{{- end -}}
{{- end -}}
{{- if (.apiKey).secretRef -}}
{{- $hdr := .apiKey.header | default "Authorization" -}}
{{- /* Same as the gateway's own injection: Authorization gets "Bearer ", other headers the raw key. */ -}}
{{- $_ := set $u "credential" (dict "secretRef" .apiKey.secretRef.name "key" "apiKey" "header" $hdr "prefix" (ternary "Bearer " "" (eq (lower $hdr) "authorization"))) -}}
{{- end -}}
{{- $fh := list -}}
{{- range (.forwardHeaders | default list) }}{{- if kindIs "map" . }}{{- $fh = append $fh .name -}}{{- else }}{{- $fh = append $fh (toString .) -}}{{- end }}{{- end -}}
{{- if $fh -}}{{- $_ := set $u "forwardHeaders" $fh -}}{{- end -}}
{{- $out = append $out $u -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}
