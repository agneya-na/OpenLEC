# Ubuntu 24.04 ships Yosys 0.33, the version CI tests against.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 \
        python3-venv \
        yosys \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/venv

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY openlec ./openlec
RUN pip install .

WORKDIR /work
ENTRYPOINT ["openlec"]
CMD ["--help"]
