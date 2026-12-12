{{- /*
CE-15a-4: secretless HTTP APIs. Validates workspace.tools.httpApis and stores the normalized list
as JSON in .Values.__httpApis: [{name, host, port, ip, tls, caConfigMap, serverName, idleTimeout,
prefix, credential:{secretRef, header}, consumers, rules:[{name, action, cel}]}]. Rules become first-match SecurityPolicy authorization CEL on the
agent-visible path; no match = Deny.
*/}}
{{- define "zelkor-platform.compile.httpApis" -}}
{{- $root := . -}}
{{- $items := ((.Values.workspace.tools | default dict).httpApis | default list) -}}
{{- $out := list -}}
{{- $seen := list -}}
{{- $methods := list "GET" "HEAD" "POST" "PUT" "DELETE" "CONNECT" "OPTIONS" "TRACE" "PATCH" -}}
{{- if and $items (not .Values.aiGateway.enabled) -}}
{{- fail "workspace.tools.httpApis needs the AI gateway (workspace.models.enabled): callers authenticate with its consumer key" -}}
{{- end -}}
{{- range $idx, $item := $items -}}
{{- $at := printf "workspace.tools.httpApis[%d]" $idx -}}
{{- if not (kindIs "map" $item) -}}{{- fail (printf "%s must be an object" $at) -}}{{- end -}}
{{- range $k, $_ := $item -}}
{{- if not (has $k (list "name" "url" "credential" "rules" "tls" "idleTimeout" "consumers")) -}}
{{- fail (printf "%s: unknown key %q (allowed: name, url, credential, rules, tls, idleTimeout, consumers)" $at $k) -}}
{{- end -}}
{{- end -}}
{{- $name := $item.name | default "" | toString | trim -}}
{{- if not $name -}}{{- fail (printf "%s.name is required" $at) -}}{{- end -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$" $name) -}}
{{- fail (printf "%s.name %q must be a DNS label (lower-case, digits, '-', max 32)" $at $name) -}}
{{- end -}}
{{- if has $name $seen -}}{{- fail (printf "workspace.tools.httpApis: duplicate name %q" $name) -}}{{- end -}}
{{- $seen = append $seen $name -}}
{{- $url := $item.url | default "" | toString | trim -}}
{{- $u := urlParse $url -}}
{{- if or (not (has $u.scheme (list "http" "https"))) (not $u.hostname) -}}
{{- fail (printf "%s.url must be http(s)://host[:port][/prefix], got %q" $at $url) -}}
{{- end -}}
{{- $tls := eq $u.scheme "https" -}}
{{- $port := include "zelkor-platform.urlPort" (dict "url" $url "default" (ternary 443 80 $tls)) | int -}}
{{- /* G1: tls.caConfigMap (ConfigMap with ca.crt in this namespace) replaces the system CAs;
     tls.serverName is the name the certificate is verified against (required for an IP url,
     which BackendTLSPolicy cannot use as a hostname). There is no switch to skip verification. */ -}}
{{- $ipRe := "^([0-9]{1,3}\\.){3}[0-9]{1,3}$|:" -}}
{{- $isIP := regexMatch $ipRe $u.hostname -}}
{{- $tc := $item.tls | default dict -}}
{{- if not (kindIs "map" $tc) -}}{{- fail (printf "%s.tls must be an object" $at) -}}{{- end -}}
{{- range $k, $_ := $tc -}}
{{- if not (has $k (list "caConfigMap" "serverName")) -}}
{{- fail (printf "%s.tls: unknown key %q (allowed: caConfigMap, serverName)" $at $k) -}}
{{- end -}}
{{- end -}}
{{- if and $tc (not $tls) -}}{{- fail (printf "%s.tls applies only to https urls" $at) -}}{{- end -}}
{{- $caCm := $tc.caConfigMap | default "" | toString | trim -}}
{{- $serverName := $tc.serverName | default "" | toString | trim -}}
{{- if and $serverName (or (regexMatch $ipRe $serverName) (not (regexMatch "^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$" $serverName))) -}}
{{- fail (printf "%s.tls.serverName %q must be a DNS name from the server certificate, not an IP" $at $serverName) -}}
{{- end -}}
{{- if and $tls $isIP (not $serverName) -}}
{{- fail (printf "%s: an https url with an IP needs tls.serverName (a DNS name in the server certificate, e.g. kubernetes)" $at) -}}
{{- end -}}
{{- /* G6: no cap on a whole response (watch, logs -f, SSE); only a stream idle this long is cut. */ -}}
{{- $idle := $item.idleTimeout | default "1h" | toString | trim -}}
{{- if not (regexMatch "^[1-9][0-9]{0,4}(s|m|h)$" $idle) -}}
{{- fail (printf "%s.idleTimeout %q must be a positive duration in s, m or h (e.g. 10m, 1h)" $at $idle) -}}
{{- end -}}
{{- $cred := dict -}}
{{- if $item.credential -}}
{{- $c := $item.credential -}}
{{- $ref := $c.secretRef | default "" | toString | trim -}}
{{- if not $ref -}}{{- fail (printf "%s.credential.secretRef is required" $at) -}}{{- end -}}
{{- $cred = dict "secretRef" $ref "header" ($c.header | default "Authorization" | toString | trim) -}}
{{- end -}}
{{- /* R2: callers allowed on this relay (gateway client ids); empty = every platform consumer key. */ -}}
{{- $callers := list "agents" -}}
{{- range ($root.Values.aiGateway.appConsumers | default list) -}}{{- $callers = append $callers (printf "app-%s" .) -}}{{- end -}}
{{- range ($root.Values.aiGateway.developerConsumers | default list) -}}{{- $callers = append $callers (printf "dev-%s" .) -}}{{- end -}}
{{- $consumers := list -}}
{{- if hasKey $item "consumers" -}}
{{- if not (kindIs "slice" $item.consumers) -}}
{{- fail (printf "%s.consumers must be a list of caller ids (agents, app-<name>, dev-<name>)" $at) -}}
{{- end -}}
{{- range $item.consumers -}}
{{- $cid := toString . | trim -}}
{{- if not (has $cid $callers) -}}
{{- fail (printf "%s.consumers: %q is not a configured caller (have: %s)" $at $cid (join ", " $callers)) -}}
{{- end -}}
{{- if has $cid $consumers -}}{{- fail (printf "%s.consumers: duplicate %q" $at $cid) -}}{{- end -}}
{{- $consumers = append $consumers $cid -}}
{{- end -}}
{{- end -}}
{{- $rules := list -}}
{{- $allows := 0 -}}
{{- range $ri, $r := ($item.rules | default list) -}}
{{- $rat := printf "%s.rules[%d]" $at $ri -}}
{{- $action := $r.action | default "" | toString -}}
{{- if not (has $action (list "Allow" "Deny")) -}}{{- fail (printf "%s.action must be Allow or Deny" $rat) -}}{{- end -}}
{{- if eq $action "Allow" -}}{{- $allows = add1 $allows -}}{{- end -}}
{{- $terms := list -}}
{{- if $r.methods -}}
{{- $quoted := list -}}
{{- range $r.methods -}}
{{- if not (has (toString .) $methods) -}}
{{- fail (printf "%s: unknown method %q (upper-case: %s)" $rat (toString .) (join ", " $methods)) -}}
{{- end -}}
{{- $quoted = append $quoted (printf "%q" (toString .)) -}}
{{- end -}}
{{- $terms = append $terms (printf "request.method in [%s]" (join ", " $quoted)) -}}
{{- end -}}
{{- if $r.path -}}
{{- $ptype := "PathPrefix" -}}
{{- $pval := "" -}}
{{- if kindIs "map" $r.path -}}
{{- $ptype = $r.path.type | default "PathPrefix" | toString -}}
{{- $pval = $r.path.value | default "" | toString -}}
{{- else -}}
{{- $pval = toString $r.path -}}
{{- end -}}
{{- if not (has $ptype (list "Exact" "PathPrefix" "RegularExpression")) -}}
{{- fail (printf "%s.path.type must be Exact, PathPrefix or RegularExpression" $rat) -}}
{{- end -}}
{{- if and (ne $ptype "RegularExpression") (not (hasPrefix "/" $pval)) -}}
{{- fail (printf "%s.path %q must start with /" $rat $pval) -}}
{{- end -}}
{{- if eq $ptype "Exact" -}}{{- $terms = append $terms (printf "request.url_path == %q" $pval) -}}
{{- else if eq $ptype "PathPrefix" -}}{{- $terms = append $terms (printf "request.url_path.startsWith(%q)" $pval) -}}
{{- else -}}{{- $terms = append $terms (printf "request.url_path.matches(%q)" $pval) -}}
{{- end -}}
{{- end -}}
{{- $rules = append $rules (dict "name" (printf "%s-%d" $name $ri) "action" $action "cel" (ternary (join " && " $terms) "true" (gt (len $terms) 0))) -}}
{{- end -}}
{{- if eq $allows 0 -}}
{{- fail (printf "%s.rules needs at least one Allow rule (no match = 403)" $at) -}}
{{- end -}}
{{- $out = append $out (dict "name" $name "host" $u.hostname "port" $port "ip" $isIP "tls" $tls
      "caConfigMap" $caCm "serverName" ($serverName | default $u.hostname) "idleTimeout" $idle
      "prefix" ($u.path | default "" | trimSuffix "/") "credential" $cred "consumers" $consumers "rules" $rules) -}}
{{- end -}}
{{- $_ := set $root.Values "__httpApis" ($out | toJson) -}}
{{- end -}}
