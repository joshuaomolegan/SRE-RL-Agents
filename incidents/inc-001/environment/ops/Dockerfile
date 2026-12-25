# Operator workstation: the only tool surface the responder gets.
FROM postgres:18.7-trixie
ARG KUBECTL_VERSION=v1.34.13
ARG TARGETARCH
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates jq procps less vim-tiny \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
 && curl -fsSLo /tmp/kubectl.sha256 "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl.sha256" \
 && echo "$(cat /tmp/kubectl.sha256)  /usr/local/bin/kubectl" | sha256sum -c - \
 && chmod +x /usr/local/bin/kubectl && rm /tmp/kubectl.sha256
RUN useradd --create-home --shell /bin/bash oncall
USER oncall
WORKDIR /home/oncall
ENV KUBECONFIG=/home/oncall/.kube/config HISTFILE=/home/oncall/.bash_history
ENTRYPOINT []
CMD ["sleep", "infinity"]
