{{/*
Expand the name of the chart.
*/}}
{{- define "workbench.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "workbench.fullname" -}}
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
{{- define "workbench.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Selector labels.
*/}}
{{- define "workbench.selectorLabels" -}}
app.kubernetes.io/name: {{ include "workbench.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "workbench.labels" -}}
helm.sh/chart: {{ include "workbench.chart" . }}
{{ include "workbench.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: tracehound-workbench
{{- end }}

{{/*
ServiceAccount names per component so ONLY api/worker receive sandbox namespace RBAC.
*/}}
{{- define "workbench.apiServiceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- printf "%s-api" (default (include "workbench.fullname" .) .Values.serviceAccount.name) | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "workbench.workerServiceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- printf "%s-worker" (default (include "workbench.fullname" .) .Values.serviceAccount.name) | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "workbench.webServiceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- printf "%s-web" (default (include "workbench.fullname" .) .Values.serviceAccount.name) | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Resolve active Kubernetes Secret name for Workbench runtime credentials.
*/}}
{{- define "workbench.secretName" -}}
{{- if .Values.externalSecret.enabled }}
{{- default (printf "%s-secrets" (include "workbench.fullname" .)) .Values.externalSecret.targetSecretName }}
{{- else if .Values.secret.create }}
{{- printf "%s-secrets" (include "workbench.fullname" .) }}
{{- else if .Values.existingSecret }}
{{- .Values.existingSecret }}
{{- end }}
{{- end }}

{{/*
Return non-empty string if inline workbench.yaml override is provided.
*/}}
{{- define "workbench.hasConfigOverrides" -}}
{{- if .Values.configFiles.workbenchYaml }}true{{- end }}
{{- end }}

{{/*
Return non-empty string when sandbox backend requires Kubernetes API access.
*/}}
{{- define "workbench.needsK8sSandboxApi" -}}
{{- if and .Values.sandbox.enabled (or (eq .Values.sandbox.backend "k8s_agent_sandbox") (eq .Values.sandbox.backend "k8s_pod")) }}true{{- end }}
{{- end }}

{{/*
Pod-level securityContext for Python control-plane pods (PodSecurity restricted, UID 10001).
*/}}
{{- define "workbench.serverPodSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{/*
Container-level securityContext for Python control-plane containers (PodSecurity restricted).
*/}}
{{- define "workbench.serverContainerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop:
    - ALL
{{- end }}

{{/*
Common envFrom block for Workbench Python containers (api, worker, migrate).
*/}}
{{- define "workbench.serverEnvFrom" -}}
- configMapRef:
    name: {{ include "workbench.fullname" . }}-env
{{- $secretName := include "workbench.secretName" . }}
{{- if $secretName }}
- secretRef:
    name: {{ $secretName }}
{{- end }}
{{- end }}

{{/*
VolumeMounts for the migrate initContainer (omits sandbox mTLS client private key).
*/}}
{{- define "workbench.migrateVolumeMounts" -}}
- name: tmp
  mountPath: /tmp
- name: fastembed-cache
  mountPath: /var/cache/workbench/fastembed
{{- if or .Values.tls.caBundleConfigMap .Values.tls.caBundleSecret }}
- name: ca-bundle
  mountPath: /etc/workbench/certs/ca.crt
  subPath: {{ .Values.tls.caBundleKey | default "ca.crt" }}
  readOnly: true
{{- end }}
{{- if .Values.tls.clientCertSecret }}
- name: client-cert
  mountPath: /etc/workbench/certs/client
  readOnly: true
{{- end }}
{{- if .Values.configFiles.workbenchYaml }}
- name: config-overrides
  mountPath: {{ .Values.configFiles.mountPath | default "/app/config/production" }}/workbench.yaml
  subPath: workbench.yaml
  readOnly: true
{{- end }}
{{- end }}

{{/*
Common volumeMounts for Workbench Python containers (tmp, FastEmbed cache, corp CA, vLLM mTLS, sandbox mTLS, config).
*/}}
{{- define "workbench.serverVolumeMounts" -}}
- name: tmp
  mountPath: /tmp
- name: fastembed-cache
  mountPath: /var/cache/workbench/fastembed
{{- if or .Values.tls.caBundleConfigMap .Values.tls.caBundleSecret }}
- name: ca-bundle
  mountPath: /etc/workbench/certs/ca.crt
  subPath: {{ .Values.tls.caBundleKey | default "ca.crt" }}
  readOnly: true
{{- end }}
{{- if .Values.tls.clientCertSecret }}
- name: client-cert
  mountPath: /etc/workbench/certs/client
  readOnly: true
{{- end }}
{{- if .Values.sandbox.mtls.clientCertSecret }}
- name: sandbox-client-cert
  mountPath: /etc/workbench/sandbox-certs/client
  readOnly: true
{{- end }}
{{- if .Values.sandbox.mtls.serverCaConfigMap }}
- name: sandbox-server-ca
  mountPath: /etc/workbench/sandbox-certs/ca.crt
  subPath: {{ .Values.sandbox.mtls.serverCaKey | default "ca.crt" }}
  readOnly: true
{{- end }}
{{- if .Values.configFiles.workbenchYaml }}
- name: config-overrides
  mountPath: {{ .Values.configFiles.mountPath | default "/app/config/production" }}/workbench.yaml
  subPath: workbench.yaml
  readOnly: true
{{- end }}
{{- end }}

{{/*
Common volumes for Workbench Python pods.
*/}}
{{- define "workbench.serverVolumes" -}}
- name: tmp
  emptyDir: {}
- name: fastembed-cache
  emptyDir: {}
{{- if .Values.tls.caBundleConfigMap }}
- name: ca-bundle
  configMap:
    name: {{ .Values.tls.caBundleConfigMap }}
    defaultMode: 0444
{{- else if .Values.tls.caBundleSecret }}
- name: ca-bundle
  secret:
    secretName: {{ .Values.tls.caBundleSecret }}
    defaultMode: 0444
{{- end }}
{{- if .Values.tls.clientCertSecret }}
- name: client-cert
  secret:
    secretName: {{ .Values.tls.clientCertSecret }}
    defaultMode: 0400
{{- end }}
{{- if .Values.sandbox.mtls.clientCertSecret }}
- name: sandbox-client-cert
  secret:
    secretName: {{ .Values.sandbox.mtls.clientCertSecret }}
    defaultMode: 0400
{{- end }}
{{- if .Values.sandbox.mtls.serverCaConfigMap }}
- name: sandbox-server-ca
  configMap:
    name: {{ .Values.sandbox.mtls.serverCaConfigMap }}
    defaultMode: 0444
{{- end }}
{{- if include "workbench.hasConfigOverrides" . }}
- name: config-overrides
  configMap:
    name: {{ include "workbench.fullname" . }}-config
    defaultMode: 0444
{{- end }}
{{- end }}
