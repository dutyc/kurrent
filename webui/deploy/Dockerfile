FROM nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8

# 基镜像 tag 的重建滞后于发行版安全仓库，构建时拉取安全更新；Alpine 仓库使用国内镜像。
RUN sed -i -e 's|https://dl-cdn.alpinelinux.org/alpine/|https://mirrors.aliyun.com/alpine/|g' \
           -e 's|https://cdn.alpinelinux.org/|https://mirrors.aliyun.com/alpine/|g' /etc/apk/repositories \
    && apk upgrade --no-cache

# Copy nginx config
COPY nginx/nginx.conf /etc/nginx/nginx.conf

# Identity assertion snippets: every proxying location includes exactly one.
COPY nginx/snippets/ /etc/nginx/snippets/

# CRL 变化 / 控制面 reload 请求的容器内 watcher（不再经 docker.sock 跨容器操作）
COPY nginx/hexchora-watch.sh /etc/nginx/hexchora-watch.sh

# 等待控制面启动时自动生成的 TOFU 证书与 CA 信任包/CRL 就绪后再起 nginx：
# compose 不保证容器启动顺序，缺文件时 nginx 会立即退出；等待循环保证首次 up 也能成功。
# watcher 在后台运行，nginx 保持 PID 1（`nginx -s reload` 依赖同一容器内的 pid 文件）。
CMD ["sh", "-c", "while [ ! -f /etc/nginx/certs/server.crt ] || [ ! -f /etc/nginx/certs/boot-server.crt ] || [ ! -f /etc/nginx/pki/ca-bundle.pem ] || [ ! -f /etc/nginx/pki/clients.crl ] || [ ! -f /etc/nginx/pki/tls-management.conf ] || [ ! -f /etc/nginx/pki/tls-boot.conf ] || [ ! -f /etc/nginx/pki/http-redirect.conf ] || [ ! -f /etc/nginx/pki/listen-http.conf ] || [ ! -f /etc/nginx/pki/listen-https.conf ] || [ ! -f /etc/nginx/pki/listen-boot.conf ]; do sleep 1; done; sh /etc/nginx/hexchora-watch.sh & exec /docker-entrypoint.sh nginx -g 'daemon off;'"]
