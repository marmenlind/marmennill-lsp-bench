FROM crystallang/crystal:1.22.3

ENV DEBIAN_FRONTEND=noninteractive \
    GIT_TERMINAL_PROMPT=0 \
    CRYSTAL_CACHE_DIR=/tmp/crystal-cache \
    LLVM_CONFIG=/usr/bin/llvm-config-22

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    make \
    g++ \
    pkg-config \
    python3 \
    llvm-22-dev \
    libssl-dev \
    libevent-dev \
    libpcre2-dev \
    libyaml-dev \
    libxml2-dev \
    libgmp-dev \
    libgc-dev \
    liblz4-dev \
    libzstd-dev \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /tmp/crystal-cache \
    && chmod 1777 /tmp/crystal-cache

WORKDIR /workspace
