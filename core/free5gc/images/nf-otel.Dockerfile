# Rebuilds ONE free5GC NF with the OpenTelemetry instrumentation and drops the
# binary into the base image (alpine + tini + certs + dirs are kept). The build
# context holds otelbootstrap/ and the patched NF sources <nf>/ (prepared by
# scripts/build/build-tracing-images.sh and scripts/build/build-steering-nfs.sh):
#   docker build -f core/free5gc/images/nf-otel.Dockerfile \
#     --build-arg NF=amf --build-arg BASE_IMAGE=free5gc/amf:v4.2.3-metricsfix \
#     -t localhost:5000/free5gc/amf:v4.2.3-metricsfix-otel5 <context>
ARG BASE_IMAGE
FROM golang:1.26.2 AS build
ARG NF
WORKDIR /src
COPY otelbootstrap ./otelbootstrap
COPY ${NF} ./${NF}
WORKDIR /src/${NF}/cmd
RUN CGO_ENABLED=0 go build -trimpath -o /out/${NF} main.go

FROM ${BASE_IMAGE}
ARG NF
COPY --from=build /out/${NF} /free5gc/${NF}
