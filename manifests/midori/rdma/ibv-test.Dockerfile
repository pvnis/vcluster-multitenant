# Tiny image carrying the libibverbs userspace tools, to prove RDMA verbs work
# from inside a gVisor sandbox (rdmaproxy path). Build + push to the in-cluster
# registry the same way the demo image is built, e.g. from cp-0:
#   crane append / docker build ...  ->  127.0.0.1:30500/ibv-test:latest
# (plain docker build also fine if a builder is available):
#   docker build -f ibv-test.Dockerfile -t registry.midori/ibv-test:latest .
#   docker push registry.midori/ibv-test:latest
FROM ubuntu:24.04
RUN apt-get update \
 && apt-get install -y --no-install-recommends ibverbs-utils ibverbs-providers rdma-core \
 && rm -rf /var/lib/apt/lists/*
CMD ["ibv_devinfo"]
