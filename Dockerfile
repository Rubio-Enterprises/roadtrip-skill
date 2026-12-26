FROM ghcr.io/rubio-enterprises/base:main@sha256:e7653f968f7e17e5ee5a58f4075d1892a89fd3e5c8b2ab517d399647cc83430a AS dev
ENV UV_PYTHON=3.15.3

USER root
COPY image/ /etc/mise/
RUN --mount=type=secret,id=GITHUB_TOKEN /opt/standards/image/install.sh

FROM dev AS ci
COPY --link --from=ghcr.io/rubio-enterprises/runner:main@sha256:0de31304f0c88a9e8a4baeca9929094817fc45876c5a03e3c358472f69991ef8 --chown=1000:1000 /home/runner /opt/actions-runner
WORKDIR /opt/actions-runner

COPY --chown=1000:1000 . /workspaces/warmup
RUN /opt/standards/image/warmup.sh
USER vscode
