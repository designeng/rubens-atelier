{{- define "atelier.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 40 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 40 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "atelier.selector" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "atelier.labels" -}}
{{ include "atelier.selector" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end -}}

{{- define "atelier.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}

{{/* A pod restarts when the settings the chart owns change. */}}
{{- define "atelier.checksum" -}}
checksum/env: {{ include (print $.Template.BasePath "/env.yaml") . | sha256sum }}
{{- end -}}

{{/* The connection Secret comes last, so it wins over the same keys in existingSecret. */}}
{{- define "atelier.envFrom" -}}
- configMapRef:
    name: {{ include "atelier.fullname" . }}
- secretRef:
    name: {{ .Values.existingSecret | default (include "atelier.fullname" .) }}
{{- if include "atelier.hasConnection" . }}
- secretRef:
    name: {{ include "atelier.fullname" . }}-connection
{{- end }}
{{- end -}}

{{- define "atelier.hasConnection" -}}
{{- if or .Values.postgresql.enabled .Values.externalDatabase.url .Values.redis.enabled .Values.externalRedis.url }}true{{ end -}}
{{- end -}}

{{/* No API access for a pod that runs agents, and no *_SERVICE_HOST variables. */}}
{{- define "atelier.podBase" -}}
automountServiceAccountToken: false
enableServiceLinks: false
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{- define "atelier.podSecurity" -}}
runAsNonRoot: true
runAsUser: 1000
runAsGroup: 1000
fsGroup: 1000
fsGroupChangePolicy: OnRootMismatch
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "atelier.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: [ALL]
{{- end -}}

{{- define "atelier.waitForSchema" -}}
- name: wait-for-schema
  image: {{ include "atelier.image" . }}
  imagePullPolicy: {{ .Values.image.pullPolicy }}
  command: [python, -m, app.migrate, --wait]
  envFrom:
    {{- include "atelier.envFrom" . | nindent 4 }}
  securityContext:
    {{- include "atelier.containerSecurity" . | nindent 4 }}
{{- end -}}

{{- define "atelier.validate" -}}
{{- if not .Values.existingSecret }}
{{- $_ := required "Set existingSecret, or secrets.HARNESS_API_TOKEN: without a token the API refuses every request from outside its pod" .Values.secrets.HARNESS_API_TOKEN }}
{{- if not (or .Values.postgresql.enabled .Values.externalDatabase.url .Values.secrets.HARNESS_DATABASE_URL) }}
{{- fail "No database: set externalDatabase.url, or postgresql.enabled=true for a trial" }}
{{- end }}
{{- if not (or .Values.redis.enabled .Values.externalRedis.url .Values.secrets.HARNESS_REDIS_URL) }}
{{- fail "No Redis: set externalRedis.url, or redis.enabled=true for a trial" }}
{{- end }}
{{- end }}
{{- if lt (int .Values.worker.concurrency) (int (.Values.config.HARNESS_MAX_AGENTS | default 4)) }}
{{- fail "worker.concurrency must be at least config.HARNESS_MAX_AGENTS" }}
{{- end }}
{{- if hasKey .Values.config "HARNESS_SANDBOX" }}
{{- fail "Set worker.sandbox.enabled instead of config.HARNESS_SANDBOX" }}
{{- end }}
{{- end -}}
