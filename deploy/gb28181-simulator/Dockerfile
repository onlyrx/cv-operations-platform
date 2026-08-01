FROM golang:1.24-alpine AS build

ARG SIMULATOR_COMMIT=e2a6097e5af9efcc719a64d1276f6d4551585142
ENV GOPROXY=https://goproxy.cn,direct
ENV PATH=/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN apk add --no-cache git
RUN git clone https://github.com/lzh2nix/gb28181Simulator.git /src \
    && git -C /src checkout --detach "$SIMULATOR_COMMIT"

COPY simulator.patch /tmp/simulator.patch
COPY session-reset.patch /tmp/session-reset.patch
WORKDIR /src
RUN git apply --check /tmp/simulator.patch \
    && git apply /tmp/simulator.patch \
    && git apply --check /tmp/session-reset.patch \
    && git apply /tmp/session-reset.patch \
    && go test ./... \
    && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/gb28181-simulator .

FROM golang:1.24-alpine
RUN addgroup -S simulator && adduser -S -G simulator simulator
WORKDIR /app
COPY --from=build /out/gb28181-simulator /app/gb28181-simulator
USER simulator
ENTRYPOINT ["/app/gb28181-simulator"]
CMD ["-c", "/app/config/sim.conf"]
