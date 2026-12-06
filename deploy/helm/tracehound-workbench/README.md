# Tracehound Workbench Helm Chart

Production-ready Kubernetes Helm chart for **Tracehound Workbench** — an Okta-authenticated AI workspace (Projects/Rooms, Nutanix Objects S3 Artifacts, `SKILL.md` Registry, Internal MCP Servers, and Zero-Credential gVisor/Kata Code Execution Sandboxes) designed for 5,000+ employees.

## Architecture & Security Posture

- **Control Plane (`workbench` namespace):**
  - `workbench-api`: Stateless FastAPI BFF, SSE Agent Orchestrator, Tracehound Search/MCP bridge, and `workbench migrate` `initContainer`. Connects to PostgreSQL 16 via PgBouncer transaction pooling (`WORKBENCH_PG_API_DSN`).
  - `workbench-worker`: Async PDF extraction, Pillow thumbnail generation, Qdrant `workbench_room_artifacts` indexing/vector deletion, 60s sandbox reaper, and 30-day soft-delete GC. Connects directly to PostgreSQL (`WORKBENCH_PG_WORKER_DSN`) for session-level `pg_try_advisory_lock`.
  - `workbench-web`: Unprivileged Nginx (`:8080`, UID `101`, `readOnlyRootFilesystem: true`) serving the React SPA with strict CSP and SSE reverse-proxy rules.
- **Untrusted Execution Plane (`workbench-sandboxes` namespace):**
  - Pod Security Admission: `pod-security.kubernetes.io/enforce: restricted`.
  - Kubernetes SIG Apps `agent-sandbox` CRDs (`SandboxTemplate` + `SandboxWarmPool`) scheduled on tainted nodes (`workload=sandbox:NoSchedule`) with `runtimeClassName: gvisor` (or `kata`).
  - Zero-credential boundary: `automountServiceAccountToken: false`, `enableServiceLinks: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: [ALL]`, non-root UID `10001`, zero app secrets in env/volumes, mTLS public client CA only.
  - Default-deny egress `NetworkPolicy` (`egress: []`), ingress strictly from `workbench-api` on TCP `:8088`.
- **Namespace-Scoped RBAC Only:**
  - `rbac-sandbox.yaml` grants a `Role` + `RoleBinding` strictly inside `workbench-sandboxes` to the `api` and `worker` ServiceAccounts. Zero `ClusterRole` or `ClusterRoleBinding` resources are created.

## Prerequisites

1. **Okta Custom Authorization Server**: Shared with Tracehound (`issuer` & `audience`), issuing JWT access tokens with the `groups` claim.
2. **PostgreSQL 16 + PgBouncer**: Dedicated `workbench` database. Expose PgBouncer transaction pool as `WORKBENCH_PG_API_DSN` and direct Postgres as `WORKBENCH_PG_WORKER_DSN`.
3. **Nutanix Objects S3**: Create bucket with CORS (`PUT`, `GET`, `HEAD`, `AllowedOrigin: <WORKBENCH_PUBLIC_ORIGIN>`, `ExposeHeaders: [ETag]`) and a **24-hour lifecycle expiration rule** on prefix `pending/`.
4. **Corporate CA & Sandbox mTLS PKI**:
   - `corp-root-ca` ConfigMap (`ca.crt`) in `workbench`.
   - `workbench-sandbox-client-tls` TLS Secret + `workbench-sandbox-server-ca` ConfigMap in `workbench`.
   - `workbench-sandbox-server-tls` TLS Secret (sandbox server cert/key only) + `workbench-sandbox-client-ca` ConfigMap (`client-ca.crt` public client CA only) in `workbench-sandboxes`.
5. **Dedicated Sandbox Nodes**: Install gVisor (`runsc`) or Kata `RuntimeClass`, label `workload=sandbox`, and taint `workload=sandbox:NoSchedule`.
6. **CRD Fallback**: If cluster policy prevents installing `agent-sandbox` CRDs, set `sandbox.backend: k8s_pod` in values.

## Install / Upgrade

```bash
helm upgrade --install tracehound-workbench deploy/helm/tracehound-workbench \
  --namespace workbench \
  --create-namespace \
  -f deploy/helm/tracehound-workbench/values-production.yaml
```

## Key Rotation (`workbench rekey`)

To rotate AES-256-GCM encryption keys with zero downtime:
1. Add the new key ID to the keyring in your Secret and switch `WORKBENCH_ENCRYPTION_KEY_ID`.
2. Roll out `workbench-api` and `workbench-worker`.
3. Run a one-off batch re-encryption job: `workbench rekey --target-key-id <new_kid>`.
4. Retire the old key once re-encryption completes.
