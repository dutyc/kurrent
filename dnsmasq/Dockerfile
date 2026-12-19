# dnsmasq 来自 Alpine 官方仓库：版本随 Alpine 3.25 仓库安全回补，重建镜像获取最新版本。
# v3.25 main 为 2.93，编译选项含 DHCP/DHCPv6/TFTP、不含 DNSSEC。
FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc

RUN apk add --no-cache dnsmasq \
    && mkdir -p /var/lib/misc /var/tftp

ENTRYPOINT ["/usr/sbin/dnsmasq"]
