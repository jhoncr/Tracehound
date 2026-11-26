{{/*
Expand the name of the chart.
*/}}
{{- define "tracehound.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "tracehound.fullname" -}}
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
{{- define "tracehound.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Selector labels.
*/}}
{{- define "tracehound.selectorLabels" -}}
app.kubernetes.io/name: {{ include "tracehound.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "tracehound.labels" -}}
helm.sh/chart: {{ include "tracehound.chart" . }}
{{ include "tracehound.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Create the name of the service account to use.
*/}}
{{- define "tracehound.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "tracehound.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Return non-empty string if any inline YAML config overrides are provided.
*/}}
{{- define "tracehound.hasConfigOverrides" -}}
{{- if or .Values.configFiles.appYaml .Values.configFiles.modelsYaml .Values.configFiles.sourcesYaml }}true{{- end }}
{{- end }}

{{/*
Pod-level securityContext for Python server pods (non-root UID 10001).
*/}}
{{- define "tracehound.serverPodSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{/*
Container-level securityContext for Python server containers.
*/}}
{{- define "tracehound.serverContainerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop:
    - ALL
{{- end }}

{{/*
Common envFrom block for Python server containers (api, worker, migrate, mcp).
*/}}
{{- define "tracehound.serverEnvFrom" -}}
- configMapRef:
    name: {{ include "tracehound.fullname" . }}-env
{{- if .Values.existingSecret }}
- secretRef:
    name: {{ .Values.existingSecret }}
{{- end }}
{{- end }}

{{/*
Common volumeMounts for Python server containers (tmp, FastEmbed cache, TLS/mTLS, config overrides).
*/}}
{{- define "tracehound.serverVolumeMounts" -}}
- name: tmp
  mountPath: /tmp
- name: fastembed-cache
  mountPath: /var/cache/tracehound/fastembed
{{- if .Values.tls.caBundleConfigMap }}
- name: ca-bundle
  mountPath: /etc/tracehound/certs/ca.crt
  subPath: {{ .Values.tls.caBundleKey | default "ca.crt" }}
  readOnly: true
{{- end }}
{{- if .Values.tls.clientCertSecret }}
- name: client-cert
  mountPath: /etc/tracehound/certs/client
  readOnly: true
{{- end }}
{{- if .Values.configFiles.appYaml }}
- name: config-overrides
  mountPath: {{ .Values.configFiles.mountPath | default "/app/config/production" }}/app.yaml
  subPath: app.yaml
  readOnly: true
{{- end }}
{{- if .Values.configFiles.modelsYaml }}
- name: config-overrides
  mountPath: {{ .Values.configFiles.mountPath | default "/app/config/production" }}/models.yaml
  subPath: models.yaml
  readOnly: true
{{- end }}
{{- if .Values.configFiles.sourcesYaml }}
- name: config-overrides
  mountPath: {{ .Values.configFiles.mountPath | default "/app/config/production" }}/sources.yaml
  subPath: sources.yaml
  readOnly: true
{{- end }}
{{- end }}

{{/*
Common volumes for Python server pods.
*/}}
{{- define "tracehound.serverVolumes" -}}
- name: tmp
  emptyDir: {}
- name: fastembed-cache
  emptyDir: {}
{{- if .Values.tls.caBundleConfigMap }}
- name: ca-bundle
  configMap:
    name: {{ .Values.tls.caBundleConfigMap }}
    defaultMode: 0444
{{- end }}
{{- if .Values.tls.clientCertSecret }}
- name: client-cert
  secret:
    secretName: {{ .Values.tls.clientCertSecret }}
    defaultMode: 0400
{{- end }}
{{- if include "tracehound.hasConfigOverrides" . }}
- name: config-overrides
  configMap:
    name: {{ include "tracehound.fullname" . }}-config
    defaultMode: 0444
{{- end }}
{{- end }}
