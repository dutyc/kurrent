# CLI 参考

`kurrent` 是控制面的命令行客户端与部署工具，单二进制分发，覆盖声明模板、控制面初始化、节点加入、凭据签发与日常查询。命令语法、完整参数与行为以仓库中的 `cli/README.md` 为准；以下是命令面与常用流程。

## 安装与凭据

从主仓库 `main` 构建（需要 Go 1.27+，或允许 `toolchain` 自动下载）：

```bash
mkdir -p bin
cd cli
go build -o ../bin/kurrent .
sudo install -m 0755 ../bin/kurrent /usr/local/bin/kurrent
sudo kurrent init --system     # 首次系统部署：同时安装管理凭据到 ~/.kurrent
kurrent credentials install    # 后续轮换时刷新快照
```

[Releases](https://github.com/dutyc/kurrent/releases) 另提供 `kurrent-linux-amd64`、`kurrent-linux-arm64` 与 `kurrent-windows-amd64.exe`。发布版本可能落后于 `main`，部署主线时以源码构建为准。

`kurrent init` 通过一次性交换安装 `~/.kurrent/admin.conf` 与证书副本（目录 0700、文件 0600），使 PATH 安装的二进制脱离仓库也可使用 443 mTLS。凭据轮换后重新执行 `kurrent init` 或 `kurrent credentials install` 刷新。

凭据发现顺序：

1. `--credentials` 指定的文件
2. `KURRENT_CREDENTIALS` 环境变量
3. 部署记录指向的 `<state>/control-plane/state/admin.conf`
4. 从当前目录逐级上溯旧布局 `control_plane/state/admin.conf`
5. 可执行文件旁的 `<exe>/../control_plane/state/admin.conf`
6. 用户级快照 `~/.kurrent/admin.conf`

没有管理凭据时必须显式给出 `--server` 与 `--token`，走 Bearer 通道。

### 一次性凭据交换

交换目录 `<state>/control-plane/bootstrap`（0700，部署进程用户所有；系统部署为 root）挂载为容器的 `/app/bootstrap`：

1. `init` 写入 `request`。
2. 控制面在 PKI 与 `admin.conf` 就绪后，把 `admin.conf` 及其引用的服务端 CA、admin 证书与私钥复制进 `pki/`，改写为包内相对路径，按 0700/0600 落盘并把属主对齐交换目录，最后写入含逐文件 SHA-256 的 `ready`，再删除 `request`。
3. CLI 校验路径不越界、文件哈希、证书与私钥配对及 server 地址后安装快照；mTLS 自检通过才写 `consumed` 并删除副本。

交换包只是副本，权威文件始终是 `<state>/control-plane/state/admin.conf`；任一步失败都不写 `consumed`，重跑从该步继续。信任边界是同机文件系统属主：目录归部署用户，容器 root 可写；凭据不进入日志、命令行参数或环境变量。

## 命令面

```text
kurrent [--credentials PATH] [--server URL] [--token T] <group> <verb> [args]
```

| 命令组 | 子命令 | 用途 |
| --- | --- | --- |
| `config` | `print init-defaults` / `print node-defaults` | 输出控制面或节点声明模板 |
| | `validate [--node] [--config PATH]` | 在组件镜像内按运行时 schema 校验 |
| | `show [--node] [--config PATH]` | 输出注入默认值后的生效声明 |
| | `status` | 运行态声明、configHash、dnsmasq 与证书漂移 |
| `init` | — | 首次部署事务：校验、状态根准备、启动、凭据交换、自检；失败回滚或可续 |
| `join` | — | 节点加入：生成或合并声明，收敛启动 Agent |
| `deployment` | `show [-o yaml\|env]` | 只读展示部署记录、仓库根、状态根与手工 compose 变量 |
| `reset` | `[--role control\|storage\|all] [--dry-run] [--purge [--backup PATH]] [--force]` | 分层拆除部署；默认保留系统盘与状态根，`--purge` 才删盘、清状态与用户凭据快照 |
| `host` | `check` | 只读宿主基线：监听面、Docker 暴露、防火墙、凭据权限、状态根与存储节点内核前置 |
| `token` | `create` / `list` / `revoke` | 签发、列出、吊销 bootstrap 与管理 token |
| `sessions` | `list` / `revoke` / `revoke-all` | 管理面会话台账与逐个/全部吊销 |
| `cert` | `keygen` / `issue` / `list` / `revoke` | 用户证书：本地生成 CSR、签发、列出、吊销 |
| | `components` / `revoke-component` | 存储节点组件证书：列出与吊销 |
| `credentials` | `install` / `show` / `remove` | 管理凭据用户级快照 |
| `agents` | `list` / `get` / `add` / `edit` / `remove` / `probe` | 存储 Agent 台账与能力探测 |
| | `nvmeof` 子命令组 | 存储节点 NVMe-oF 资源与操作记录管理 |
| `workers` | `list` / `get` | Worker 台账（只读） |
| | `credential show` / `set` / `revoke` | NVMe-oF 认证密钥的查看、轮换、吊销 |
| `ops` | `list` | 操作审计日志 |
| `version` | — | 输出版本号 |

## 控制面初始化

```bash
kurrent config print init-defaults > control_plane/kurrent.yaml
$EDITOR control_plane/kurrent.yaml
sudo kurrent config validate
sudo kurrent init --system
sudo kurrent config status
```

`init` 的行为：

- 预检 Docker/Compose v2、WebUI 构建产物、状态根与 `~/.kurrent` 的属主与可写性；
- 构建校验镜像并全量校验声明，失败不写盘；
- 在系统状态根 `/var/lib/kurrent`（root 0700）建立目录并种下 compose 挂载点，写入部署记录 `<state>/deployment.yaml` 为 `bootstrapping`；`--system` 同时把声明安装到 `/etc/kurrent/kurrent.yaml`；幂等生成状态根之外的 CA 主密钥（系统部署 `/etc/kurrent/ca-master.key`，root 0400；实验部署 `~/.config/kurrent/ca-master.key`，0600；已存在时不覆盖，缺失则生成 32 字节随机值），并以 `KURRENT_CA_MASTER_KEY_FILE` 只读挂载到控制面；
- 以固定项目名 `kurrent` 启动、重启控制面并等待 `/healthz`；启动失败回滚上一份声明并恢复运行；
- 等待一次性凭据交换，校验后安装到 `~/.kurrent`，以安装副本完成 mTLS `GET /whoami` 自检；
- 交换包消费后重启 dnsmasq 并核验其保持运行，部署记录转 `ready`；
- 幂等：修改声明后重跑即生效；移动仓库后重跑按记录复用状态根并重建容器。

`--config` 可指向其他声明文件，将其应用为控制面配置；`--state-dir` 指定状态根；`--system` 使用 `/var/lib/kurrent` 与 `/etc/kurrent`（要求 root）；`--adopt-state` 把仓库内旧状态迁移到状态根（先停旧编排、逐文件校验复制，成功后删除旧副本）。非 root 的实验部署必须显式给出 `--state-dir`，状态根位于家目录时还需 `--allow-home-state`。CA 主密钥可用 `KURRENT_CA_MASTER_KEY_FILE` 覆盖，但必须位于状态根之外。`reset --purge` 删除状态根与用户凭据快照，不删除状态根之外的主密钥；确认不再需要状态备份后再手工删除主密钥。

## 节点加入

```bash
# 控制面：签发绑定节点身份的 bootstrap token，输出完整 join 命令
kurrent token create --agent-id 3f2a9c1d8b7e --cp-url https://192.168.80.1 --storager-ip 192.168.80.10

# 节点：粘贴上一步输出的命令
kurrent join https://192.168.80.1 --token <token> --agent-id 3f2a9c1d8b7e --storager-ip 192.168.80.10
```

`--agent-id` 是节点身份，只接受 12 位小写十六进制。省略时由控制面在签发 bootstrap token 时分配；显式传入则绑定已有身份，用于恢复。`kurrent token create` 与 WebUI 都只消费响应返回的 `agent_id`。`--storager-ip` 仅写入输出的 join 命令，不随 token 请求提交；省略时输出占位符 `DATA_PLANE_IP`。

join 首次执行把身份写入节点状态根下的 `storager/state/agent.id`，之后重跑须与状态文件一致。昵称属于控制面台账，用 `kurrent agents edit <id> --remark <text>` 设置。

控制面入口是 origin 地址（可带反向代理路径）；误贴的 `/api/cp` 后缀会在写声明前自动去除。控制面入口为 IPv6 时必须加方括号（例如 `https://[fd00:80::1]`）。`--storager-ip` 写入 `spec.agent.storagerIp`（IPv4/IPv6 裸字面量，不得带 zone id、为 IPv4-mapped IPv6，也不得为回环、未指定、链路本地或组播地址）；nvmet 后端自动生成声明或声明未填该字段时必须提供，stgt/lio 可省略。

`join` 的行为：

- `storager/kurrent.yaml` 缺失时按模板生成，已存在时读入并同步控制面地址；
- 在节点状态根（缺省 `/var/lib/kurrent`，root；非 root 必须显式给出 `--state-dir`）下建立 `storager/{state,bootstrap,pki,logs,certs}`，写入身份 `state/agent.id` 与引导凭据 `bootstrap/agent.token`（0600）；
- 解析控制面信任锚并复制为 `certs/cp-ca.crt`：`--cp-ca` ＞ 同机控制面状态根中的 `control-plane/state/certs/server.crt` ＞ 已有节点副本；
- 以 `diskDir`、节点状态根与信任锚注入 compose 变量，以固定项目名 `kurrent-storage` 收敛启动 Agent；
- nvmet 后端预检内核模块、configfs 与 `tlshd >= 1.5.0`，未就绪时指路 `storager/nvmeof/host-prepare.sh`；
- 等待派生的 `nvmet-host` 凭据写出后重启该组件；
- 幂等，可重跑。

`--dir` 可指向仓库根或 `storager` 目录；`--state-dir` 指定节点状态根；`--cp-ca` 提供分机部署的控制面信任锚；`--storager-ip` 提供或覆盖数据面地址；`--adopt-state` 把仓库内旧节点状态迁移到状态根。默认 `diskDir` 位于 checkout 内时 join 会告警（移动仓库会连同盘镜像移动），需要固定位置时在声明中写仓库外绝对路径。

## 宿主检查

```bash
sudo kurrent host check                        # 角色按运行中的 compose 服务推断
sudo kurrent host check --role all             # 同机部署，或容器未启动时显式指定
kurrent host check --role storage              # 内核 nvmet 前置 / configfs / tlshd
sudo kurrent host check --role control -o json --strict
```

只读本地检查，不访问管理 API，控制面未启动时也可用。

两种角色都检查公共 TCP/UDP 监听（分别使用 `ss -lnt` 与 `ss -lnu`，覆盖 IPv4 与 IPv6）、Docker 守护进程 TCP 暴露与 ufw/nft/iptables/ip6tables 入站规则，端口白名单按角色与协议区分（control：TCP 22/53/80/443/4443，UDP 53/67/69/547；storage：TCP 22/4840/4421，无 UDP）。异常项带 `tcp` / `udp` 协议前缀。

- `control` 另查控制面容器暴露面、凭据权限、状态根（须在仓库外、0700、属主正确，且与部署记录一致）以及 CA 主密钥（存在、32 字节、权限 0400/0600、位于状态根之外）。
- `storage` 另查 nvmet / nvmet-tcp 模块、configfs 与 `tlshd`。
- `all` 取并集。

容器按 compose 服务标签识别，不依赖固定容器名。状态为 `ok` / `warn` / `fail` / `skip`；退出码 `0` 通过、`1` 有 FAIL、`2` 用法错误，`--strict` 把 SKIP 也计为失败。修复系统状态仍用 `sudo bash storager/nvmeof/host-prepare.sh`。

## 凭据签发

### bootstrap token

```bash
kurrent token create --agent-id 3f2a9c1d8b7e
kurrent token create --agent-id 3f2a9c1d8b7e --uses 20
kurrent token create --agent-id 3f2a9c1d8b7e --storager-ip 192.168.80.10
```

- 默认一次性、60 分钟（TTL 由控制面声明 `spec.pki.bootstrapTokenTtlMinutes` 决定）；
- 绑定 `agent_id`（12 位小写 hex），enroll 只接受同一身份；
- `--uses` 放开使用次数（1..1000，且不超过控制面 `spec.pki.bootstrapTokenMaxUses`，默认 100）；
- `--storager-ip` 把存储节点数据面地址写入输出的 join 命令（不随 token 请求提交）；省略时命令保留 `DATA_PLANE_IP` 占位符；
- 输出带控制面地址、节点 id 与数据面地址的 join 命令。

### 管理 token

```bash
kurrent token create --usage admin
kurrent token create --usage admin --scope readonly --ttl 24h
```

- 供脚本与 WebUI 登录；
- `--scope` 取 `admin` / `readonly` / `enroll`；
- 默认 24 小时；上限由控制面 `spec.auth.tokenMaxTtlHours` 决定（默认 720 小时）；
- 只存 SHA-256 摘要，明文只在签发响应中出现一次。

`token list` 列出未过期条目，`token revoke <token_id>` 删除条目并立即失效。`token_id` 是明文点号前的 6 位前缀（`token list` 或签发输出可查）；粘贴完整 token 会被拒绝，避免 secret 进入服务端访问日志。

## 证书

```bash
kurrent cert keygen alice --out ./certs
kurrent cert issue alice --csr ./certs/alice.csr --days 365
kurrent cert list
kurrent cert revoke alice --serial <hex>
kurrent cert components
kurrent cert revoke-component 3f2a9c1d8b7e
```

私钥只在本地生成，CSR 上送，私钥永不上传。`issue` 要求 CN 已在 `<state>/control-plane/state/kurrent.db 的 users 表` 登记。吊销会重签 CRL、reload nginx，并使该证书上的会话失效。组件吊销同时删除该节点的 bootstrap token；恢复时重新签发 token 并重跑 `join`。

## NVMe-oF 凭据

nvmet 建盘时控制面自动签发 DHHC-1 密钥。以下命令用于显式轮换与吊销：

```bash
kurrent workers credential show 0a1b2c3d4e5f
kurrent workers credential set 0a1b2c3d4e5f --generate
kurrent workers credential set 0a1b2c3d4e5f --secret-file /secure/dhhc1.key
kurrent workers credential revoke 0a1b2c3d4e5f
```

`--generate` 由控制面生成并设置新密钥（需管理 API 可达），不打印明文；已有密钥用 `--secret-file`（须 0600）或 `--secret-stdin` 传入，不接受命令行明文 `--secret`。`set` 输出逐 Agent 推送状态；未送达项由对账线程自动重试。吊销后设备下次引导被拒绝，既有数据面连接被踢断。

## 存储节点 NVMe-oF 资源

`kurrent agents nvmeof` 管理 nvmet 节点的卷、端口、subsystem、namespace、host、grant 与端口绑定，并读取期望与实际状态和操作记录。system 拥有的资源只读，恢复使用 `retry` 与 `kick`。

```bash
kurrent agents nvmeof show <agent-id> [-o table|json]
kurrent agents nvmeof retry <agent-id>
kurrent agents nvmeof volumes create <agent-id> --name NAME (--size SIZE | --master MASTER)
kurrent agents nvmeof volumes delete <agent-id> <name>
kurrent agents nvmeof ports create <agent-id> --port-id ID --trsvcid PORT [--traddr ADDR] [--adrfam ipv4|ipv6]
kurrent agents nvmeof ports delete <agent-id> <port-id>
kurrent agents nvmeof subsystems create <agent-id> <nqn>
kurrent agents nvmeof subsystems delete <agent-id> <nqn>
kurrent agents nvmeof subsystems kick <agent-id> <nqn>
kurrent agents nvmeof namespaces create <agent-id> <nqn> --nsid N --volume VOLUME
kurrent agents nvmeof namespaces delete <agent-id> <nqn> <nsid>
kurrent agents nvmeof hosts create <agent-id> --hostnqn NQN [--credential-source local|worker:ID] (--secret-file FILE | --secret-stdin | --generate [local only])
kurrent agents nvmeof hosts set-credential <agent-id> <hostnqn> (--secret-file FILE | --secret-stdin | --generate)
kurrent agents nvmeof hosts delete <agent-id> <hostnqn>
kurrent agents nvmeof grants add <agent-id> <nqn> <hostnqn>
kurrent agents nvmeof grants remove <agent-id> <nqn> <hostnqn>
kurrent agents nvmeof port-links add <agent-id> <port-id> <nqn>
kurrent agents nvmeof port-links remove <agent-id> <port-id> <nqn>
kurrent agents nvmeof adopt <agent-id> <kind> <id> [--credential-source local|worker:ID] [--secret-file FILE | --secret-stdin]
kurrent agents nvmeof discard <agent-id> <kind> <id>
kurrent agents nvmeof operations <agent-id> [--operation-id ID] [--resource-kind KIND] [--resource-id ID]
                                [--actor ACTOR] [--status STATUS] [--op OP] [--since N] [--limit N]
                                [--order asc|desc] [-o table|json]
```

host 密钥不接受命令行明文，使用 `--secret-file`、`--secret-stdin` 或 `--generate`（由控制面生成，需 API 可达，且仅适用于 `--credential-source local`）。写命令输出 `operation_id`、收敛状态与失败原因；状态为 `failed` 或 `partial` 时退出码为 1，期望状态保留并由控制面对账重试；`skipped` 视为无变更成功。节点上的未托管对象显示为 `foreign`，可 `adopt` 或 `discard`。

## 设备台账

```bash
kurrent devices set-mac 00:0c:29:b9:8b:2d 00:0c:29:b9:8b:2e
```

换网卡后把设备记录迁到新 MAC：TPM 身份、绑定与证明基线随记录保留，已绑定设备的 DHCP 投影同步重写。新旧 MAC 相同、参数缺失均按用法错误处理（退出码 2，不发起请求）。

## 输出与退出码

| 项 | 约定 |
| --- | --- |
| 默认输出 | 表格 |
| `-o json` | 原始 JSON，便于 jq 处理 |
| 空字段 | 以 `—` 占位 |
| 成功/帮助 | 退出码 0 |
| 运行失败 | 退出码 1，错误写入 stderr |
| 用法错误 | 退出码 2，打印该命令用法 |

位置参数与 `--key value`、`--key=value`、`--flag` 可任意混排。所有命令支持 `-h`/`--help`；未知标志、缺值、重复标志与多余位置参数均报用法错误。

## 常见错误

| 现象 | 排查 |
| --- | --- |
| `No management credentials found` | 先跑 `kurrent init`；或 `credentials install` 刷新快照；或显式给 `--server` + `--token` |
| mTLS 证书错误 | 凭据文件与服务端不匹配；重新执行 `kurrent init` 或 `credentials install` |
| `config validate` 失败 | 按报错修正声明；未知字段会被拒绝 |
| `init` 报状态根属主不符 | 按提示执行 `sudo chown -R "$(id -u):$(id -g)" <路径>`，不要以 root 重跑 |
| `init` 报旧布局状态 | 确认迁移后加 `--adopt-state` 重跑 |
| `init` 报 CA 主密钥权限或长度不符 | 主密钥须为 32 字节且权限 0400/0600、位于状态根外；不要为已有状态根重新生成，按 `host check` 提示修复或从备份恢复 |
| 控制面 `/healthz` 503 且日志报 CA 主密钥/CA 私钥错误 | 检查 `KURRENT_CA_MASTER_KEY_FILE` 与只读挂载；损坏或缺失的主密钥无法解密 CA 私钥，需从备份恢复主密钥，或重置状态根后重新 `kurrent init` |
| `join` 停在宿主预检 | 先跑 `kurrent host check --role storage` 定位，再按提示执行 `host-prepare.sh` |
| `join` 报缺少控制面信任锚 | 用 `--cp-ca` 提供控制面的 `server.crt`（见部署页分机步骤） |
| token 无效或已过期 | 重新 `token create`；确认 `--agent-id` 与节点状态文件 `<state>/storager/state/agent.id` 一致 |

## 接下来

- [部署](../setup/deployment.md)
- [日常运维](../tasks/operations.md)
- [配置参考](./configuration.md)
- [API 参考](./api/index.md)
