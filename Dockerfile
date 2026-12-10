FROM debian:bookworm-slim AS base

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    ca-certificates \
    fuse3 \
    libcurl4 \
    libgcc-s1 \
    libicu72 \
    liblz4-1 \
    libreadline8 \
    libssl3 \
    libstdc++6 \
    libtinfo6 \
    libzstd1 \
    procps \
    python3 \
    util-linux \
    zlib1g \
  && rm -rf /var/lib/apt/lists/* \
  && sed -i -E 's/^#\s*(user_allow_other)\s*$/\1/' /etc/fuse.conf \
  && useradd --system --create-home --home-dir /var/lib/postgresql --shell /bin/bash postgres \
  && install -d -o postgres -g postgres /app /out

FROM base AS build-env

RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    bison \
    build-essential \
    cmake \
    flex \
    git \
    libcurl4-openssl-dev \
    libfuse3-dev \
    libicu-dev \
    liblz4-dev \
    libreadline-dev \
    libssl-dev \
    libzstd-dev \
    pkg-config \
    zlib1g-dev \
  && rm -rf /var/lib/apt/lists/*

FROM build-env AS postgres-builder

ARG POSTGRES_REPO=https://github.com/orioledb/postgres.git
ARG POSTGRES_REF=48a9a8ff96b01ad2db32b2782e2a4f0cff78097c
ARG BUILD_JOBS=

RUN git init /work/postgres \
  && git -C /work/postgres remote add origin "$POSTGRES_REPO" \
  && (git -C /work/postgres fetch --depth=1 origin "refs/tags/${POSTGRES_REF}:refs/tags/${POSTGRES_REF}" \
      || git -C /work/postgres fetch --depth=1 origin "$POSTGRES_REF") \
  && git -C /work/postgres checkout --detach FETCH_HEAD

WORKDIR /work/postgres
RUN ./configure \
    --prefix=/opt/pgsql \
    --enable-debug \
    --enable-cassert \
    --with-icu \
    --with-openssl \
    --with-lz4 \
    --with-zstd \
    CFLAGS="-O2 -g" \
  && jobs="${BUILD_JOBS:-$(nproc)}" \
  && make -j "$jobs" \
  && make install \
  && make -C contrib -j "$jobs" install

FROM build-env AS lazyfs-builder

ARG LAZYFS_REPO=https://github.com/dsrhaslab/lazyfs.git
ARG LAZYFS_REF=9c5685e828da8b5d113d2f9134f6671e481d7162
ARG BUILD_JOBS=

RUN git init /opt/lazyfs \
  && git -C /opt/lazyfs fetch --depth=1 "$LAZYFS_REPO" "$LAZYFS_REF" \
  && git -C /opt/lazyfs checkout --detach FETCH_HEAD \
  && jobs="${BUILD_JOBS:-$(nproc)}" \
  && cmake -S /opt/lazyfs/libs/libpcache -B /opt/lazyfs/libs/libpcache/build \
  && cmake --build /opt/lazyfs/libs/libpcache/build --parallel "$jobs" \
  && cmake -S /opt/lazyfs/lazyfs -B /opt/lazyfs/lazyfs/build -DLAZYFS_BUILD_TESTS=OFF \
  && cmake --build /opt/lazyfs/lazyfs/build --parallel "$jobs"

FROM postgres-builder AS orioledb-builder

ARG ORIOLEDB_REPO=https://github.com/orioledb/orioledb.git
ARG ORIOLEDB_REF=47b822246687cf2e16f677496f6a1d1330dc2912
ARG BUILD_JOBS=

RUN git init /work/orioledb \
  && git -C /work/orioledb fetch --depth=1 "$ORIOLEDB_REPO" "$ORIOLEDB_REF" \
  && git -C /work/orioledb checkout --detach FETCH_HEAD

WORKDIR /work/orioledb
RUN make -j "${BUILD_JOBS:-$(nproc)}" USE_PGXS=1 IS_DEV=1 PG_CONFIG=/opt/pgsql/bin/pg_config \
  && make USE_PGXS=1 IS_DEV=1 PG_CONFIG=/opt/pgsql/bin/pg_config install

FROM base AS runtime

COPY --from=orioledb-builder /opt/pgsql /opt/pgsql
COPY --from=lazyfs-builder /opt/lazyfs/lazyfs/build/lazyfs /opt/lazyfs/lazyfs/build/lazyfs
COPY --from=lazyfs-builder /opt/lazyfs/libs/libpcache/build/libpcache.so* /opt/lazyfs/libs/libpcache/build/
COPY repro.py /app/repro.py

RUN ldd /opt/pgsql/bin/postgres /opt/pgsql/lib/orioledb.so /opt/lazyfs/lazyfs/build/lazyfs \
  | awk '/not found/ { exit 1 }' \
  && chmod 0755 /app/repro.py

WORKDIR /app

ENTRYPOINT ["python3", "/app/repro.py"]
