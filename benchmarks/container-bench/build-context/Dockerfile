FROM node:22.19.0-bookworm-slim@sha256:4a4884e8a44826194dff92ba316264f392056cbe243dcc9fd3551e71cea02b90

ARG DOTNET_SDK_PACKAGE_VERSION=10.0.112-1
ARG PI_VERSION=1.3.0
ARG OPENCODE_VERSION=2.1.0
ARG CODEX_VERSION=0.162.1
ARG AIDER_VERSION=0.86.2
ARG PLAYWRIGHT_VERSION=1.55.0

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    DOTNET_CLI_TELEMETRY_OPTOUT=1 \
    DOTNET_NOLOGO=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg python3 python3-pip python3-venv git bash \
      libasound2 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libgbm1 \
      libgtk-3-0 libnss3 libx11-xcb1 libxcomposite1 libxdamage1 libxfixes3 \
      libxkbcommon0 libxrandr2 libxshmfence1 libxss1 libxtst6 \
    && install -d /etc/apt/keyrings \
    && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /etc/apt/keyrings/microsoft.gpg \
    && chmod a+r /etc/apt/keyrings/microsoft.gpg \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/microsoft.gpg] https://packages.microsoft.com/debian/12/prod bookworm main" > /etc/apt/sources.list.d/microsoft-prod.list \
    && apt-get update && apt-get install -y --no-install-recommends dotnet-sdk-10.0=${DOTNET_SDK_PACKAGE_VERSION} \
    && rm -rf /var/lib/apt/lists/*

RUN npm install --global --ignore-scripts @earendil-works/pi-coding-agent@${PI_VERSION} \
    && npm install --global @opencode/cli@${OPENCODE_VERSION} \
    && npm install --global @openai/codex@${CODEX_VERSION}

RUN python3 -m venv /opt/agent-python \
    && /opt/agent-python/bin/pip install --upgrade pip==25.2 \
    && /opt/agent-python/bin/pip install \
      aider-chat==${AIDER_VERSION} \
      playwright==${PLAYWRIGHT_VERSION} \
      pytest==8.4.2

RUN /opt/agent-python/bin/python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/agent-python/bin:${PATH}"
ENV PYTHONDONTWRITEBYTECODE=1
COPY entrypoint.sh /usr/local/bin/bench-entrypoint
COPY isolation-smoke.py /opt/bench/isolation-smoke.py
COPY agent-runner.py /opt/bench/agent-runner.py
COPY src/router /opt/lowforge/router
COPY src/benchmarks /opt/lowforge/benchmarks
RUN ln -s /tmp/lowforge-data /opt/lowforge/.test-temp
ENV PYTHONPATH=/opt/lowforge
RUN chmod 0555 /usr/local/bin/bench-entrypoint /opt/bench/*.py

USER 1000:1000
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/bench-entrypoint"]
