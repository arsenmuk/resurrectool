FROM ubuntu:24.04
ARG UID=1000
ARG GID=1000
RUN apt-get update && apt-get install -yq --no-install-recommends ca-certificates git python3 \
    && rm -rf /var/lib/apt/lists/*
# a non-root user matching the host uid/gid, so files in bind mounts stay owned by you
RUN (getent group ${GID} || groupadd -g ${GID} dev) \
    && (id -u ${UID} >/dev/null 2>&1 || useradd -m -u ${UID} -g ${GID} dev)
