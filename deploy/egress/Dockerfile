# Egress proxy for the sandbox containers (allow-list only). Build:
#   docker build -t archbot-egress:latest deploy/egress
ARG REGISTRY=
FROM ${REGISTRY}alpine:3.20
RUN apk add --no-cache tinyproxy
COPY tinyproxy.conf /etc/tinyproxy/tinyproxy.conf
COPY allowlist.txt /etc/tinyproxy/allowlist.txt
EXPOSE 3128
CMD ["tinyproxy", "-d", "-c", "/etc/tinyproxy/tinyproxy.conf"]
