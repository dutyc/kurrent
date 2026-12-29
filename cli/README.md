# hexchora CLI

Hexchora 控制面命令行工具。仅一个第三方依赖（`gopkg.in/yaml.v3`，其余为标准库 `net/http` + `encoding/json`），单二进制分发，覆盖集群生命周期闭环：**`config print` 生成声明模板 → `init` 控制面初始化 → `token create` 签发引导凭据 → `join` 节点侧加入**。声明式配置（`yml` 是唯一输入，CLI 只负责校验与收敛启动——配置即声明、CLI 即工具）。

## 构建

```bash
mkdir -p bin
cd cli
go build -o ../bin/hexchora .   # 单二进制（约 9.6 MB）；版本号发版时注入，见下方
                               # 构建产物统一放仓库根 bin/，与源码分离

# 发版构建（版本号注入 + 交叉编译示例）：
#   go build -ldflags "-X main.version=v0.3.0" -o ../bin/hexchora .

# 可选：全局安装（此后任意目录直接用 hexchora 命令，部署指南即此形态）
sudo install -m 0755 ../bin/hexchora /usr/local/bin/hexchora
# 首次部署执行 hexchora init：它通过一次性交换把管理凭据安装到 ~/.hexchora，
# 全局二进制脱离仓库也能 mTLS 认证（见下方「配置」）
```

## 部署记录与状态根

运行时状态不在仓库内：台账、PKI、引导凭据与日志位于本机状态根，`hexchora init` 建立并维护。移动或改名 checkout 只改变代码位置，部署身份由部署记录维持。

- 状态根优先级：`--state-dir` ＞ `HEXCHORA_STATE_DIR` ＞ `/var/lib/hexchora`（仅 root）；非 root 必须显式给出路径。
- 部署记录：`<state>/deployment.yaml`（`HEXCHORA_DEPLOYMENT_FILE` 可覆盖，测试用）——固定项目名 `hexchora` / `hexchora-storage`、仓库根、状态根、角色与状态。
- 控制面声明：系统部署由 `hexchora init --system` 安装到 `/etc/hexchora/hexchora.yaml`（容器只读挂载）；实验部署使用仓库内 `control_plane/hexchora.yaml`。
- `hexchora deployment show` 输出记录；`-o env` 输出 `HEXCHORA_STATE_DIR`、`HEXCHORA_CONFIG_FILE`、`HEXCHORA_NODE_STATE_DIR`、`HEXCHORA_CP_CA_FILE` 等插值变量，供手工执行 `docker compose`。

```bash
hexchora deployment show                # 记录、仓库根、状态根
eval "$(hexchora deployment show -o env)"
docker compose ps
```

`hexchora reset` 按层拆除本机部署，默认保留数据：系统盘与状态根都不动。`--purge` 才删除被移除 Worker 的系统盘（母盘永不删除，目标节点不可达时该步失败），并清理本角色状态根与 `~/.hexchora` 快照；`--backup PATH` 先归档、备份失败则不删除。`--role control|storage|all` 限定范围（默认全部）：`control` 保留 Worker 与 Agent 台账，`storage` 只处理本机 Worker。台账非空或控制面不可达但本地状态仍在时须加 `--force`；`--dry-run` 只打印计划，不发控制面写请求、不改本地文件。某层失败仍继续后续层并在结束时汇总，任一步失败退出码为 1。

## 配置

```bash
# 方式一（推荐）：自动发现管理凭据——仓库内任意目录可用
cd /path/to/hexchora
hexchora agents list          # 部署记录指向的 <state>/control-plane/state/admin.conf [admin 证书 443 mTLS]

# 方式一b：脱离仓库（PATH 安装的二进制 / 异地执行）——hexchora init 安装的 ~/.hexchora 快照
hexchora credentials install  # 凭据轮换后刷新快照（自包含，可整包拷走）
hexchora agents list          # 任意目录可用

# 方式二：显式指定管理凭据文件或管理 token（也是环境变量回退项）
export HEXCHORA_CREDENTIALS=/path/to/admin.conf  # 省略时按部署记录/自动发现顺序定位
export HEXCHORA_CP_URL=https://<host>/api/cp     # 无管理凭据时须显式指定（配合 token）
export HEXCHORA_CP_TOKEN=<admin-token>           # hexchora token create --usage admin
hexchora agents list
```

- `--credentials` 管理凭据文件（admin 客户端证书走 443 mTLS；hexchora 原生扁平 YAML）
  ——发现顺序：`--credentials` ＞ `HEXCHORA_CREDENTIALS` ＞ 自动发现
- 自动发现（命中返回绝对路径）：① 部署记录指向的 `<state>/control-plane/state/admin.conf`
  （新布局的权威位置）；② 从当前目录**逐级上溯**旧布局 `control_plane/state/admin.conf`
  （未迁移的仓库内任意子目录仍可用）；③ 再退回可执行文件旁
  `<exe 目录>/../control_plane/state/admin.conf`（仓库布局 `bin/hexchora` → 仓库根）；
  ④ 垫底用户级快照 `~/.hexchora/admin.conf`（实时源在场时优先实时源，脱离仓库才吃快照）。
  都找不到时若无 `--server` 会直接报错并给出安装/连接指引；给出 `--server` + `--token`
  才走无凭据的 Bearer 通道——管理面只监听 unix socket，不再提供本机回环端口
- `hexchora credentials install`：把管理凭据**复制**为自包含快照 `~/.hexchora/`
  （重写证书键为 `pki/<文件名>` 相对路径 + `installed-from`/`installed-at` 溯源；
  目录 0700、文件 0600）——快照是复制而非跟随，**凭据轮换后重跑 install 刷新**；
  `credentials show` 查看生效凭据与快照状态；`credentials remove` 删除快照
- `--server` 控制面 API 根：有管理凭据时覆盖其中的 server 地址（远程管理员指向
  `https://<host>/api/cp`；凭据文件缺省 server 为 `https://127.0.0.1/api/cp`）；
  无管理凭据时没有默认值，必须显式给出并配合 `--token`
- `--token` 管理 token（`hexchora token create --usage admin` 产物；认证器链 Bearer）

## 命令

```text
hexchora [--credentials PATH] [--server URL] [--token T] <group> <verb> [args]

  agents list [--no-live] [-o table|json]    列出 Agent（含存活探测）
  agents get <id>                             查看单个 Agent
  agents add <id> --base-url URL [--role disk,cd] [--storager-ip IP] [--tags a,b] [--remark TEXT] [--disabled]
                                              <id> 为机器身份（12 位小写 hex）；描述性名称用 --remark
  agents edit <id> --base-url URL [...]       更新 Agent（全量覆盖，参数同 add；不带
                                              --remark/--tags 即清空对应字段）
  agents remove <id>                          删除 Agent 台账（含母盘标签）
  agents probe --base-url URL [--agent-id ID] 探测 Agent 能力（不落盘）
  token create [--usage bootstrap|admin] [--agent-id ID] [--cp-url URL]
               [--storager-ip IP] [--uses N] [--scope admin,readonly,enroll] [--ttl 24h]
                                              签发凭据：
                                              bootstrap（默认）引导 token——绑定节点
                                              身份（--agent-id 为 12 位小写 hex；省略时
                                              由控制面分配新身份，CLI 只消费响应返回的
                                              agent_id；join 不生成身份）；昵称归控制面台账，用 agents edit 设置；
                                              enroll 只接受该节点、默认一次性、
                                              60 分钟；--uses N 放开次数（1..1000，
                                              且不超过控制面 bootstrapTokenMaxUses，
                                              默认 100）；输出带地址、节点 id 与数据面地址
                                              的 join 命令（--storager-ip 省略时输出占位符）；
                                              admin 管理 token（认证器链 Bearer，
                                              供脚本与 WebUI 登录；--scope 收窄权限，
                                              --ttl 默认 24h，上限由控制面
                                              tokenMaxTtlHours 决定，默认 720h）
  token list [-o table|json]                  列出未过期 token 台账（不返回明文摘要；
                                              与 WebUI「凭据」页同源）
  token revoke <token_id>                     吊销 token：删除台账条目，
                                              立即失效、无法恢复（只传点号前的
                                              6 位 token_id，别粘贴完整 token）
  sessions list [-o table|json]               管理面会话台账（session_id = sha256(jti)）
  sessions revoke <session_id>                逐个吊销：删登记，下一请求立即失效
  sessions revoke-all                         全部下线：清空登记并递增 epoch
  cert keygen <cn> [--out DIR] [--force]      本地生成 RSA-2048 私钥与 CSR：写
                                              <DIR>/<cn>.key（0600）与 <cn>.csr，
                                              私钥永不上送（默认 DIR=.）
  cert issue <cn> --csr FILE [--days N] [--out DIR] [--force]
                                              把本地 CSR 交给 users CA 签发（用户须先在
                                              控制面用户目录登记），写 <DIR>/<cn>.crt
  cert list [-o table|json]                   列出 users CA 签发的证书（含吊销/过期）
  cert revoke <cn> [--serial HEX] [--reason REASON]
                                              吊销证书（--serial 只废一张，只踢绑定该
                                              证书的会话）：重签 CRL + reload nginx +
                                              踢会话，下一次 TLS 握手即拒绝
  cert components [-o table|json]             列出 agent / nvmet-host 的 nodes 域证书
                                              （含吊销/过期）
  cert revoke-component <agent_id> [--serial HEX] [--reason REASON]
                                              吊销组件证书：写 nodes CRL + reload nginx
                                              + 删除该节点的 bootstrap token
  credentials install | show | remove         管理凭据用户级快照：install 复制仓库
                                              admin.conf（含证书副本）到 ~/.hexchora，
                                              此后任意目录可运行 hexchora（凭据轮换后重跑
                                              install 刷新）；show 查看生效凭据与快照状态；
                                              remove 删除快照（仓库内凭据不受影响）
  config print init-defaults|node-defaults   输出声明模板（重定向为
                                              control_plane/hexchora.yaml 或
                                              storager/hexchora.yaml 后编辑）
  config validate [--node] [--config PATH] [--dir REPO]
  config show     [--node] [--config PATH] [--dir REPO]
                                              在组件镜像内按运行时 schema 全量校验 /
                                              输出生效声明（默认值已注入）；--node 或
                                              kind=NodeConfiguration 时校验节点声明
  config status                              运行态声明、configHash、dnsmasq.conf 与
                                              服务器证书漂移（经 443 管理面）
  init [--config PATH] [--dir PATH] [--state-dir PATH] [--adopt-state]
                                              首次部署事务：预检 → 校验声明 → 状态根准备 →
                                              固定项目启动 → 健康检查 → 一次性凭据交换 →
                                              安装 ~/.hexchora 并 mTLS 自检 → dnsmasq 核验；
                                              声明失败回滚，引导失败保留交换包可续
                                              （默认读 control_plane/hexchora.yaml；
                                              --config 指定其他声明文件则应用之；
                                              --adopt-state 迁移仓库内旧状态）
  deployment show [-o yaml|env]               只读展示部署记录、仓库根/状态根；env 输出
                                              手工 compose 所需的插值变量
  delete [control|storage] [--dry-run] [--purge [--backup PATH]] [--force]
                                              分层拆除部署：移除 Worker 目标、Agent 登记与
                                              compose 项目；默认保留系统盘与状态根，
                                              --purge 才删 Worker 系统盘（母盘不动）并清
                                              状态根与用户凭据快照
  join <cp-url> [--agent-id ID] [--config PATH] [--token T] [--dir PATH]
       [--state-dir PATH] [--cp-ca FILE] [--storager-ip IP] [--adopt-state]
                                              节点侧加入：
                                              声明 hexchora.yaml 缺失自动生成、已存在则读入并
                                              同步地址，收敛启动 agent（幂等可重跑）；
                                              --storager-ip 写入 spec.agent.storagerIp
                                              （nvmet 后端必填）；
                                              --agent-id 写入节点状态根下的
                                              storager/state/agent.id（token 绑定的节点身份，
                                              token create 输出的命令已携带；首次必填，
                                              重跑须与状态文件一致）；
                                              --cp-ca 提供分机部署的控制面信任锚
                                              （缺省取同机控制面状态根）；
                                              nvmet 后端预检宿主前置（内核模块 + configfs +
                                              tlshd >= 1.5.0），未就绪指路 nvmeof/host-prepare.sh
  host check [--role control|storage|all] [--dir REPO] [--state-dir PATH] [-o text|json] [--strict]
                                              只读宿主基线（本地执行，不访问管理面）：
                                              监听面、Docker 暴露面、防火墙与凭据权限；
                                              --role 缺省按运行中的 compose 服务推断，
                                              storage 角色与 join 共用内核模块 / configfs /
                                              tlshd 判定；exit 0 通过、1 FAIL、2 用法错误，
                                              --strict 把 SKIP 也计为失败
  workers list [-o table|json]                Worker 台账（只读）
  workers get <id>                            Worker 详情（JSON）
  workers credential show <id> [-o table|json] 查看 NVMe-oF 认证密钥与推送状态
  workers credential set <id> (--secret-file PATH | --secret-stdin | --generate)
                                              轮换认证密钥（不接受命令行明文；
                                              --generate 由控制面生成并设置新密钥，
                                              需 API 可达，不打印明文；固件经 /boot-vars 注入）。
                                              nvmet 建盘已自动签发，此处只用于显式轮换
  workers credential revoke <id>              吊销认证密钥（下次引导被拒绝；未送达由
                                              控制面对账自动重试）
  ops list [--limit N] [-o table|json]        操作审计日志（只读）
  version                                     输出版本号（发版构建 -ldflags 注入，如 v0.3.0）
```

位置参数与 `--key value` / `--key=value` / `--flag` 可任意混排（如 `agents add 0123456789ab --base-url https://x`）。
所有命令支持 `-h`/`--help`；未知标志、缺值、重复标志与多余位置参数均报用法错误。
退出码：`0` 成功/帮助，`1` 运行失败，`2` 用法错误。值以 `-` 开头时用 `--key=value` 或以 `--` 分隔位置参数。

## 控制面初始化

声明文件 `control_plane/hexchora.yaml` 即用户维护的权威配置（yml 是唯一输入）：

```bash
# 1) 生成带注释模板（与 hexchora.yaml.example 同源），编辑 spec.networking 的 interface 与至少一个地址族块（ipv4/ipv6；IPv6 启用时须填写 bootServerIp，自动并入服务器证书 SAN）
./hexchora config print init-defaults > control_plane/hexchora.yaml
$EDITOR control_plane/hexchora.yaml

# 2) 写盘前全量校验（组件镜像内与运行时同一 schema；未知字段/跨字段语义/策略上限）
sudo ./hexchora config validate
sudo ./hexchora config show   # 可选：查看注入默认值后的生效声明

# 3) 一条命令完成首次部署：预检 → 构建校验镜像 → 全量校验 → 状态根准备 →
#    固定项目启动/重启 → 等待 /healthz → 一次性凭据交换 → 安装 ~/.hexchora 并 mTLS 自检
#    → 重启 dnsmasq 并核验其保持运行
sudo ./hexchora init --system
#    → 幂等可重跑：改声明后重跑即生效；--config 指向其他路径 = 应用该声明为控制面配置
#    → 校验失败不写盘；启动失败自动回滚上一份声明并恢复运行，退出码非零
#    → 凭据交换或自检失败保留交换包与 bootstrapping 记录，修复后重跑从该步继续
#    → 移动 checkout 后在新位置重跑：复用记录中的状态根，--force-recreate 重建容器

# 4) 运行态核对：生效声明、configHash、dnsmasq.conf 与证书漂移
./hexchora config status
./hexchora deployment show
```

首次部署后管理凭据在 `~/.hexchora/admin.conf`（0600），实时服务端副本在 `<state>/control-plane/state/admin.conf`，系统状态根为 `/var/lib/hexchora`（root 0700）。仓库内旧布局（`control_plane/state`、`storager/state` 等）会拒绝继续，确认后加 `--adopt-state` 迁移。

**更新声明**：编辑 `control_plane/hexchora.yaml` → `config validate` → `init`。`serverCert` 的 SAN/天数变化默认只报告漂移（`config status`），设 `rotateOnChange: true` 才重签（TOFU 指纹变化，已入池设备需重新信任）。

## 一键加入流程

```bash
# 1) 控制面：签发绑定节点身份的 bootstrap token；输出带地址、节点 id 与数据面地址的 join 命令
./hexchora token create --agent-id 3f2a9c1d8b7e --cp-url https://192.168.1.10 --storager-ip 192.168.1.11
#    → hexchora join https://192.168.1.10 --token a1b2c3.0123456789abcdef --agent-id 3f2a9c1d8b7e --storager-ip 192.168.1.11
#    （省略 --agent-id 时由控制面分配 12 位小写 hex 新身份，join 命令携带返回的身份；
#      --storager-ip 省略时命令保留 DATA_PLANE_IP 占位；昵称归控制面台账，join 后用 agents edit 设置）

# 2) 节点（存储服务器上，仓库根目录执行）：
./hexchora join https://192.168.1.10 --token a1b2c3.0123456789abcdef --agent-id 3f2a9c1d8b7e --storager-ip 192.168.1.11
#    → storager/hexchora.yaml 缺失时按模板自动生成（url=命令地址、backend nvmet、
#      storagerIp=--storager-ip、advertiseUrl 推导、diskDir/nqnBase 默认），已存在则读入合并并同步地址
#      （非 forbid：手工编辑保留；--storager-ip 覆盖 storagerIp；yml 即 hexchora.yaml 后续可编辑）
#    → 节点状态根下 storager/state/agent.id + storager/bootstrap/agent.token（0600）；
#      控制面信任锚复制为 storager/certs/cp-ca.crt（--cp-ca 优先，其次同机控制面状态根）；
#      以 diskDir、节点状态根与信任锚注入 compose 变量并收敛启动 agent
#    → nvmet 后端先预检宿主前置（nvmet/nvmet-tcp 模块 + configfs 挂载）；未就绪报错
#      并指路 sudo bash storager/nvmeof/host-prepare.sh（幂等，含重启持久化）
#    仓库根以外执行用 --dir 指向仓库根或 storager 目录；分机首次 join 加 --cp-ca

# 3) 验证：
./hexchora agents list
```

预置声明（可选）：`hexchora config print node-defaults > storager/hexchora.yaml` 生成带注释模板后编辑（改 backend/diskDir/advertiseUrl/storagerIp 等），再执行 join——join 读入并更新，手工字段保留；nvmet 后端的 storagerIp 不可留空。身份不在声明里，模板无需留空字段；单独校验用 `hexchora config validate --node`（仓库内执行，使用 storager-agent 镜像）。

要点：

- bootstrap token 为**绑定节点身份**的引导凭据（`<6位>.<16位>`，控制面只存 sha256 摘要）：签发时指定 `--agent-id`（只接受 12 位小写 hex，与盘 os_tag 同构；省略时由控制面分配新身份，CLI 只消费响应返回的 `agent_id`；join 不生成身份），enroll 只接受同一身份；join 首次执行把身份写入节点状态根下的 `storager/state/agent.id`，重跑须与之一致；控制面地址由 join 命令携带（同步进声明 `spec.controlPlane.url`）
- token **默认一次性**（TTL 60 分钟、上限 24 小时）：使用额度在签发前原子占用、签发失败退回；批量引导用 `--uses N`（1..1000，且不超过控制面 `bootstrapTokenMaxUses`，默认 100）显式放开。每次 `token create` 都是新签，旧 token 到期自然失效、也可随时 `token revoke <token_id>` 吊销（删条目即失效，Bearer 校验无缓存）；token 不进 yml（引导凭据在独立文件 `<state>/storager/bootstrap/agent.token`）
- 管理 token 用 `--scope`（`admin` 默认 / `readonly` 只读 / `enroll` 仅签发引导 token）与 `--ttl`（默认 24h；上限由控制面 `tokenMaxTtlHours` 决定，默认 720h）收窄权限与寿命；台账记录 `last_used_at`，列表与 WebUI 可对照使用情况
- `nvmet-host` 组件凭据**不手工签发**：agent enroll 上报 `backend=nvmet` 时控制面派生随响应下发，agent 落盘节点状态根下的 `storager/bootstrap/nvmet-host.token` 供其引导（能力上报驱动，签发不预知后端）
- nvmet 后端 join 在 agent 收敛启动后等待上述派生凭据重新写出（默认 60 秒），再自动重启 `nvmet-host`。组件证书被吊销后，签发新 bootstrap token（`hexchora token create` 或 WebUI「证书」→「恢复」）并重跑 join 即完成恢复——旧证书无需手工删除
- nvmet 后端节点**宿主前置**：内核 nvmet target 无法容器化（4421 数据面在宿主），`hexchora join` 预检内核模块（nvmet / nvmet-tcp）、configfs 挂载与 tlshd 版本——未就绪即报错并指路 `sudo bash storager/nvmeof/host-prepare.sh`（幂等，含重启持久化：模块写 `/etc/modules-load.d`、configfs 写 `/etc/fstab`）；只读诊断用 `hexchora host check --role storage`；声明 `spec.agent.diskDir` 盘目录 join 自动创建
- enroll 自动登记时携带 `base_url`（声明 `spec.agent.advertiseUrl`，默认推导 `https://<cp-host>:4840`）与能力标签；昵称不随引导写入，注册后在 WebUI 或 `agents edit` 设置；特殊场景（NAT 等）编辑声明覆盖

## 宿主检查

`hexchora host check` 是只读宿主基线：在本机执行，控制面未启动时也可用，不访问管理 API。

```bash
sudo hexchora host check                    # 角色按运行中的 compose 服务推断
sudo hexchora host check --role all         # 同机部署，或容器尚未启动时显式指定
hexchora host check --role storage          # 只查内核 nvmet 前置 / configfs / tlshd（无需 root）
sudo hexchora host check --role control -o json --strict
```

- 公共 TCP/UDP 监听、Docker 守护进程 TCP 暴露与防火墙规则（ufw、nft、iptables、ip6tables，按声明的地址族判定）对两种角色都检查，端口白名单按角色区分（control：TCP 22/53/80/443/4443、UDP 53/67/69/547；storage：TCP 22/4840/4421），监听表同时识别 IPv4 与 IPv6（`[::]`、宿主 IPv6 绑定），回环监听不参与判定。`control` 另查控制面容器暴露面、凭据权限、状态根（须在仓库外、0700、属主正确并与部署记录一致；`--state-dir` 可指定待检状态根）；声明 IPv6 时另查 `bootServerIp` 在接口上的分配、全局或接口级 IPv6 forwarding（按需告警，不强制全局）与渲染后 `dnsmasq.conf` 的 RA/DHCPv6/option6/TFTP 配置（未渲染时 SKIP）。`storage` 另查 nvmet / nvmet-tcp 模块、configfs 挂载、tlshd 版本与服务状态；`all` 取并集。
- 容器按 compose 服务标签识别（`hexchora-control-plane`、`hexchora-nginx`、`storager-agent`、`nvmet-host` 等），不依赖固定容器名或 compose project name。
- 状态为 `ok` / `warn` / `fail` / `skip`：`warn` 不阻断但出现在摘要；非 root 时防火墙检查为 `skip`，`--strict` 把 `skip` 计为失败。
- 退出码沿用 CLI 约定：`0` 通过，`1` 有 FAIL（或 `--strict` 下有 SKIP），`2` 用法错误。
- 检查只读；修复系统状态仍用 `sudo bash storager/nvmeof/host-prepare.sh`。

## NVMe-oF 认证凭据

密钥在 **nvmet 节点上建系统盘时由控制面自动签发**（单盘与批量同一语义，批量 N 台一次到位），
无需逐台手工设置。以下命令用于**显式轮换 / 吊销**：

```bash
# 轮换：由控制面生成（32 字节随机 + CRC32，DHHC-1 契约）并设置新密钥，需 API 可达，不打印明文
hexchora workers credential set 0a1b2c3d4e5f --generate
#    → 输出逐 Agent 推送状态：已送达 / 部分生效（节点 TLS 未就绪） / 未送达（对账线程自动重试）

# 已有密钥轮换：从文件或 stdin 读取（不接受 --secret 命令行明文——会进进程列表与 shell 历史）
hexchora workers credential set 0a1b2c3d4e5f --secret-file /secure/dhhc1.key   # 文件须 0600
printf '%s\n' "$KEY" | hexchora workers credential set 0a1b2c3d4e5f --secret-stdin

hexchora workers credential show 0a1b2c3d4e5f       # 密钥哈希前缀 + 推送状态（-o json 原始返回）
hexchora workers credential revoke 0a1b2c3d4e5f     # 吊销（轮换 = 再 set 一次即可）
```

- 密钥明文只存在于控制面密钥库与推送链路（Agent 缓存 → configfs），CLI/WebUI 不保存、不打印
- 推送结果落状态台账（`state/hexchora.db` 的 credential_pushes 表），控制面对账线程（默认 60s）重放未送达项：
  轮换失败不会出现「boot-vars 新钥、configfs 旧钥」的引导失配，吊销失败不会旧钥滞留
- 凭据 opt-in 已随「建盘即签发」收窄：nvmet 建盘必已签发密钥，无密钥不推送的分支实际只剩
  非 nvmet 后端的盘（DHHC-1 不适用，推送只会得 `n/a`）——Agent 离线时不出现虚假「同步失败」
- 静态存储口径（2026-10-05 裁定）：四处明文（控制面 `credentials` 表、Agent 缓存（含派生的 TLS PSK，均 0600）、
  存储节点 configfs `dhchap_key`、存储节点内核 `.nvme` keyring）不引入应用层加密，边界责任在部署方
  （磁盘/宿主持久化加密、root 访问边界）
- 数据面加密默认开启（NVMe/TCP TLS 1.3，存储节点单口 `4421`）：PSK 由认证密钥派生、随 `/boot-vars`
  下发（`nvmeof_tls_psk`/`nvmeof_tls_port`），iPXE 固件引导段与内核段共用本口、全程加密；
  `nvmeof-tls-*` 不满足条件（未绑定 / 无密钥 / 非 nvmet / 数据面端口未就绪）时整个引导变量不下发，
  控制面拒绝引导并记审计——无明文回退

## 输出

- 默认表格（`-o table`）；`-o json` 输出原始 JSON（便于 jq 管道）
- 空字段以 `—` 占位
- 帮助：每个命令支持 `-h`/`--help`；`hexchora help [group [verb]]` 查看同一份文本
- 退出码：`0` 成功/帮助；`1` 运行失败；`2` 用法错误（未知/重复/缺值标志、非法参数）

## 测试与回归

```bash
mkdir -p ../bin && go vet ./... && go build -o ../bin/hexchora .
# 全量回归（仓库根）：
.venv-linux/bin/python -m pytest tests/ -q
```
