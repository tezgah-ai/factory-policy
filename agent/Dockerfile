# Agent session'larının container'ı. Aynı imaj üç işte kullanılır: session, egress proxy ve dependency hazırlığı.
# Operator makinesinin dosyalarını görmez; dışarıya yalnızca egress proxy üzerinden çıkar (orchestrator/container.py).
FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 DISABLE_AUTOUPDATER=1 PYTHONUNBUFFERED=1
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git ripgrep procps \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSo /usr/share/postgresql-common/pgdg/apt.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.asc] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update && apt-get install -y --no-install-recommends postgresql-17 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 agent && install -d -o agent /ws /state /deps
ARG CLAUDE_CODE
RUN npm install -g --no-audit --no-fund @anthropic-ai/claude-code@${CLAUDE_CODE}
COPY egress.py factory-deps factory-test /usr/local/lib/factory/
RUN chmod 755 /usr/local/lib/factory/* && ln -s ../lib/factory/factory-deps ../lib/factory/factory-test /usr/local/bin/
USER agent
WORKDIR /ws
