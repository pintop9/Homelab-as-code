# Hermes's SSH/web tool server (MCP over streamable HTTP on :8000).
# Built and pushed by .github/workflows/hermes-image.yml; deployed by Argo CD from hermes/manifests.
# The image holds code only: the host inventory, known_hosts and the SSH key are mounted at runtime.
FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/tmp USER=hermes LOGNAME=hermes PORT=8000

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin hermes
COPY server.py .
COPY pi_scripts/ ./pi_scripts/
COPY playbooks/ ./playbooks/

USER 10001
EXPOSE 8000
CMD ["python", "-P", "/app/server.py"]
