---
title: Upgrade the Platform
description: Safely upgrade the Zelkor platform Helm chart to a new version.
type: how-to
sidebar_group: Install
sidebar_order: 80
audience: human
edition: all
---

# Upgrade the Platform

This guide explains how to safely upgrade the Zelkor platform Helm chart to a new version. 

## Best Practices

* **Pin your version:** Always upgrade to a specific chart version. Do not rely on `latest`.
* **Reuse values:** Use `--reuse-values` so you don't lose your existing configuration (like `workspace.tools.extraBackends` or `gateway.hosts`).
* **Check the release notes:** Look for any breaking changes or required CRD updates before upgrading.

## Upgrade Procedure

1. **Update your local Helm repository or git clone:**
   Ensure you have the latest chart version available locally.

   ```bash
   git pull origin main
   ```

2. **Run the upgrade command:**

   ```bash
   helm upgrade zelkor-platform charts/zelkor-platform \
     --namespace zelkor \
     --reuse-values \
     --wait
   ```

   If you maintain your own custom overlay files, pass them again:

   ```bash
   helm upgrade zelkor-platform charts/zelkor-platform \
     --namespace zelkor \
     -f my-platform-overlay.yaml \
     --wait
   ```

## Gateway address

Agents without DNS reach the gateway by its dataplane ClusterIP, written into each pod at creation. An upgrade keeps that IP: the chart reads the live Envoy dataplane Service (Helm `lookup`) and asks Envoy Gateway for the same IP if it recreates the Service.

`lookup` does not run under `helm template`, Argo CD or Flux. There, pin the IP once:

```bash
kubectl -n envoy-gateway-system get svc -l gateway.envoyproxy.io/owning-gateway-namespace=zelkor \
  -o jsonpath='{.items[0].spec.clusterIP}'
```

```yaml
gateway:
  envoyProxy:
    service:
      clusterIP: 10.96.20.30   # the value printed above
```

If the IP changed anyway (a rollback to a release older than 2.5.10, a deleted Service), `zelkor verify --hosts` names the stale pods; restart their Deployments.

## Rolling Back

If an upgrade fails or introduces instability, you can easily roll back to the previous Helm release revision:

```bash
# View deployment history
helm history zelkor-platform --namespace zelkor

# Rollback to the previous revision
helm rollback zelkor-platform --namespace zelkor
```
