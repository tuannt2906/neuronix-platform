{{- define "neuronix.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "neuronix.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "neuronix.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "neuronix.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* selector labels for one role: include "neuronix.selector" (dict "ctx" . "role" "api") */}}
{{- define "neuronix.selector" -}}
app.kubernetes.io/name: {{ include "neuronix.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .role }}
{{- end -}}

{{- define "neuronix.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}

{{- define "neuronix.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "neuronix.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* Environment shared by every role: secret references and the settings file. */}}
{{- define "neuronix.env" -}}
- name: NEURONIX_CONFIG_FILE
  value: /etc/neuronix/settings.yaml
- name: NEURONIX_DATABASE_URL
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.existingSecret }}, key: {{ .Values.secrets.keys.databaseUrl }} } }
- name: NEURONIX_REDIS_URL
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.existingSecret }}, key: {{ .Values.secrets.keys.redisUrl }} } }
- name: NEURONIX_API_KEY_PEPPER
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.existingSecret }}, key: {{ .Values.secrets.keys.apiKeyPepper }} } }
- name: S3_ACCESS_KEY
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.existingSecret }}, key: {{ .Values.secrets.keys.s3AccessKey }} } }
- name: S3_SECRET_KEY
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.existingSecret }}, key: {{ .Values.secrets.keys.s3SecretKey }} } }
{{- if .Values.secrets.hubTokenKey }}
- name: HF_TOKEN
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.existingSecret }}, key: {{ .Values.secrets.hubTokenKey }} } }
{{- end }}
{{- if .Values.secrets.mlflowTokenKey }}
- name: MLFLOW_TOKEN
  valueFrom: { secretKeyRef: { name: {{ .Values.secrets.existingSecret }}, key: {{ .Values.secrets.mlflowTokenKey }} } }
{{- end }}
{{- end -}}

{{/* Volumes and mounts for the settings file, cluster profiles and a writable /tmp. */}}
{{- define "neuronix.volumes" -}}
- name: settings
  configMap: { name: {{ include "neuronix.fullname" . }}-settings }
- name: profiles
  configMap: { name: {{ include "neuronix.fullname" . }}-profiles }
- name: tmp
  emptyDir: {}
{{- end -}}

{{/* Cluster credentials (kubeconfigs, upstream tokens): the worker and the gateway read them. */}}
{{- define "neuronix.credentialMounts" -}}
{{- range .Values.clusters.credentials }}
- name: cluster-{{ .profile }}
  mountPath: /etc/neuronix/clusters/{{ .profile }}
  readOnly: true
{{- end }}
{{- end -}}

{{- define "neuronix.credentialVolumes" -}}
{{- range .Values.clusters.credentials }}
- name: cluster-{{ .profile }}
  secret:
    secretName: {{ .secretName }}
    items:
      - { key: {{ .key }}, path: {{ .key }} }
{{- end }}
{{- end -}}

{{- define "neuronix.mounts" -}}
- { name: settings, mountPath: /etc/neuronix/settings.yaml, subPath: settings.yaml, readOnly: true }
- { name: profiles, mountPath: /etc/neuronix/profiles, readOnly: true }
- { name: tmp, mountPath: /tmp }
{{- end -}}
