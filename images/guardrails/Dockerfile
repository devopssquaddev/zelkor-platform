FROM python:3.13.17-slim-trixie

LABEL org.opencontainers.image.source="https://github.com/devopssquaddev/zelkor-platform"
LABEL org.opencontainers.image.description="Zelkor NeMo Guardrails FastAPI server (CPU-native)"

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY images/guardrails/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt \
    && apt-get purge -y build-essential \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY images/guardrails/otel_project_route.py /app/otel_project_route.py
COPY images/guardrails/structured_output.py /app/structured_output.py
COPY images/guardrails/message_content.py /app/message_content.py
COPY images/guardrails/quiet_verbose.py /app/quiet_verbose.py
COPY images/guardrails/boot.py /app/boot.py
COPY images/guardrails/origin_caller.py /app/origin_caller.py
COPY images/guardrails/tool_batch.py /app/tool_batch.py
COPY images/guardrails/zelkor_self_check.py /app/zelkor_self_check.py
# NeMo loads actions.py from the config directory (the ConfigMap mounts single files next to it).
COPY images/guardrails/actions.py /etc/nemoguardrails/configs/content_safety/actions.py
COPY images/guardrails/sitecustomize.py /usr/local/lib/python3.13/site-packages/sitecustomize.py
COPY images/common/zelkor_logging.py /app/zelkor_logging.py
COPY images/common/langfuse_keep.py /app/langfuse_keep.py

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin zelkor \
    && mkdir -p /etc/nemoguardrails/configs/content_safety \
    && chmod 644 /usr/local/lib/python3.13/site-packages/sitecustomize.py \
    && chown -R zelkor:zelkor /etc/nemoguardrails /app/otel_project_route.py /app/structured_output.py /app/message_content.py /app/boot.py /app/origin_caller.py /app/tool_batch.py /app/zelkor_logging.py /app/langfuse_keep.py /app/zelkor_self_check.py
RUN python -c "import sys; sys.path.insert(0, '/etc/nemoguardrails/configs/content_safety'); import actions"
USER 1000

EXPOSE 8000
CMD ["nemoguardrails", "server", "--config", "/etc/nemoguardrails/configs", "--port", "8000", "--default-config-id", "content_safety", "--disable-chat-ui"]
