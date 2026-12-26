# Operator workstation: the only tool surface the responder gets.
# Based on Debian (not the postgres image, whose VOLUME declaration would attach
# an anonymous volume to the container). psql 18 comes from the PostgreSQL apt
# repository to match the server.
FROM python:3.12.16-slim-trixie
ARG KUBECTL_VERSION=v1.34.13
ARG TARGETARCH
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates gnupg jq procps less vim-tiny \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSLo /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update && apt-get install -y --no-install-recommends postgresql-client-18 \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
 && curl -fsSLo /tmp/kubectl.sha256 "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl.sha256" \
 && echo "$(cat /tmp/kubectl.sha256)  /usr/local/bin/kubectl" | sha256sum -c - \
 && chmod +x /usr/local/bin/kubectl && rm /tmp/kubectl.sha256
RUN useradd --create-home --shell /bin/bash oncall
USER oncall
WORKDIR /home/oncall
ENV KUBECONFIG=/home/oncall/.kube/config HISTFILE=/home/oncall/.bash_history
CMD ["sleep", "infinity"]
