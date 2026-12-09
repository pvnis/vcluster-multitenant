# Build the RDMA tenant agent (stdlib-only, static).
FROM golang:1.22 AS build
WORKDIR /src
COPY go.mod ./
COPY *.go ./
RUN CGO_ENABLED=0 GOFLAGS=-mod=mod go build -o /rdma-tenant-agent .

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /rdma-tenant-agent /rdma-tenant-agent
# Runs as nonroot; the DaemonSet overrides to the uid that owns the host socket
# dir if needed (the sentry connects as root on the host).
ENTRYPOINT ["/rdma-tenant-agent"]
