# Image for the cross-node RDMA test (perftest: ib_write_bw / ib_send_bw / ib_read_bw).
# Host-memory RDMA uses the distro perftest. NOTE: the Ubuntu perftest package is
# NOT built with CUDA, so `--use_cuda` (GPUDirect, RDMA straight from GPU memory)
# is unavailable here -- for that, build perftest from source with --enable-cuda
# against this CUDA base, or use the MOFED/DOCA perftest. See README "GPUDirect".
FROM nvidia/cuda:12.4.1-runtime-ubuntu24.04
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      perftest rdma-core ibverbs-providers ibverbs-utils iproute2 iputils-ping \
 && rm -rf /var/lib/apt/lists/*
CMD ["sleep", "infinity"]
