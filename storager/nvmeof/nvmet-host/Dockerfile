# nvmet-host：NVMe-oF 配置面管理服务（容器形态）
#
# 内核 nvmet target 始终在宿主（modprobe nvmet nvmet-tcp + 挂载 configfs），
# 本镜像只承载 Python 管理进程：bind mount /sys/kernel/config 后，容器内 root
# 写 configfs 是普通文件操作，无需 privileged（与 LIO 的 targetclid/dbus 依赖无关）。
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

# 基镜像 tag 的重建滞后于发行版安全仓库，构建时拉取安全更新。
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
# pip 走阿里云镜像加速（与 storager/agent、control_plane 保持一致，国内网络环境安装依赖更快）；
# 运行期移除构建工具
RUN pip install --no-cache-dir \
        -i https://mirrors.aliyun.com/pypi/simple/ \
        --trusted-host mirrors.aliyun.com \
        -r requirements.txt \
    && python -m pip uninstall -y pip setuptools wheel

COPY app ./app
COPY healthcheck.py /app/healthcheck.py

# 管理面只走共享卷 UDS（/run/hexchora/nvmet/nvmet-host.sock），无 TCP 监听；数据面 4421 由内核提供
CMD ["python", "-m", "app.main"]
