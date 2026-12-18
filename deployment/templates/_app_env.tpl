{{/*
The API's environment: what a turn, an answer and every service need. The API
Deployment and the jobs that run the same services (the Parliament fact checks,
templates/parliament-checks-cronjob.yaml) include it, so they cannot drift apart.
*/}}
{{- define "capi.appEnv" -}}
# Which release runs: the Parliament checks' audit log names it
# (src/parliament_checks/audit.py).
- name: APP_VERSION
  value: {{ .Values.version | default "" | quote }}
{{- if and .Values.sandbox .Values.sandbox.enabled }}
- name: SANDBOX_URL
  value: "http://fontem-sandbox:8002"
{{- end }}
- name: JWT_SECRET
  valueFrom:
    secretKeyRef:
      name: fontem-jwt-secret
      key: JWT_SECRET
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef:
      name: fontem-postgres-credentials
      key: POSTGRES_PASSWORD
- name: DATABASE_URL
  value: {{ .Values.databaseUrl | quote }}
- name: CLAUDE_PROXY_URL
  value: {{ .Values.claudeProxyUrl | quote }}
# The Mistral assistant + the legacy MCP tool layer hit
# fontem-api via this URL. Pre-rename it was
# `gmr-api.gmr.svc.cluster.local`, which is now NXDOMAIN —
# silently breaking every search/get-company/contracts tool.
# Default `http://fontem-api` resolves namespace-locally
# (testing/staging/dast/prod each have their own
# fontem-api Service); per-env values can override.
- name: GMR_API_INTERNAL
  value: {{ .Values.gmrApiInternal | default "http://fontem-api" | quote }}
- name: LLM_PROVIDER
  value: {{ .Values.llmProvider | default "mistral" | quote }}
# A llama.cpp server for a local entry in src/assistant/local_models.py.
# The assistant offers none since 2026-11-17 (everyone gets DeepSeek
# V4.1 Flash on the hosted provider), and production's llama-server was retired on
# 2026-12-05, so it is empty unless an environment names one (non-prod
# names llama-server-nonprod, see gitops/infra/llm-service-nonprod.yaml).
- name: LOCAL_LLM_URL
  value: {{ .Values.localLlmUrl | default "" | quote }}
- name: LOCAL_LLM_MODEL
  value: {{ .Values.localLlmModel | default "qwen3-1.7b" | quote }}
# Which assistant executor runs the turn. Unset, or anything
# other than "langgraph", keeps the native tool loop — the
# tuned one. See src/assistant/langgraph_client.py for what
# the LangGraph path does and does not yet carry.
- name: ASSISTANT_ENGINE
  value: {{ .Values.assistantEngine | default "" | quote }}
# The scripted model the assistant e2e tests drive. Both must be
# set for it to exist: the flag mounts the endpoint and makes the
# id selectable, the URL is where a turn asking for it is sent.
# Empty in production — see src/assistant/mock_llm.py for why the
# code ships there anyway and what stops it being reachable.
# The assistant's model for a signed-in user with no choice of their
# own, and for a signed-out visitor (local_models.py). Empty means the
# code's choice, DeepSeek V4.1 Flash. Testing, staging and dast name
# the scripted model, so the e2e suite and the scanner spend nothing.
- name: ASSIST_DEFAULT_MODEL_ID
  value: {{ .Values.assistDefaultModel | default "" | quote }}
- name: ASSIST_ANON_MODEL_ID
  value: {{ .Values.assistAnonModel | default "" | quote }}
# What all signed-out chat turns together may cost per UTC day, in
# euros (src/assistant/spending.py). Empty means the code's 1.0.
- name: ASSIST_VISITOR_DAILY_CAP_EUR
  value: {{ .Values.assistVisitorDailyCapEur | default "" | quote }}
- name: ASSIST_MOCK_MODEL
  value: {{ .Values.assistMockModel | default "" | quote }}
- name: ASSIST_MOCK_URL
  value: {{ .Values.assistMockUrl | default "" | quote }}
- name: MISTRAL_MODEL
  value: {{ .Values.mistralModel | default "mistral-small-latest" | quote }}
- name: MISTRAL_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.mistralSecretName | default "mistral-api-key" }}
      key: api-key
      optional: true
# Platform-paid hosted models: the provider is configuration
# (values hostedLlm, templates/_hosted_llm.tpl).
{{- include "capi.hostedLlmEnv" . | nindent 0 }}
- name: MINIO_ENDPOINT
  value: {{ .Values.minioEndpoint | default "minio.gmr.svc.cluster.local:9000" | quote }}
- name: MINIO_BUCKET
  value: {{ .Values.minioBucket | default "fontem-uploads" | quote }}
# Public-facing MinIO host used for *signing* presigned GET
# URLs. nginx in fontem-web proxies /${MINIO_BUCKET}/<key>
# to the in-cluster MinIO with the Host header intact, so
# this is the user-visible front of the site (e.g.
# fontem.staging.void42.internal). Falls back to
# MINIO_ENDPOINT for dev where the API and browser share
# the same MinIO.
- name: MINIO_PUBLIC_ENDPOINT
  value: {{ .Values.minioPublicEndpoint | default "" | quote }}
- name: MINIO_PUBLIC_SECURE
  value: {{ .Values.minioPublicSecure | default "true" | quote }}
- name: MINIO_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: minio-credentials
      key: MINIO_ROOT_USER
- name: MINIO_SECRET_KEY
  valueFrom:
    secretKeyRef:
      name: minio-credentials
      key: MINIO_ROOT_PASSWORD
# ── Transactional mail (Brevo) ──────────────────────────
# BREVO_API_KEY is Vault-backed only in prod; non-prod runs
# with MAIL_SUPPRESS=true and no key (optional secretKeyRef
# → unset env → MailService logs instead of sending). The
# FROM / REPLY-TO identity + suppress flag + the public
# base URL for verification/reset links come from values.
- name: BREVO_API_KEY
  valueFrom:
    secretKeyRef:
      name: brevo-credentials
      key: BREVO_API_KEY
      optional: true
- name: MAIL_SUPPRESS
  value: {{ .Values.mailSuppress | default "true" | quote }}
# Scales every per-IP slowapi limit (src/api/rate_limit.py).
# 1 in prod; non-prod envs set it high so the e2e suite, one
# client behind one address, never trips a limit.
- name: RATE_LIMIT_MULTIPLIER
  value: {{ .Values.rateLimitMultiplier | default "1" | quote }}
# Ask Dargle (src/ask): which model answers search-bar questions,
# for signed-in users and for visitors, and how many a visitor
# gets ("day,week,month"). Empty means the code's defaults (MiniMax, 3,10,20);
# testing and staging point the visitor model at the scripted one
# so the e2e gate can follow a signed-out answer.
- name: ASK_MODEL_ID
  value: {{ .Values.ask.modelId | default "" | quote }}
- name: ASK_ANON_MODEL_ID
  value: {{ .Values.ask.anonModelId | default "" | quote }}
- name: ASK_ANON_LIMITS
  value: {{ .Values.ask.anonLimits | default "" | quote }}
# The router's optional small-model layer; empty leaves it off.
- name: ASK_ROUTER_LLM_URL
  value: {{ .Values.ask.routerLlmUrl | default "" | quote }}
- name: LINGUISTICS_URL
  value: {{ .Values.ask.linguisticsUrl | default "" | quote }}
# The question check (src/ask/question_check.py): the discussion
# moderator's model unless ask.checkLlmUrl says otherwise, so
# testing and staging get the scripted moderator with it.
- name: ASK_CHECK_LLM_URL
  value: {{ .Values.ask.checkLlmUrl | default ((.Values.moderation | default dict).llmUrl) | default "" | quote }}
- name: ASK_CHECK_MODEL
  value: {{ .Values.ask.checkModel | default ((.Values.moderation | default dict).model) | default "" | quote }}
# The e2e mailbox (src/api/routers/mock_mail.py): testing and
# staging send to a Brevo-shaped stand-in on their own
# community-api so the suite can follow the links in the mail.
# Both empty in production.
- name: MAIL_MOCK
  value: {{ .Values.mailMock | default "" | quote }}
- name: MAIL_MOCK_URL
  value: {{ .Values.mailMockUrl | default "" | quote }}
- name: MAIL_FROM
  value: {{ .Values.mailFrom | default "noreply@dargle.eu" | quote }}
- name: MAIL_FROM_NAME
  value: {{ .Values.mailFromName | default "Dargle" | quote }}
- name: MAIL_REPLY_TO
  value: {{ .Values.mailReplyTo | default "team@dargle.eu" | quote }}
- name: APP_BASE_URL
  value: {{ .Values.appBaseUrl | default "https://dargle.eu" | quote }}
# ClamAV daemon for the upload pipeline's final gate. The
# file_security service degrades to "scan skipped with a
# warning log" if CLAMAV_HOST is empty — so omitting this
# in dev / unit tests is fine, but every deployed env must
# set it. Staging/testing/dast point at the shared
# daemon; prod has its own isolated instance.
- name: CLAMAV_HOST
  value: {{ .Values.clamavHost | default "" | quote }}
- name: CLAMAV_PORT
  value: {{ .Values.clamavPort | default "3310" | quote }}
{{- end -}}
