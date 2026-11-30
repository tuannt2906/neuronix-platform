{{- define "wc.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* The subjects that may manage workloads: the chart's own ServiceAccount plus any given ones. */}}
{{- define "wc.subjects" -}}
{{- if .Values.controller.serviceAccount.create }}
- kind: ServiceAccount
  name: {{ .Values.controller.serviceAccount.name }}
  namespace: {{ .Values.namespace.name }}
{{- end }}
{{- range .Values.controller.subjects }}
- {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
