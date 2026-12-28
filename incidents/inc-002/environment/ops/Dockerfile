# Operator workstation: the only tool surface the responder gets.
# kubectl matches the cluster's minor version; calicoctl matches Calico.
# Checksums are pinned here (from dl.k8s.io and the Calico v3.33.1 release SHA256SUMS).
FROM python:3.12.16-slim-trixie
ARG TARGETARCH
ARG KUBECTL_VERSION=v1.36.8
ARG CALICOCTL_VERSION=v3.33.1
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates jq procps less vim-tiny \
      dnsutils iputils-ping iproute2 \
 && rm -rf /var/lib/apt/lists/* \
 && case "$TARGETARCH" in \
      amd64) K=ce77dd448bc306a1dee7b5913fa805b2dd1d6039340b8032b17be1b1c0c79f4d; \
             C=e62f41d354061c78d8099c61fca9efb675228df153ecc14dc90e896a215528ac ;; \
      arm64) K=3ad73beb978d0457a1f5368c79dd8bbc0b2205bce24ed74c7a14c305bb7b7beb; \
             C=9bbad53d92c719334bdc75a3574787d1c8e4a8a09ae2b55a6e6a89cec9059f41 ;; \
      *) echo "unsupported arch $TARGETARCH"; exit 1 ;; esac \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
 && echo "$K  /usr/local/bin/kubectl" | sha256sum -c - \
 && curl -fsSLo /usr/local/bin/calicoctl "https://github.com/projectcalico/calico/releases/download/${CALICOCTL_VERSION}/calicoctl-linux-${TARGETARCH}" \
 && echo "$C  /usr/local/bin/calicoctl" | sha256sum -c - \
 && chmod +x /usr/local/bin/kubectl /usr/local/bin/calicoctl
RUN useradd --create-home --shell /bin/bash oncall
USER oncall
WORKDIR /home/oncall
ENV KUBECONFIG=/home/oncall/.kube/config HISTFILE=/home/oncall/.bash_history \
    DATASTORE_TYPE=kubernetes
CMD ["sleep", "infinity"]
