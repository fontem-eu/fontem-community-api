{{/*
The hosted LLM provider, as environment (src/assistant/local_models.py). Which
provider it is, is these values and nothing else: its name as readers see it,
its address, the models it serves under their names there and their prices,
and the secret holding the key. Empty values offer no hosted model.
*/}}
{{- define "capi.hostedLlmEnv" -}}
{{- $h := .Values.hostedLlm | default dict -}}
- name: HOSTED_LLM_PROVIDER
  value: {{ $h.provider | default "" | quote }}
- name: HOSTED_LLM_BASE_URL
  value: {{ $h.baseUrl | default "" | quote }}
- name: HOSTED_LLM_MODELS
  value: {{ $h.models | default dict | toJson | quote }}
- name: HOSTED_LLM_CONTINUOUS_USAGE
  value: {{ $h.continuousUsage | default false | quote }}
# `optional: true` matters: where the secret is absent the variable is unset,
# and the hosted models are hidden rather than offered and failing every turn.
- name: HOSTED_LLM_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ $h.secretName | default "hosted-llm-api" }}
      key: {{ $h.secretKey | default "API_KEY" }}
      optional: true
{{- end -}}
