# Build against the same n8n version as your existing deployment if you have one.
ARG N8N_BASE_IMAGE=n8nio/n8n:2.40.0
FROM ${N8N_BASE_IMAGE}

USER root
COPY demo-switchyard-button.js /tmp/demo-switchyard-button.js
COPY demo-guardrails-button.js /tmp/demo-guardrails-button.js
COPY install-demo-button.cjs /tmp/install-demo-button.cjs
RUN node /tmp/install-demo-button.cjs \
    && rm /tmp/demo-switchyard-button.js /tmp/demo-guardrails-button.js /tmp/install-demo-button.cjs
ENV EXTERNAL_FRONTEND_HOOKS_URLS=/static/demo-switchyard-button.js?v=6;/static/demo-guardrails-button.js?v=3
USER node
