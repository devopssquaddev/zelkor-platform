ARG ZELKOR_AEGRA_IMAGE=ghcr.io/devopssquaddev/zelkor-aegra:2.5.10
FROM ${ZELKOR_AEGRA_IMAGE}

LABEL org.opencontainers.image.source="https://github.com/devopssquaddev/zelkor-platform"
LABEL org.opencontainers.image.description="Unmodified HolmesGPT as an Aegra graph; not part of the platform chart"

USER root
ARG KUBECTL_VERSION=v1.36.8
ARG JQ_VERSION=1.7.1-6+deb13u4
ARG HOLMESGPT_VERSION=0.49.0
ARG TARGETARCH=amd64
RUN apt-get update \
    && apt-get install -y --no-install-recommends "jq=${JQ_VERSION}" curl ca-certificates \
    && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
    && echo "$(curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl.sha256")  /usr/local/bin/kubectl" | sha256sum -c - \
    && chmod 755 /usr/local/bin/kubectl \
    && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*
# HolmesGPT pins its own fastapi/mcp/httpx: a separate venv keeps Aegra's dependencies intact.
# It declares python <3.14; 0.49.0 runs on the Aegra image's 3.14 (spiked, see README).
RUN python -m venv /opt/holmes \
    && /opt/holmes/bin/pip install --ignore-requires-python "holmesgpt==${HOLMESGPT_VERSION}" \
    && cp /opt/holmes/lib/python3.14/site-packages/holmesgpt-${HOLMESGPT_VERSION}.dist-info/LICENSE /app/LICENSE.holmesgpt

COPY examples/armored-agents/holmesgpt/langgraph.json /app/langgraph.json
COPY examples/armored-agents/holmesgpt/graph.py /app/graph.py
COPY examples/armored-agents/holmesgpt/kube_relay.py /app/kube_relay.py
COPY examples/armored-agents/holmesgpt/chat_api.py /app/chat_api.py
COPY examples/armored-agents/holmesgpt/holmes_turn.py /opt/holmes/holmes_turn.py
RUN chown -R zelkor:zelkor /app/langgraph.json /app/graph.py /app/kube_relay.py /app/chat_api.py /app/LICENSE.holmesgpt \
    && rm -f /app/aegra.json
ENV AEGRA_CONFIG= \
    PYTHONPATH=/app \
    HOLMES_PYTHON=/opt/holmes/bin/python \
    HOLMES_TURN=/opt/holmes/holmes_turn.py
USER 1000
