{{- define "name" -}}
{{ .Values.agent }}-{{ .Values.version | replace "." "-" }}
{{- end }}

{{- define "selector" -}}
agent-factory/agent: {{ .Values.agent }}
agent-factory/part: release
app.kubernetes.io/version: {{ .Values.version | quote }}
{{- end }}
