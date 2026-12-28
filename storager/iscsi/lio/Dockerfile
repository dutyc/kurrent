FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c

# 换阿里云源。bookworm 源在 deb822 格式的 debian.sources（URIs 字段），
# 老镜像才在 sources.list；只替换域名，协议和路径不动，两种格式都覆盖。
RUN set -eux; \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources; \
    fi; \
    if [ -f /etc/apt/sources.list ]; then \
        sed -i 's|deb.debian.org|mirrors.aliyun.com|g; s|security.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list; \
    fi

# 基镜像 tag 的重建滞后于发行版安全仓库，构建时拉取安全更新。
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
        targetcli-fb dbus ca-certificates procps kmod \
    && mkdir -p /etc/rtslib-fb-target \
    && rm -rf /var/lib/apt/lists/*
