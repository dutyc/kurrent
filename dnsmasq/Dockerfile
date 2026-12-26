# dnsmasq 来自 Alpine 官方仓库：版本随 Alpine 3.25 仓库安全回补，重建镜像获取最新版本。
# v3.25 main 为 2.93，编译选项含 DHCP/DHCPv6/TFTP、不含 DNSSEC。
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e

# 基镜像 tag 的重建滞后于发行版安全仓库，构建时拉取安全更新；Alpine 仓库使用国内镜像。
RUN sed -i -e 's|https://dl-cdn.alpinelinux.org/alpine/|https://mirrors.aliyun.com/alpine/|g' \
           -e 's|https://cdn.alpinelinux.org/|https://mirrors.aliyun.com/alpine/|g' /etc/apk/repositories \
    && apk upgrade --no-cache \
    && apk add --no-cache dnsmasq \
    && mkdir -p /var/lib/misc /var/tftp

ENTRYPOINT ["/usr/sbin/dnsmasq"]
