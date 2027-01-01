# The image simq runs portable jobs in on ops and ops-burst (arm64 Debian 12, the release the cno worker image is built on).
# Built by: docker build -f docker/simq-portable.Dockerfile -t simq-portable:<date> .   The digest it gets is written beside each result.
FROM debian:12
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash ca-certificates coreutils git procps python3 rsync util-linux \
  && rm -rf /var/lib/apt/lists/*
WORKDIR /work
