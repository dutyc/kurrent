# 配置参考

Kurrent 有两份权威声明：控制面配置与节点配置。二者都使用 `kurrent.io/v1`，由组件内的 Pydantic 模型校验；CLI 调用的校验镜像与运行时加载的是同一份 schema。

- 控制面：仓库内 `control_plane/kurrent.yaml` 是源声明；`kurrent init --system` 把它安装到 `/etc/kurrent/kurrent.yaml`，容器只读挂载该文件。`kind: ControlPlaneConfiguration`
- 节点：`storager/kurrent.yaml`，`kind: NodeConfiguration`

模板由 `kurrent config print init-defaults` 与 `kurrent config print node-defaults` 生成，与仓库中的 `.example` 文件同源。运行时文件不入库。

## 校验语义

| 语义 | 行为 |
| --- | --- |
| 未知字段 | 拒绝；字段拼写错误不会静默忽略 |
| 必填字段 | 缺失即失败 |
| 默认值 | 校验时注入，`config show` 展示生效形态 |
| 跨字段约束 | 网段、TTL 上限、证书天数等在同一模型内校验 |
| 协议常量 | nonce TTL、超时等留在代码，不进入声明 |
| 部署事实 | 容器内路径、监听地址、凭据文件不属于声明 |

校验发生在写盘之前。声明错误会在 `kurrent init` / `kurrent join` 阶段暴露，不会等到容器启动才失败。

## 控制面配置

### 根字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `apiVersion` | string | 是 | 固定 `kurrent.io/v1` |
| `kind` | string | 是 | 固定 `ControlPlaneConfiguration` |
| `metadata.name` | string | 是 | 控制面名称，1–63 字符，小写字母、数字、点或短横线 |
| `spec` | object | 是 | 见下 |

### `spec.networking`（必填）

PXE 部署网络声明，也是 `dnsmasq.conf` 与 nginx 监听片段（`pki/nginx/listen-{http,https,boot}.conf`）的唯一权威来源。

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `interface` | string | 是 | 1–15 字符，不含空白 | dnsmasq 绑定的网卡 |
| `ipv4` | object | 否 | 见下 | 同一接口的 DHCPv4 配置 |
| `ipv6` | object | 否 | 见下 | 同一接口的 DHCPv6 与 RA 配置 |

`ipv4` 与 `ipv6` 至少声明一个；未声明的地址族不生成该地址族的地址池、引导选项或对应 nginx `listen` 行。仅声明 IPv4 时，dnsmasq 保留 `dhcp-range=::,static` 占位以禁用动态 DHCPv6，只提供 IPv4 服务；仅声明 IPv6 时不生成 IPv4 地址池或引导选项，只提供 DHCPv6 与 RA。任一地址族块都可省略，但不能显式写 `null`；旧平铺字段（直接写在 `networking` 下的 `subnet`、`dhcpRange`、`gateway`、`dns`）会被 schema 拒绝。

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `ipv4.subnet` | string | 是 | IPv4 CIDR，不得落入或覆盖回环、未指定、链路本地或组播网段 | IPv4 服务网段 |
| `ipv4.dhcpRange` | string | 是 | `start,end`，均在网段内，`start <= end`，不含网络/广播地址，端点不得为保留地址 | DHCPv4 地址池 |
| `ipv4.gateway` | string | 是 | IPv4，位于网段内，不得为网络/广播或保留地址 | DHCP option 3 |
| `ipv4.dns` | string | 是 | IPv4，不得为保留地址 | DHCP option 6 |

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `ipv6.subnet` | string | 是 | IPv6 CIDR，不得带 zone id，不得覆盖 IPv4-mapped 网段 `::ffff:0:0/96`，不得与保留前缀重叠 | IPv6 服务网段 |
| `ipv6.dhcpRange` | string | 是 | `start,end`，均为 IPv6 且在网段内，`start <= end`，不含网段网络地址、保留地址、zone id 或 IPv4-mapped IPv6 地址 | DHCPv6 地址池 |
| `ipv6.dns` | string | 是 | IPv6，不得带 zone id、为 IPv4-mapped IPv6，或为链路本地、未指定、组播、回环地址 | DHCPv6 DNS |
| `ipv6.bootServerIp` | string | 是 | 网段内的单个 IPv6 地址，不得为网段网络地址、不得位于 DHCP 地址池内或为保留地址；拒绝 CIDR、zone id 与 IPv4-mapped 地址 | 控制面 IPv6 地址；自动并入服务器证书 SAN |

`ipv6.bootServerIp` 是控制面在 IPv6 网段中的地址，也是 IPv6 引导 HTTPS、`/boot/ipxe` 脚本与 nginx IPv6 监听使用的引导入口。声明存在 `ipv6` 块时，生效证书 SAN 自动追加 `IP:<bootServerIp>`（去重，保留 `spec.serverCert.san` 的其余条目），443 管理证书、4443 引导叶证书与 HTTP→HTTPS 重定向允许列表同步使用该生效值；声明的 `spec.serverCert.san` 本身保持不变，也不需要重复列出该地址。默认路由由 dnsmasq 的 RA 通过接口链路本地地址通告，因此该块不提供独立网关字段。

存在 `ipv6` 块时，dnsmasq 提供 RA、DHCPv6 地址池与 DHCPv6 option 59 引导文件 URL：UEFI PXE 默认得到 `tftp://[<bootServerIp>]/snponly.efi`，`boot_firmware=full` 得到 `tftp://[<bootServerIp>]/ipxe.efi`，iPXE 用户类得到 `https://[<bootServerIp>]:<端口>/boot/ipxe`。

### `spec.pki`

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `bootstrapTokenTtlMinutes` | `60` | 1–1440 | bootstrap token 默认 TTL |
| `bootstrapTokenMaxTtlMinutes` | `1440` | 1–1440 | 可签发的最大 TTL，且不小于默认值 |
| `bootstrapTokenMaxUses` | `100` | 1–1000 | 单个 token 的最大使用次数 |
| `componentCertDays` | `90` | 1–3650 | 组件证书有效期 |
| `renewThreshold` | `0.2` | (0, 1] | 剩余有效期低于该比例时触发续签 |
| `crlRefreshHours` | `12` | 1–167 | 组件 CRL 重签周期；应小于 CRL 的 `nextUpdate` |

### `spec.serverCert`

nginx 443 管理证书；其生效 SAN 同时用于 4443 引导叶证书与 HTTP→HTTPS 重定向。

生效 SAN 由声明值与 `spec.networking` 的地址族推导：`san` 非空时取声明条目；`san` 为空且声明了 `ipv4` 时默认 `IP:127.0.0.1,DNS:localhost`；声明了 `ipv6` 时追加 `IP:<ipv6.bootServerIp>`（去重）。因此 IPv4-only 默认包含回环与 localhost，IPv6-only 默认只包含 `bootServerIp`，双栈默认三者都有。

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `san` | `""`（空） | 非空时至少一项，不可重复 | 逗号分隔的 `IP:` / `DNS:` 条目；IP 项拒绝 zone id 与 IPv4-mapped IPv6 |
| `days` | `3650` | 1–36500 | 443 管理证书有效期 |
| `rotateOnChange` | `false` | — | 443 管理证书在声明变化时是否自动重签；不改变设备信任的 boot CA |

443 管理证书的 SAN 或天数变化默认只报告漂移，`rotateOnChange: true` 才会自动重签。4443 引导叶证书不使用 `rotateOnChange`：生效 SAN 变化、剩余有效期不足 30 天或 boot CA 更换时，按当前 boot CA 自动重签并重载 nginx。设备信任的是 boot CA，叶证书重签不需要重新入池。

### `spec.boot`

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `defaultArch` | `x86_64` | 字母、数字、下划线 | 默认引导架构 |
| `menuTimeoutMs` | `5000` | ≥ 0 | 菜单自动选择超时（毫秒） |
| `autoBootTimeoutMs` | `1` | ≥ 0 | 无默认盘时重启等待超时（毫秒） |

### `spec.auth`

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `sessionTtlHours` | `12` | 1–168 | 管理面会话有效期 |
| `adminCertDays` | `365` | 1–3650 | 管理员证书默认有效期，不超过 `userCertDaysMax` |
| `userCertDaysMax` | `3650` | 1–36500 | 用户证书可签发的最大有效期 |
| `tokenTtlHours` | `24` | 1–8760 | 管理 token 默认 TTL，不超过 `tokenMaxTtlHours` |
| `tokenMaxTtlHours` | `720` | 1–8760 | 管理 token 最大 TTL |

### `spec.registration`

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `windowMaxTtlMinutes` | `60` | 1–1440 | 部署注册窗口单次可开启的最大时长 |
| `windowMaxDevices` | `1000` | 1–100000 | 单个窗口可放行的最大设备数 |

部署注册窗口本身是运行时状态，只在部署期短开；声明只约束上限。

### `spec.credentials`

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `rotationHours` | `24` | 0–8760 | DHHC-1 定期轮换周期（小时）；`0` 关闭 |
| `reconcileIntervalSeconds` | `60` | 0–86400 | 凭据推送对账周期；`0` 关闭 |

### `spec.crypto`

算法允许集与 TLS 策略；默认值等于既有行为。管理面 443 与引导面 4443 分档；签名策略约束 CA 生成与叶证书签发（用户、组件、管理端），已签发证书不受影响。

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `tls.management.minVersion` | `1.2` | `1.2` / `1.3` | 443 的最低 TLS 版本 |
| `tls.management.kexGroups` | `[]` | OpenSSL 组名 | 空列表沿用库默认；非空渲染为 `ssl_conf_command Groups` |
| `tls.management.hybridRequired` | `false` | | 开启时要求 TLS1.3 且列表含 ML-KEM 组 |
| `tls.boot.*` | 同管理面 | | 4443 独立分档，避免收紧管理面影响网络引导 |
| `signatures.caKeys` | `[rsa-3072]` | | 新建 CA 的密钥类型；已有 CA 不因声明改变 |
| `signatures.leafKeys` | `[rsa-2048, ecdsa-p256]` | | 签发接受的 CSR 密钥；自动生成的密钥取首项 |
| `signatures.hashes` | `[sha256]` | `sha256` / `sha384` | 签发与 CRL 摘要，取首项 |
| `signatures.deprecate` | `[]` | `{algorithm, at}` | 到期后仍留在允许集时启动告警 |

渲染结果写入 `<state>/control-plane/state/pki/nginx/tls-management.conf` 与 `tls-boot.conf`，nginx 只读挂载；`GET /config` 的 `derived.crypto` 报告片段是否与声明一致。

### `spec.agentTimeoutSec`

| 字段 | 默认值 | 范围 | 说明 |
| --- | --- | --- | --- |
| `agentTimeoutSec` | `10` | (0, 600] | 控制面调用存储 Agent 的超时（秒） |

### 完整示例

```yaml
apiVersion: kurrent.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: kurrent-cp
spec:
  networking:
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
    # 可选：同一接口再启用 DHCPv6 与 RA；只跑 IPv6 时删去 ipv4 块
    # ipv6:
    #   subnet: fd00:80::/64
    #   dhcpRange: fd00:80::100,fd00:80::200
    #   dns: fd00:80::1
    #   bootServerIp: fd00:80::2
  pki:
    bootstrapTokenTtlMinutes: 60
    bootstrapTokenMaxTtlMinutes: 1440
    bootstrapTokenMaxUses: 100
    componentCertDays: 90
    renewThreshold: 0.2
    crlRefreshHours: 12
  serverCert:
    san: ""
    days: 3650
    rotateOnChange: false
  boot:
    defaultArch: x86_64
    menuTimeoutMs: 5000
    autoBootTimeoutMs: 1
  auth:
    sessionTtlHours: 12
    adminCertDays: 365
    userCertDaysMax: 3650
    tokenTtlHours: 24
    tokenMaxTtlHours: 720
  registration:
    windowMaxTtlMinutes: 60
    windowMaxDevices: 1000
  credentials:
    rotationHours: 24
    reconcileIntervalSeconds: 60
  agentTimeoutSec: 10
```

## 节点配置

### 根字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `apiVersion` | string | 是 | 固定 `kurrent.io/v1` |
| `kind` | string | 是 | 固定 `NodeConfiguration` |
| `spec` | object | 是 | 见下 |

节点声明没有 `metadata` 块。节点身份（12 位小写十六进制，与盘 `os_tag` 同构）由控制面在签发 bootstrap token 时分配，join 写入 `storager/state/agent.id`，两个组件容器只读挂载。

身份同时是控制面登记键与组件证书 CN，由 bootstrap token 绑定，不应手工改写；昵称属于控制面台账，用 WebUI 或 `kurrent agents edit` 设置。

### `spec.agent`

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `backend` | string | 否 | `nvmet` / `stgt` / `lio`，默认 `nvmet` | 数据面后端 |
| `advertiseUrl` | string | 否 | 绝对 http(s) URL，可空；不含 userinfo、query 与 fragment，IPv6 主机必须加方括号 | 控制面可达的 Agent 地址（Agent 以宿主网络直接监听 4840）；首次 enroll 时写入登记表，之后改地址在控制面经 `PUT /agents/{id}` 操作 |
| `storagerIp` | string | nvmet 必填；stgt/lio 可空 | IPv4 或 IPv6 字面量，不得带 zone id、为 IPv4-mapped IPv6，或为回环、未指定、链路本地、组播地址 | 数据面地址；地址族决定该节点受保护数据面端口绑定 `0.0.0.0` 或 `::`。`backend` 为 `nvmet` 时必填（`join` 用 `--storager-ip` 写入），否则声明校验失败；自动登记要求可解析为 IP（`advertiseUrl` 为主机名时必须提供，否则 enroll 400） |
| `diskDir` | string | 是 | 宿主绝对路径 | 盘镜像目录；join 以 `KURRENT_DISK_DIR` 注入 compose 挂载源 |
| `nqnBase` | string | 是 | `nqn.<yyyy-mm>.<reverse-domain>` | Host NQN 与盘 NQN 的命名域 |

### `spec.controlPlane`

| 字段 | 类型 | 必填 | 约束 | 说明 |
| --- | --- | --- | --- | --- |
| `url` | string | 是 | 绝对 http(s) URL；IPv6 主机必须加方括号，不含 userinfo、query 与 fragment | 组件 enroll / renew 的 mTLS 连接目标 |

### 完整示例

```yaml
apiVersion: kurrent.io/v1
kind: NodeConfiguration
spec:
  agent:
    backend: nvmet
    advertiseUrl: https://192.168.80.10:4840
    storagerIp: 192.168.80.10
    diskDir: /storager_img
    nqnBase: nqn.2026-07.com.kurrent
  controlPlane:
    url: https://192.168.80.1
```

IPv6 地址在 URL 中加方括号（例如 `https://[fd00:80::2]`、`https://[fd00:80::3]:4840`），`storagerIp` 保持裸地址。

## 应用与核对

### 控制面

```bash
kurrent config print init-defaults > control_plane/kurrent.yaml
$EDITOR control_plane/kurrent.yaml
sudo kurrent config validate
sudo kurrent config show     # 注入默认值后的生效形态
sudo kurrent init --system   # 安装到 /etc/kurrent、启动并等待健康检查
sudo kurrent config status   # configHash、派生文件与证书漂移
```

`init` 是幂等的：修改仓库内声明后重跑即生效，系统部署会同步更新 `/etc/kurrent/kurrent.yaml`。校验失败不写盘；启动失败会回滚上一份声明并恢复运行，退出码非零。

### 节点

```bash
kurrent config print node-defaults > storager/kurrent.yaml
$EDITOR storager/kurrent.yaml
sudo kurrent config validate --node
sudo kurrent join https://<control-plane> --token <token> --agent-id <agent_id> --storager-ip <data-plane-ip>
```

`join` 在声明缺失时按模板生成，已存在时读入并同步控制面地址；`--storager-ip` 写入 `spec.agent.storagerIp` 并覆盖声明中的值，nvmet 后端首次生成声明或声明未填该字段时必须提供。首次执行写入节点身份 `storager/state/agent.id`（`--agent-id` 必须提供，之后重跑须与状态文件一致）。节点声明错误在写盘前失败，不会等到容器启动才暴露。

## configHash 与漂移

控制面的 `configHash` 是对注入默认值后的生效声明做规范化 JSON（排序键、紧凑分隔符）再取 SHA-256。它用于确认运行态加载的是哪一份声明，不包含运行时设置。

派生与漂移：

| 对象 | 来源 | 漂移处理 |
| --- | --- | --- |
| `dnsmasq.conf` | `spec.networking` | 启动时重新生成；`config status` 报告差异 |
| nginx 监听片段 | `spec.networking` | 启动时按声明的地址族与端口重新生成 `listen-{http,https,boot}.conf`，nginx 热加载 |
| 服务器证书 | `spec.serverCert` | 443 管理证书默认只报告；`rotateOnChange` 开启后重签；4443 引导叶证书按生效 SAN 自动重签 |
| 组件 PKI | `spec.pki` | 启动时校验；缺失或损坏导致健康检查失败 |
| TLS 片段 | `spec.crypto` | 启动时重渲染；`GET /config` 报告漂移 |

部署注册窗口、TPM 证明强制开关等运行时设置存放于 `state/kurrent.db 的 kv_settings 表`，不进入声明，也不参与 `configHash`。

## 环境变量

| 变量 | 作用 | 范围 |
| --- | --- | --- |
| `KURRENT_CONFIG_FILE` | 声明文件的宿主路径；CLI 注入 compose，容器内覆盖进程读取路径 | 控制面与节点；测试注入用 |
| `KURRENT_CA_MASTER_KEY_FILE` | CA 主密钥的宿主路径；CLI 注入 compose 并只读挂载到容器，必须位于状态根之外 | 控制面部署 |
| `KURRENT_CP_CA_MASTER_KEY_FILE` | 容器内 CA 主密钥路径（默认 `/run/secrets/ca-master.key`） | 控制面进程 |
| `KURRENT_CP_INSECURE` | 开发模式放行所有请求 | 仅本地开发，生产禁用 |
| `KURRENT_CP_OPENAPI` | 开启 OpenAPI 文档端点 | 默认关闭 |
| `KURRENT_CP_ALARM_WEBHOOK` | 告警外投 URL | 可选 |
| `KURRENT_CP_CREDENTIAL_ROTATION_HOURS` | 临时覆盖轮换周期（小时） | 运维与测试 |
| `KURRENT_CP_CREDENTIAL_RECONCILE_INTERVAL` | 临时覆盖对账周期 | 运维与测试 |
| `KURRENT_CP_CRL_REFRESH_INTERVAL` | 临时覆盖 CRL 重签周期 | 运维与测试 |
| `KURRENT_CP_AUDIT_MAX_ROWS` | 审计表保留行数上限（默认 500000，≤0 关闭行数裁剪） | 运维 |
| `KURRENT_CP_AUDIT_RETENTION_DAYS` | 审计表保留天数上限（默认 365，≤0 关闭时间裁剪） | 运维 |

声明是策略的缺省来源；后台任务与审计窗口的环境变量只作临时覆盖。容器内路径与监听地址由 compose 固化，不属于声明。

## 接下来

- [声明式配置](../concepts/configuration.md)
- [日常运维](../tasks/operations.md)
- [CLI 参考](./cli.md)
- [API 参考](./api/index.md)
- [术语表](./glossary.md)
