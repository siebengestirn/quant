# syntax=docker/dockerfile:1
FROM debian:bookworm-slim AS build
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates clang-format cmake g++ git libcurl4-openssl-dev libpq-dev ninja-build \
    pkg-config python3 python3-pip python3-venv zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY . .
RUN cmake -S . -B build-linux -G Ninja -DQUANT_WITH_KDBX=OFF \
      -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build-linux --parallel
RUN python3 -m venv /opt/nirnay-venv \
    && /opt/nirnay-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/nirnay-venv/bin/pip install --no-cache-dir '.[test,research]' \
    && /opt/nirnay-venv/bin/pip install --no-cache-dir 'ruff>=0.14,<0.15'

FROM build AS development
ENV PYTHONPATH=/src/python/src:/src/python \
    PATH=/opt/nirnay-venv/bin:$PATH \
    NIRNAY_TEST_POSTGRESQL_DSN="host=postgres port=5432 dbname=nirnay_test user=nirnay_test password=offline-test-password" \
    NIRNAY_TEST_POSTGRESQL_ALLOW_RESET=1
WORKDIR /src
CMD ["bash", "scripts/container-test.sh"]

FROM debian:bookworm-slim AS runtime
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates libcurl4 libpq5 zlib1g \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 nirnay \
    && useradd --uid 10001 --gid nirnay --create-home nirnay \
    && mkdir -p /var/lib/nirnay \
    && chown -R nirnay:nirnay /var/lib/nirnay
COPY --from=build /src/build-linux/quant /usr/local/bin/quant
COPY --from=build /src/build-linux/quant_contract /usr/local/bin/quant_contract
COPY contracts /opt/nirnay/contracts
COPY configs /opt/nirnay/configs
COPY q /opt/nirnay/q
COPY config.toml /opt/nirnay/config.toml
WORKDIR /opt/nirnay
USER nirnay
ENV NIRNAY_HOME=/opt/nirnay \
    XDG_DATA_HOME=/var/lib/nirnay
VOLUME ["/var/lib/nirnay"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["/usr/local/bin/quant", "validate"]
CMD ["/usr/local/bin/quant", "doctor"]
