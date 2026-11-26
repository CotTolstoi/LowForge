ARG REPL_BASE=python:3.12-slim
FROM ${REPL_BASE}
RUN python -m pip --disable-pip-version-check install --no-cache-dir pytest==8.4.2
WORKDIR /opt/lowforge
COPY router/__init__.py router/__init__.py
COPY router/schemas.py router/schemas.py
COPY router/repl router/repl
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TMPDIR=/tmp/lf_run/tmp HOME=/tmp/lf_run
USER 1000:1000
ENTRYPOINT ["python", "-m", "router.repl.lf_repl_daemon"]
