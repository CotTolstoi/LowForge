ARG REPL_BASE=python:3.12-slim
ARG NODE_IMAGE=node:22-slim
FROM ${NODE_IMAGE} AS node_runtime
FROM ${REPL_BASE}
COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node_runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && python -m pip --disable-pip-version-check install --no-cache-dir pytest==8.4.2
WORKDIR /opt/lowforge
COPY router/__init__.py router/__init__.py
COPY router/schemas.py router/schemas.py
COPY router/repl router/repl
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TMPDIR=/tmp/lf_run/tmp HOME=/tmp/lf_run
USER 1000:1000
ENTRYPOINT ["python", "-m", "router.repl.lf_repl_daemon"]
