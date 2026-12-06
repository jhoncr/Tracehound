# AI Workbench (`ai-workbench`) — Independent Kubernetes Helm Chart

This Helm chart deploys **AI Workbench (Local-First Fast-GTM Edition)** as a single, stateless HTTPS gateway and SPA service for up to 5,000+ employees.

- **Zero databases** (no PostgreSQL, no PgBouncer)
- **Zero object storage** (no S3 / MinIO / Nutanix Objects)
- **Zero vector databases** (no Qdrant)
- **Zero background worker pods** and **zero Okta BFF**
- **Zero dependency on Tracehound's Helm chart** (Tracehound or any other search backend is configured purely as an external HTTP/HTTPS URL + egress CIDR)

## Prerequisites

1. Kubernetes 1.26+ with an Ingress controller (default: `ingress-nginx`) and a NetworkPolicy-capable CNI (Calico, Cilium, etc.).
2. A corporate HTTPS TLS secret (e.g., `workbench-tls`) for your Workbench hostname (`https://workbench.corp.internal`).
   - **HTTPS is mandatory** for non-localhost access so browsers enable Secure Context APIs (`OPFS`, `crypto.subtle`, Clipboard, Web Locks, `storage.persist()`).
   - Your external search backend (such as Tracehound on `http://<vpn-ip>:8000`) can stay on plain HTTP over the VPN — `workbench-gateway` proxies it server-side.
3. Optional: a ConfigMap containing your internal corporate root CA PEM (`corp-root-ca`, key `ca.crt`) if your on-prem LLM gateway or internal MCP servers use private PKI certificates.

## Quick Install (Production 5,000-User Profile)

```bash
# 1. Create namespace, corporate root CA ConfigMap, and Ingress TLS secret
kubectl create namespace ai-workbench
kubectl -n ai-workbench create configmap corp-root-ca --from-file=ca.crt=./corp-root-ca.pem
kubectl -n ai-workbench create secret tls workbench-tls --cert=./workbench.crt --key=./workbench.key

# 2. Customize values-production.yaml (search/LLM/MCP CIDRs, image tag, catalog) and deploy
helm upgrade --install ai-workbench ./workbench/deploy/helm/ai-workbench \
  --namespace ai-workbench \
  -f ./workbench/deploy/helm/ai-workbench/values.yaml \
  -f ./workbench/deploy/helm/ai-workbench/values-production.yaml
```

## Key Configuration Highlights

| Parameter | Default (`values.yaml`) | Production (`values-production.yaml`) | Purpose |
|---|---|---|---|
| `resources.requests` | `256Mi` / `250m` | `256Mi` / `250m` | Guaranteed memory/CPU per stateless pod |
| `resources.limits` | `512Mi` / `1000m` | `512Mi` / `1000m` | Bounded container memory/CPU |
| `autoscaling.minReplicas` → `maxReplicas` | `2` → `8` | `2` → `8` | Horizontal scaling on CPU/Memory |
| `podDisruptionBudget.minAvailable` | `1` | `1` | High availability during node drains |
| `terminationGracePeriodSeconds` | `60` | `60` | Graceful SSE stream draining |
| `preStopSleepSeconds` | `5` | `5` | Endpoint removal grace before uvicorn shutdown |
| `tls.caBundleConfigMap` | `""` | `"corp-root-ca"` | Mounts CA at `/etc/workbench/certs/ca.crt` (`WORKBENCH_CA_BUNDLE_PATH` + `SSL_CERT_FILE`) |
| `networkPolicy.enabled` | `true` | `true` | Strict egress to CoreDNS, Search CIDR, LLM CIDR, and MCP CIDR (443) only |
| `metrics.serviceMonitor.enabled` | `false` | `true` | Prometheus Operator scraping on `/metrics` |

## Disabling Enterprise Search (`search.provider: none`)

If you want to roll out AI Workbench without any enterprise search backend (or during a search platform migration), set:

```yaml
gateway:
  search:
    provider: "none"
networkPolicy:
  egress:
    search:
      enabled: false
```

The Search tab and enterprise search agent tools hide gracefully while local Rooms, PDFs, Skills, MCPs, and Pyodide Python execution remain fully functional.

## Security Defaults Enforced by Every Render

- `readOnlyRootFilesystem: true`, `runAsNonRoot: true` (`UID/GID 10001`), `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile.type: RuntimeDefault`.
- `automountServiceAccountToken: false`, `enableServiceLinks: false`, `hostNetwork/PID/IPC: false`, and zero `ClusterRole` / `ClusterRoleBinding`.
- NGINX Ingress disables proxy buffering (`proxy-buffering: "off"`), sets `proxy-read-timeout: "300"` for long vLLM/reasoning SSE streams, and caps request bodies at `25m`.
- `NetworkPolicy` drops all outbound traffic except CoreDNS (53 UDP/TCP), your explicitly configured Search CIDR/port, LLM CIDR/port, and allowlisted internal MCP CIDRs on port 443.
