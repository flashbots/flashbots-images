# The delay-pipe that modules/flashbox/common/mkosi.build puts in the image.
FROM debian:trixie AS delay-pipe
ARG DELAY_PIPE_VERSION=v0.0.3
RUN apt-get update \
    && apt-get install -y --no-install-recommends cargo git ca-certificates \
    && git clone --depth 1 --branch "$DELAY_PIPE_VERSION" https://github.com/flashbots/delay-pipe /src \
    && cd /src && cargo build --release --locked

FROM debian:trixie
# passt has pasta, podman's network helper, from where the image takes it.
RUN echo 'deb http://deb.debian.org/debian trixie-backports main' >/etc/apt/sources.list.d/backports.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        python3-pytest make bash iptables iproute2 conntrack util-linux shellcheck curl ca-certificates systemd logrotate jq \
        passt/trixie-backports \
    && rm -rf /var/lib/apt/lists/*
COPY --from=delay-pipe /src/target/release/delay-pipe /usr/bin/delay-pipe
# The users the image's postinst scripts create.
RUN useradd -u 1000 -M searcher \
    && groupadd -r eth && useradd -r -G eth lighthouse \
    && groupadd -r attestation-provider && groupadd -r jit-router-log \
    && useradd -r -U -M delay-pipe && useradd -r -U -M jit-router
