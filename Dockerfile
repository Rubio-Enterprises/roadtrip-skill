FROM ghcr.io/rubio-enterprises/base:main@sha256:d6e186490e8562506451ef4c6077d1dce81bec8c71db3fb6296c0fd82ec24b98 AS dev
ENV UV_PYTHON=3.15.2

USER root
COPY image/ /etc/mise/
RUN --mount=type=secret,id=GITHUB_TOKEN /opt/standards/image/install.sh

FROM dev AS ci
COPY --link --from=ghcr.io/rubio-enterprises/runner:main@sha256:fc7a6fce9920e9251ae4f652ad8904f4e6aa22267086a4a5189201ee7d562fb6 --chown=1000:1000 /home/runner /opt/actions-runner
WORKDIR /opt/actions-runner

COPY --chown=1000:1000 . /workspaces/warmup
RUN /opt/standards/image/warmup.sh
USER vscode
