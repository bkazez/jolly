# The image stile runs portable jobs in on ops and ops-burst: arm64 Debian 12, the release the cno worker image is built on.
# Everything in it is pinned, the base by digest and the packages by a snapshot.debian.org date, so any computer that builds
# it from this file gets the same software. stile names it by this file's hash and builds it where it is missing.
FROM --platform=linux/arm64 debian:12@sha256:b67460dbc208490b4a9bc304fbf64bdbba683ac535343686e2fe5639eeffd9e6
RUN printf 'Types: deb\nURIs: http://snapshot.debian.org/archive/debian/20261201T000000Z\nSuites: bookworm bookworm-updates\nComponents: main\n\nTypes: deb\nURIs: http://snapshot.debian.org/archive/debian-security/20261201T000000Z\nSuites: bookworm-security\nComponents: main\n' > /etc/apt/sources.list.d/debian.sources \
  && apt-get -o Acquire::Check-Valid-Until=false update \
  && apt-get install -y --no-install-recommends bash ca-certificates coreutils git procps python3 rsync util-linux \
  && rm -rf /var/lib/apt/lists/*
WORKDIR /work
