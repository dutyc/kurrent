---
title: "Agent 与存储"
---

# Agent 与存储

存储节点以 Agent 注册。Agent 台账、母盘标签、LUN/target 与母盘清单端点如下。

## GET /agents

### 说明

列出 `state/kurrent.db 的 agents 表` 里配置的 Agent。默认会实时访问 Agent 的 `/healthz` 和 `/capabilities`。

`health` 三态：

- `ok`：健康。
- `degraded`：agent 在线但数据面未就绪——nvmet 后端为宿主服务不可达或 configfs 未就绪，具体原因见 `error` 字段。
- `error`：agent 不可达或能力探测失败。

`live=false` 时不探测、无 `health` 字段。

身份分层：`id` 为机器身份，只接受 12 位小写十六进制（与盘 `os_tag` 同构；由控制面在签发 bootstrap token 时分配、join 写入节点状态根下的 `storager/state/agent.id`，enroll 自动登记；手工登记见本节）。`remark` 为备注（人类识别用，昵称归控制面台账，WebUI 卡片展示、编辑表单或通过「更新 Agent」修改）。

### Query 参数

| 参数 | 必填 | 默认值 | 说明 |
|---|---:|---|---|
| `live` | 否 | `true` | 是否实时探测 Agent 状态与能力 |

### curl

实时探测：

```bash
curl -s "$BASE_URL/agents?live=true" \
  -H "Authorization: Bearer $TOKEN"
```

只看配置，不探测：

```bash
curl -s "$BASE_URL/agents?live=false" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回示例

```json
[
  {
    "id": "a1b2c3d4e5f6",
    "base_url": "https://10.0.0.11:4840",
    "role": {
      "disk": true,
      "cd": false
    },
    "enabled": true,
    "tags": ["storage"],
    "remark": "主存储节点",
    "health": "ok",
    "capabilities": {
      "backend": "nvmet",
      "cd": false,
      "persistent": "host-native configfs (nvmet-host service)",
      "configfs": "/sys/kernel/config/nvmet",
      "port": {
        "port_id": 1,
        "trtype": "tcp",
        "trsvcid": "4421",
        "tsas": "tls1.3",
        "ready": true
      },
      "base_nqn": "nqn.2026-07.com.kurrent",
      "fs_type": "btrfs",
      "clone": "reflink (FICLONE; xfs requires the reflink feature enabled) -> shutil.copy fallback",
      "empty_disk": "truncate (sparse)"
    }
  }
]
```

---

## POST /agents

### 说明

注册新 Agent：写入 `state/kurrent.db 的 agents 表`，注册后立即生效（建盘/挂载调度即会纳入该 Agent）。同一 `id` 重复注册返回 `409`。

**推荐流程**：先在 WebUI（或 `POST /agents/probe`，见本节）填写 API 地址并探测，自动获取角色 / 标签 / 数据面地址等参数，确认后调用本接口完成注册；也可直接全参数提交。

### 请求体字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `id` | 是 | 机器身份：12 位小写十六进制；昵称写 `remark` |
| `base_url` | 是 | Agent 控制面 API 地址；绝对 http(s) URL，不含 userinfo、query 与 fragment，IPv6 主机必须加方括号，末尾 `/` 自动去除。Agent 实际以 HTTPS（mTLS）提供服务，探测与调用要求 `https://` |
| `storager_ip` | 否 | 数据面地址（IPv4/IPv6 字面量或主机名；字面量不得带 zone id、为 IPv4-mapped IPv6，或为回环、未指定、链路本地、组播地址）；字面量地址的地址族决定该节点受保护数据面端口绑定 `0.0.0.0` 或 `::`。缺省时回退为 `base_url` 的主机名（iSCSI 后端可用；nvmet 引导要求字面 IP） |
| `role` | 否 | 角色：`disk`=可建系统盘（存储节点），`cd`=可挂载 ISO（光驱节点）；默认 `{disk: false, cd: false}` |
| `tags` | 否 | 自由标签数组（如 `storage` / `rack-a3`），**纯人工标注 / 展示用**；不参与 `/boot-vars` 连接符推导（后端类型由 `/boot-vars` 实时查 Agent `/capabilities` 判定，见[引导链](./boot.md)） |
| `enabled` | 否 | 是否启用。`false` = **排空**：不再接任何新增盘（自动挑选 / 显式点名 / 直接对该节点建 LUN 一律拒绝），存量盘照常服务、已引导设备不受影响；默认 `true` |
| `remark` | 否 | 备注（人类识别用，展示性质）；默认空串。昵称归控制面台账，enroll/renew 不写入，注册后手工或通过「更新 Agent」设置 |

### curl

```bash
curl -s -X POST "$BASE_URL/agents" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "c3d4e5f60123",
    "base_url": "https://192.168.1.20:4840",
    "storager_ip": "192.168.1.6",
    "role": {"disk": true, "cd": false},
    "tags": ["storage"],
    "enabled": true,
    "remark": "存储节点 02"
  }'
```

### 成功返回（201）

```json
{
  "id": "c3d4e5f60123",
  "base_url": "https://192.168.1.20:4840",
  "storager_ip": "192.168.1.6",
  "role": {"disk": true, "cd": false},
  "enabled": true,
  "tags": ["storage"],
  "remark": "存储节点 02"
}
```

### 错误返回

| 状态码 | 场景 |
|---|---|
| `400` | `id` 格式非法 / `base_url` 不是合法绝对 http(s) URL / `storager_ip` 非法 |
| `409` | Agent `id` 已存在 |

---

## POST /agents/probe

### 说明

探测 Agent 并自动推导注册参数（**只读预览，不写任何文件**）：经 mTLS（控制面 CA 签发的客户端证书）调用 Agent `/healthz` + `/capabilities`，按以下规则推导：

| 参数 | 推导规则 |
|---|---|
| `role.disk` | 恒为 `true`（Agent 即存储节点） |
| `role.cd` | 取 `capabilities.cd` |
| `tags` | `["storage"]`（纯人工标签；后端类型**不写入 tags**，单独以 `backend` 字段返回，`/boot-vars` 实时查 `/capabilities` 判定） |
| `storager_ip` | 缺省回退 `base_url` 主机名 |

### 请求体字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `base_url` | 是 | Agent 控制面 API 地址；绝对 http(s) URL，不含 userinfo、query 与 fragment，IPv6 主机必须加方括号。Agent 以 HTTPS（mTLS）提供服务，探测要求 `https://` |
| `agent_id` | 否 | 给定后按 `agent-<id>` 校验对端 serving 证书 CN；缺省仍要求对端证书为 `agent-<12 位小写 hex>` |

### curl

```bash
curl -s -X POST "$BASE_URL/agents/probe" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"base_url": "https://192.168.1.20:4840"}'
```

### 成功返回

```json
{
  "base_url": "https://192.168.1.20:4840",
  "role": {"disk": true, "cd": false},
  "tags": ["storage"],
  "storager_ip": "192.168.1.20",
  "enabled": true,
  "backend": "nvmet",
  "fs_type": "btrfs",
  "base_nqn": "nqn.2026-07.com.kurrent",
  "clone": "reflink (FICLONE; xfs requires the reflink feature enabled) -> shutil.copy fallback",
  "empty_disk": "truncate (sparse)",
  "persistent": "host-native configfs (nvmet-host service)"
}
```

### 错误返回

| 状态码 | 场景 |
|---|---|
| `400` | `base_url` 不是合法绝对 http(s) URL |
| `502` | Agent 不可达（`/healthz` 失败）或 `/capabilities` 调用失败（如 mTLS 客户端证书非控制面 CA 签发） |

---

## PUT /agents/{agent_id}

### 说明

更新已有 Agent：覆盖 `state/kurrent.db 的 agents 表` 中对应条目，保存后立即生效（建盘/挂载调度即用新配置）。`id` 不可改（走路径参数）。

适用场景：停用 / 启用节点（排空）、数据面地址迁移、备注与角色调整。

`base_url` 由管理员维护（含自动登记节点）：地址即控制面投递凭据与校验 serving 证书的目标，`PUT` 后控制面立即改用新地址；serving 证书 SAN 在节点下次 enroll/renew 时按登记值重签。节点 enroll/renew 上报的地址**不会写回登记表**，与登记值的主机不一致时只记一条 `agent.address.drift` 审计（见[身份与 PKI](./identity.md)）。

### 请求体字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `base_url` | 是 | Agent 控制面 API 地址；绝对 http(s) URL，不含 userinfo、query 与 fragment，IPv6 主机必须加方括号，末尾 `/` 自动去除。Agent 实际以 HTTPS（mTLS）提供服务，探测与调用要求 `https://` |
| `storager_ip` | 否 | 数据面地址（IPv4/IPv6 字面量或主机名；字面量不得带 zone id、为 IPv4-mapped IPv6，或为回环、未指定、链路本地、组播地址）；字面量地址的地址族决定受保护数据面端口绑定 `0.0.0.0` 或 `::`。缺省时回退为 `base_url` 的主机名（iSCSI 后端可用；nvmet 引导要求字面 IP） |
| `role` | 否 | 角色：`disk`=可建系统盘，`cd`=可挂载 ISO；默认 `{disk: false, cd: false}` |
| `tags` | 否 | 自由标签数组（纯人工标注） |
| `enabled` | 否 | 是否启用。`false` = **排空**：不再接任何新增盘（一律 409），存量盘照常服务、已引导设备不受影响；默认 `true` |
| `remark` | 否 | 备注（人类识别用，展示性质）；全量覆盖语义，传空串即清除 |

### curl

```bash
curl -s -X PUT "$BASE_URL/agents/c3d4e5f60123" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "base_url": "https://192.168.1.20:4840",
    "storager_ip": "192.168.1.8",
    "role": {"disk": true, "cd": false},
    "tags": ["storage"],
    "enabled": true,
    "remark": "备存储节点"
  }'
```

### 成功返回（200）

```json
{
  "id": "c3d4e5f60123",
  "base_url": "https://192.168.1.20:4840",
  "storager_ip": "192.168.1.8",
  "role": {"disk": true, "cd": false},
  "enabled": true,
  "tags": ["storage"],
  "remark": "备存储节点"
}
```

### 错误返回

| 状态码 | 场景 |
|---|---|
| `400` | `base_url` 不是合法绝对 http(s) URL |
| `404` | Agent `id` 不存在 |

> **编辑探测**：编辑场景建议先调 `POST /agents/probe` 验证地址可达再保存——探测经控制面 mTLS 客户端证书鉴权（身份绑定组件 CA），无需 token。

---

## 母盘标签（/agents/{agent_id}/masters/{master_name}/tag）

### 说明

母盘标签 = 控制面登记台账（`state/kurrent.db 的 masters 表`），os / os_version 为**备注性质**（便于人类理解，不做白名单校验）：

- OS 不设合法集合：建盘 `os` 为自由字符串，同系统多版本靠盘级 `os_tag`（12 位 hex 随机标识，数据面唯一键）区分，母盘标签只负责把母盘名 ↔ 系统/版本关联起来
- **登记不校验母盘存在性**（Agent 可离线，台账即权威）；`/masters` 聚合时对已登记条目附加 `os` / `os_version` 字段，未登记不附加
- 建盘选母盘时 WebUI 自动带出标签（备注可再改）；清除标签仅影响后续建盘

### PUT（登记 / 更新）

| 字段 | 必填 | 说明 |
|---|---:|---|
| `os` | 是 | 系统备注（自由字符串，小写归一；人类理解用，不是数据面标识） |
| `os_version` | 否 | 版本备注，默认 `''`（无版本） |

#### curl

```bash
curl -s -X PUT "$BASE_URL/agents/a1b2c3d4e5f6/masters/_tpl_ubuntu_2404.img/tag" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "os": "ubuntu",
    "os_version": "24.04"
  }'
```

#### 成功返回

```json
{ "agent": "a1b2c3d4e5f6", "name": "_tpl_ubuntu_2404.img", "os": "ubuntu", "os_version": "24.04" }
```

### DELETE（清除）

```bash
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6/masters/_tpl_ubuntu_2404.img/tag" \
  -H "Authorization: Bearer $TOKEN"
```

返回 `{ "agent": ..., "name": ..., "removed": true|false }`（`removed=false` = 原本就没有标签）。

### 常见错误

| HTTP 状态码 | 常见原因 |
|---:|---|
| `400` | `os` 为空 / 非法字符；`os_version` 含非法字符 |
| `401` | 缺少 Token 或 Token 错误 |
| `404` | Agent 不存在 |

## DELETE /agents/{agent_id}

### 说明

删除 Agent 台账（`state/kurrent.db 的 agents 表` 条目）并清理该 agent 的母盘标签（`state/kurrent.db 的 masters 表` 中 masters 下对应条目）。**仅清控制面记录，不拦截、不触碰节点上的证书/盘文件**。

语义：删除是**软删除**——节点仍在运行时，下次 renew 会在登记表缺失该身份时自动重新登记（地址取节点上报值），真正下线一台节点须在**节点侧**操作（停容器 / 撤声明）。

附带效应：登记删除后，仍挂在该节点上的盘在节点重新登记前无法投影引导地址（登记即认知），响应以 `disks_hosted` / `affected_workers` 告知（仅提示，不拦截）。

### curl

```bash
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回

```json
{ "deleted": "a1b2c3d4e5f6", "master_tags_removed": false, "disks_hosted": 3, "affected_workers": ["0a1b2c3d4e5f", "1a2b3c4d5e6f"] }
```

### 常见错误

| HTTP 状态码 | 常见原因 |
|---:|---|
| `401` | 缺少 Token 或 Token 错误 |
| `404` | Agent 不存在 |

## NVMe-oF 资源管理（nvmet 主路径）

### 说明

控制面把 nvmet 后端的 NVMe-oF 导出对象建模为受约束的一等资源：`volume`、`port`、`subsystem`、`namespace`、`host`、`grant`、`port_link`。控制面在 SQLite `storage_resources` 保存期望状态，经 Agent 全量快照收敛到节点 `nvmet-host`，并读回节点实际拓扑形成期望与实际对照。系统盘流程在同一资源路径上组合系统拥有的资源，与手工资源共用收敛、对账与操作审计。

写入类端点要求 admin 主体，读取类端点允许已认证主体。所有资源操作以 `(agent_id, kind, resource_id)` 标识：

| kind | resource_id |
|---|---|
| `volume` | 卷名（镜像文件名） |
| `port` | `port_id` |
| `subsystem` | `nqn` |
| `namespace` | `nqn/nsid` |
| `host` | `hostnqn` |
| `grant` | `nqn/hostnqn` |
| `port_link` | `port_id/nqn` |

归属由 `owner_kind` 与 `owner` 表示：

- `operator`：操作员通过本节接口管理的资源，可创建、修改、删除。
- `system:<worker_id>`（展示为 `system`）：系统盘流程创建的 volume、subsystem、namespace、host、grant 与端口关联，配置只读；修改须走 Worker 与系统盘流程。
- `foreign`：节点实际存在但控制面无期望记录的对象；可 `adopt` 纳入 operator 管理，或 `discard` 写入删除墓碑后移除。

默认数据面端口（`capabilities.port.port_id`，端口 `4421`）是内置受保护端口，展示为 `system`，不可通过本节接口修改或删除。端口绑定地址族由节点 `spec.agent.storagerIp` 决定：IPv4 节点为 `ipv4` / `0.0.0.0`，IPv6 节点为 `ipv6` / `::`；端口投影与 WebUI 展示使用同一组 `adrfam` / `traddr` 字段。

资源状态（`state`）：

| 状态 | 含义 |
|---|---|
| `synced` | 期望与节点实际一致 |
| `pending` | 期望已记录，节点尚未确认 |
| `error` | 本次收敛失败，`error` 给出原因 |
| `deleting` | 已写入删除墓碑，等待节点确认实际消失 |
| `stale` | 节点不可达，`actual` 为最近一次观测 |
| `credential_missing` | host 的凭据未签发、已吊销或本地缺失 |
| `foreign` | 仅节点实际存在，无期望记录 |

删除遵循引用约束，被其他资源引用时返回 `409`：volume 不可被 namespace 引用，subsystem 不可被 namespace、grant 或 port_link 引用，port 不可被 port_link 引用，host 不可被 grant 引用。删除按依赖顺序收敛，全部引用解除后才删除对象。

每次写操作生成 `operation_id`，先记录 `pending`，收敛结束后记录最终 `ok` / `partial` / `failed`，操作记录包含脱敏后的前后摘要、触发来源与逐步结果，可通过节点 `operations` 端点或 `/operations` 过滤查询。写请求同步触发一次收敛；节点离线或收敛失败时返回 `status=failed` 或 `partial` 与 `error`，期望状态保留，后台对账按退避间隔重试。DHHC-1 密钥与 TLS PSK 仅写入，响应、操作记录与日志不回显。

### GET /agents/{agent_id}/nvmeof

读取节点能力、同步状态、期望与实际资源、会话。

#### 成功返回示例

```json
{
  "agent_id": "a1b2c3d4e5f6",
  "backend": "nvmet",
  "permissions": {"can_write": true},
  "node": {
    "desired_revision": 3,
    "observed_revision": 3,
    "reachable": true,
    "stale": false,
    "synced": true,
    "last_error": "",
    "last_operation_id": "op-2026-12-16T10:00:00-0001",
    "executor": {"applied_revision": 3, "last_result": {"status": "ok", "steps": []}}
  },
  "resources": {
    "volumes": [
      {
        "kind": "volume", "id": "data-01.img",
        "spec": {"name": "data-01.img", "size": "10G", "master": ""},
        "owner": "operator", "owner_kind": "operator", "owner_ref": "",
        "generation": 1, "deleted": false, "state": "synced",
        "error": "", "desired": true, "foreign": false,
        "allowed_actions": ["remove"], "blocked_actions": {"adopt": "not_foreign", "discard": "not_foreign", "kick": "not_subsystem", "set_credential": "not_host"},
        "actual": {"name": "data-01.img", "size": 10737418240}
      }
    ],
    "ports": [], "subsystems": [], "namespaces": [],
    "hosts": [], "grants": [], "port_links": []
  },
  "sessions": [
    {"subsystem": "nqn.2026-07.com.kurrent:data-01", "controller": "c1"}
  ]
}
```

顶层 `permissions.can_write` 表示当前身份是否可执行写动作。资源项字段：`kind`、`id`、`spec`（host 的 `secret` 不返回）、`owner`、`owner_kind`、`owner_ref`、`generation`、`deleted`、`state`、`error`、`actual`（实际观测）、`desired`、`foreign`、`allowed_actions[]`、`blocked_actions{}`（动作 → 稳定原因码）；受保护端口带 `protected: true`，host 带 `credential_source` 与已签发时的 `credential_generation`。动作集合为 `remove`、`adopt`、`discard`、`kick`、`set_credential`；原因码包括 `not_admin`、`system_managed`、`not_managed`、`not_foreign`、`deleting`、`protected`、`referenced`、`credential_managed_by_worker`、`not_local_credential`、`node_unreachable`、`parent_not_operator`、`parent_missing` 等。`remove`、`adopt`、`discard`、`set_credential` 等期望态动作在节点不可达时仍可执行（与写路径一致）；`kick` 等实时动作要求节点可达。

### 资源写端点与请求体

写成功返回统一信封：

```json
{
  "operation_id": "op-2026-12-16T10:00:00-0001",
  "status": "ok",
  "error": "",
  "steps": [],
  "resource": {"kind": "subsystem", "id": "nqn.2026-07.com.kurrent:data-01", "state": "synced"}
}
```

删除类响应无 `resource` 字段，改为 `resource_id`；失败时 `status` 为 `failed` 或 `partial`，`error` 给出原因。Agent 不存在返回 `404 agent not found`；参数非法返回 `400`；资源已存在、受保护端口或引用冲突返回 `409`。

| 方法与路径 | 请求体 | 说明 |
|---|---|---|
| `POST /agents/{agent_id}/nvmeof/volumes` | `{name, size?, master?}`，`size` 与 `master` 二选一 | 创建卷；`master` 从母盘克隆，`size` 建空白稀疏盘；卷名不得包含 `_tpl_` |
| `DELETE /agents/{agent_id}/nvmeof/volumes/{name}` | — | 删除卷；被 namespace 引用返回 409 |
| `POST /agents/{agent_id}/nvmeof/ports` | `{port_id, trsvcid, traddr?, adrfam?}` | 创建 TLS 1.3 端口；`adrfam` 取 `ipv4` / `ipv6`，`traddr` 缺省为 `0.0.0.0` / `::`；受保护端口（默认端口）沿用同一投影但不经此接口修改 |
| `DELETE /agents/{agent_id}/nvmeof/ports/{port_id}` | — | 删除端口；默认端口与被 port_link 引用的端口返回 409 |
| `POST /agents/{agent_id}/nvmeof/subsystems` | `{nqn}` | 创建 subsystem，严格主机 ACL，不隐式挂端口 |
| `DELETE /agents/{agent_id}/nvmeof/subsystems/{nqn}` | — | 删除 subsystem；存在 namespace、grant 或 port_link 时返回 409 |
| `POST /agents/{agent_id}/nvmeof/subsystems/{nqn}/namespaces` | `{nsid, volume}` | 创建 namespace；`nsid` 为正整数，`volume` 必须存在 |
| `DELETE /agents/{agent_id}/nvmeof/subsystems/{nqn}/namespaces/{nsid}` | — | 删除 namespace |
| `POST /agents/{agent_id}/nvmeof/hosts` | `{hostnqn, secret?, generate_secret?, credential_source?}` | 创建 host；`secret` 为外部 DHHC-1 密钥（仅写入），`generate_secret: true` 由控制面生成；两者互斥，`generate_secret` 仅适用于 `credential_source=local`；`local` 必须二选一，`credential_source` 取 `local` 或 `worker:<id>` |
| `PUT /agents/{agent_id}/nvmeof/hosts/{hostnqn}/credential` | `{secret}` | 轮换本地 host 凭据并同步派生 TLS PSK；worker 拥有的 host 返回 409 |
| `POST /agents/{agent_id}/nvmeof/hosts/{hostnqn}/credential/generate` | — | 由控制面生成并设置本地 host 的新 DHHC-1 密钥（无请求体，不返回明文）；worker 拥有的 host 返回 409 |
| `DELETE /agents/{agent_id}/nvmeof/hosts/{hostnqn}` | — | 删除 host；被 grant 引用返回 409 |
| `PUT /agents/{agent_id}/nvmeof/subsystems/{nqn}/hosts/{hostnqn}` | — | 授予 host 访问 subsystem |
| `DELETE /agents/{agent_id}/nvmeof/subsystems/{nqn}/hosts/{hostnqn}` | — | 撤销授权 |
| `PUT /agents/{agent_id}/nvmeof/ports/{port_id}/subsystems/{nqn}` | — | 将 subsystem 绑定到端口 |
| `DELETE /agents/{agent_id}/nvmeof/ports/{port_id}/subsystems/{nqn}` | — | 解除端口绑定 |

#### curl 示例

```bash
# 创建空白卷
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/volumes" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "data-01.img", "size": "10G"}'

# 创建 subsystem 与 namespace
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/subsystems" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"nqn": "nqn.2026-07.com.kurrent:data-01"}'
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/subsystems/nqn.2026-07.com.kurrent:data-01/namespaces" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"nsid": 1, "volume": "data-01.img"}'

# 创建 host（密钥从文件读取，避免进入 shell 历史）
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/hosts" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"hostnqn\": \"nqn.2026-07.com.example:client-01\", \"secret\": \"$(cat /secure/dhhc1.key)\"}"

# 授权并绑定端口
curl -s -X PUT "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/subsystems/nqn.2026-07.com.kurrent:data-01/hosts/nqn.2026-07.com.example:client-01" \
  -H "Authorization: Bearer $TOKEN"
curl -s -X PUT "$BASE_URL/agents/a1b2c3d4e5f6/nvmeof/ports/3/subsystems/nqn.2026-07.com.kurrent:data-01" \
  -H "Authorization: Bearer $TOKEN"
```

### 恢复动作

| 方法与路径 | 说明 |
|---|---|
| `POST /agents/{agent_id}/nvmeof/retry` | 立即对节点执行一次对账，不受后台退避间隔限制 |
| `POST /agents/{agent_id}/nvmeof/subsystems/{nqn}/kick` | 踢断 subsystem 的既有控制器连接，触发主机重连 |

恢复动作对 admin 开放，适用于 operator 与 system 资源。`kick` 返回 `{operation_id, status, result}`，失败透传 Agent 错误并记审计。

### 采纳与移除节点上的未托管对象

| 方法与路径 | 请求体 | 说明 |
|---|---|---|
| `POST /agents/{agent_id}/nvmeof/adopt` | `{kind, id, secret?, credential_source?}` | 把 foreign 对象纳入 operator 期望状态；采纳 host 时 `local` 凭据必须提供 DHHC-1 `secret`；返回 201 |
| `POST /agents/{agent_id}/nvmeof/discard` | `{kind, id}` | 不经采纳直接对 foreign 对象写入删除墓碑并收敛删除；已托管对象返回 409 |

### GET /agents/{agent_id}/nvmeof/operations

按节点读取操作记录，支持与 `/operations` 相同的过滤字段。

#### Query 参数

| 参数 | 必填 | 默认值 | 说明 |
|---|---:|---|---|
| `since` | 否 | `0` | 只返回 `id > since` 的记录 |
| `before` | 否 | — | 只返回 `id < before` 的记录；配合 `order=desc` 读取更早一页 |
| `limit` | 否 | `200` | 最多返回条数，最小 0 |
| `order` | 否 | `desc` | `asc` 按写入顺序；`desc` 按新到旧返回最新一页，`before` 取该页最早条目的 `id` 可读取更早记录 |
| `operation_id` | 否 | — | 按操作编号过滤，用于跨资源串联一次变更 |
| `resource_kind` | 否 | — | 按资源类型过滤 |
| `resource_id` | 否 | — | 按资源标识过滤 |
| `actor` | 否 | — | 按操作主体过滤 |
| `status` | 否 | — | 按状态过滤（`pending` / `ok` / `partial` / `failed` / `skipped`） |
| `op` | 否 | — | 按操作名过滤（如 `storage.resource.create.namespace`） |

响应形如 `{"next_cursor": 12, "entries": [...]}`，每条记录包含 `operation_id`、`agent_id`、`resource_kind`、`resource_id`、`actor`、`status`、`op`、`trigger`、`steps`、`error` 以及脱敏后的 `change` 或 `credential_generation` / `revision`。

---

## Agent LUN/target 管理（iSCSI 兼容后端）

### 说明

控制面 可以直接管理任意 Agent 上的 LUN/target。请求经 控制面 转发到 Agent（mTLS，控制面组件客户端证书绑定内部 CA），因此调用方只需持有 控制面 凭据，无需直接接触 Agent。

本组端点仅服务 `stgt` / `lio` iSCSI 兼容后端，target 标识是 IQN。`nvmet` 主路径使用上文 NVMe-oF 资源管理端点，调用本组端点在 Agent 侧返回 `409 nvmet backend uses /nvmeof resource API, not legacy LUN/credential endpoints`。

与 Worker 生命周期接口（`POST /workers`、`DELETE /workers/{worker_id}`）的区别：

- Worker 接口面向**台账**：自动生成盘 NQN 与派生 IQN、写 `state/kurrent.db 的 workers 表`、维护 dnsmasq 派生投影；
- LUN 管理接口面向**数据面直管**：不写任何台账，直接操作 Agent 上的 target，适合母盘管理、手工排障、ISO 临时挂载等场景。

所有接口都需要管理面认证（见[认证与授权](./auth.md)）。Agent 不存在时返回 `404 agent not found`；Agent 不可达时返回 `503`；Agent 侧的业务校验错误（如 NQN 前缀不匹配、文件已存在、target 已存在）会透传其状态码与 `detail`：

```json
{"agent": "a1b2c3d4e5f6", "error": "iqn base mismatch: ...", "code": "agent_http_error", "params": {"status": 400}}
```

所有转发 Agent 失败的响应统一使用该 envelope：`agent`、`error`（人类可读消息）、稳定 `code`（`agent_unreachable` / `agent_timeout` / `agent_tls_error` / `agent_identity_mismatch` / `agent_http_error` / `agent_invalid_response` / `agent_config_error` / `storage_error` 等）与可选 `params`。

### GET /agents/{agent_id}/luns

列出指定 Agent 上的全部 target/LUN。stgt 带 `tid` 字段，LIO 为 `targetcli` 解析结果；控制面原样透传。

#### Path 参数

| 参数 | 必填 | 说明 |
|---|---:|---|
| `agent_id` | 是 | Agent 标识，对应 `state/kurrent.db 的 agents 表` 的 key |

#### curl

```bash
curl -s "$BASE_URL/agents/a1b2c3d4e5f6/luns" \
  -H "Authorization: Bearer $TOKEN"
```

#### 成功返回示例

```json
[
  {
    "tid": 1,
    "iqn": "iqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
    "luns": [
      {
        "lun": 0,
        "backing": "/home/iscsi_img/0a1b2c3d4e5f.ubuntu.0d26b6f33a89.img"
      }
    ]
  }
]
```

### GET /agents/{agent_id}/luns/ownership

从 Worker 台账投影该 Agent 上的 LUN 归属，供页面显示绑定与母盘引用（不访问 Agent 数据面、不修改台账）。仅纳入台账中 `agent == agent_id` 的系统盘与光驱。

```bash
curl -s "$BASE_URL/agents/a1b2c3d4e5f6/luns/ownership" \
  -H "Authorization: Bearer $TOKEN"
```

```json
{
  "agent_id": "a1b2c3d4e5f6",
  "bindings": [
    {
      "aliases": ["iqn.2026-07.com.kurrent:w1.ubuntu.t1", "nqn.2026-07.com.kurrent:w1.ubuntu.t1"],
      "iqn": "iqn.2026-07.com.kurrent:w1.ubuntu.t1",
      "nqn": "nqn.2026-07.com.kurrent:w1.ubuntu.t1",
      "worker_id": "0a1b2c3d4e5f",
      "kind": "disk",
      "os": "ubuntu",
      "os_version": "24.04",
      "os_tag": "t1",
      "remark": "lab",
      "source": {"type": "master", "name": "ubuntu.img"}
    }
  ],
  "master_uses": {"ubuntu.img": ["0a1b2c3d4e5f"]}
}
```

`aliases` 包含该目标的 IQN 与 NQN 别名；`kind` 为 `disk` 或 `cd`；`master_uses` 按母盘名聚合使用它的 Worker ID。未知 Agent 返回 `404`。

### POST /agents/{agent_id}/luns/disk

在指定 Agent 上创建磁盘 LUN。传 `master` 走母盘克隆（优先 btrfs / ZFS(≥2.2) reflink 秒级），传 `size` 建空白盘（sparse）。

仅 `stgt` / `lio` 后端可用；`nvmet` 后端返回 `409`，系统盘与卷分别通过 Worker 接口和 NVMe-oF 资源端点管理。错误：Agent 未配置 `role.disk` 时返回 `400 agent ... not configured for disk role`；已停用（排空）时返回 `409 agent ... disabled: not accepting new LUNs`。

#### Path 参数

| 参数 | 必填 | 说明 |
|---|---:|---|
| `agent_id` | 是 | Agent 标识 |

#### 请求体字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `iqn` | 是 | target 标识的 IQN，必须以该 Agent 的派生 IQN base（`nqn_to_iqn(spec.agent.nqnBase)`）为前缀 |
| `filename` | 否 | backing 文件名；不传时由 Agent 按 IQN 自动生成 |
| `master` | 条件必填 | 母盘文件名（存在 `DISK_DIR` 下），与 `size` 二选一 |
| `size` | 条件必填 | 空白盘大小，如 `40G`，与 `master` 二选一 |

#### curl

```bash
# 从母盘克隆
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/luns/disk" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
    "master": "_tpl_ubuntu_2404.img"
  }'

# 建空白盘
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/luns/disk" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e",
    "filename": "1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e.img",
    "size": "40G"
  }'
```

#### 成功返回示例

```json
{
  "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e",
  "backing": "/home/iscsi_img/1a2b3c4d5e6f.ubuntu.5f1c2a3b4d5e.img"
}
```

### POST /agents/{agent_id}/luns/cd

在指定 Agent 上创建 CD（ISO 虚拟光驱）LUN。仅 `role.cd` 为 true 的 Agent 支持。

仅 `stgt` / `lio` 后端可用；`nvmet` 后端返回 `409`。未配置 cd 角色时返回 `400 agent ... not configured for cd role`；已停用（排空）时返回 `409 agent ... disabled: not accepting new LUNs`。

#### 请求体字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `iso` | 是 | ISO 文件名（存在于 `DISK_DIR` 下） |
| `iqn` | 否 | target IQN；不传时由 Agent 按派生 IQN base（`nqn_to_iqn(spec.agent.nqnBase)`）:iso文件名 自动生成 |

#### curl

```bash
curl -s -X POST "$BASE_URL/agents/f60123456789/luns/cd" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "iso": "tools.iso"
  }'
```

### DELETE /agents/{agent_id}/luns

删除指定 Agent 上的一个 LUN/target。

#### Query 参数

| 参数 | 必填 | 默认值 | 说明 |
|---|---:|---|---|
| `iqn` | 是 | 无 | 要删除的 target IQN |
| `delete_file` | 否 | `false` | 是否连 backing 文件（`.img`/`.iso`）一起删 |
| `ignore_missing` | 否 | `false` | Agent 返回 `404 iqn not found` 时是否忽略并视为成功 |

#### curl

```bash
# 只删 target，保留 backing 文件
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6/luns?iqn=iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89" \
  -H "Authorization: Bearer $TOKEN"

# 连 backing 文件一起删，target 已不存在也继续
curl -s -X DELETE "$BASE_URL/agents/a1b2c3d4e5f6/luns?iqn=iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89&delete_file=true&ignore_missing=true" \
  -H "Authorization: Bearer $TOKEN"
```

#### 成功返回示例

```json
{
  "deleted": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
  "delete_file": false
}
```

忽略缺失时返回：

```json
{
  "deleted": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
  "delete_file": true,
  "ignored_missing": true
}
```

### POST /agents/{agent_id}/luns/scan

触发 Agent 扫描镜像目录，为缺失的 `.img` 文件重建 target；母盘（`*_tpl_*`）由母盘扫描器单独管理，跳过。仅 `stgt` / `lio` 后端可用；`nvmet` 后端返回 `409`，其导出对象完全由期望状态快照收敛。`stgt` 会为 `.iso` 建 CD target，`lio` 跳过 ISO。

#### curl

```bash
curl -s -X POST "$BASE_URL/agents/a1b2c3d4e5f6/luns/scan" \
  -H "Authorization: Bearer $TOKEN"
```

#### 成功返回示例

```json
{
  "created": [
    {
      "iqn": "iqn.2026-07.com.kurrent:1a2b3c4d5e6f.ubuntu.0d26b6f33a89",
      "cd": false
    }
  ],
  "skipped": []
}
```

---

## GET /masters（母盘清单）

### 说明

聚合列出全部**启用磁盘角色**（`enabled=true` 且 `role.disk=true`）Agent 上的母盘清单。母盘由存储节点 Agent 的后台扫描线程周期扫描（默认每 30 秒），识别 `DISK_DIR` 下文件名含 `_tpl_` 标记（大小写不敏感）的镜像文件（如 `_tpl_ubuntu_2404.img`）。

供 WebUI 母盘克隆下拉列表选盘。**与创建 Worker 的 API 无联动**——纯只读查询，不改任何状态，不写台账。

母盘清单项带 `gpt` 字段（GPT 扇区布局探测：`4k` / `512` / `none`）。nvmet 数据面下 **`512` 布局母盘不可克隆**——file backend 按底层 FS 块（典型 4K）导出逻辑块，512 字节扇区 GPT 被发起端按 4K 解释、EDK2 找不到 ESP（实测引导失败）。Agent 建盘时直接拒绝（见本节），前端据此标注。

### 失败容错

- 单台 Agent 不可达或鉴权失败：该节点返回 `error` 字段并记审计 `master.list`（failed），**不阻塞整体**；
- 全部节点失败：整体返回 `502`；
- 部分成功 / 无可用节点：返回 `200`（无节点时 `agents` 为空数组）。

### curl

```bash
curl -s "$BASE_URL/masters" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回示例

```json
{
  "agents": [
    {
      "agent": "a1b2c3d4e5f6",
      "storager_ip": "192.168.80.3",
      "masters": [
        {"name": "_tpl_ubuntu_2404.img", "size": 10737418240, "mtime": 1785643200, "gpt": "4k"},
        {"name": "_tpl_debian_12.img", "size": 8589934592, "mtime": 1785729600, "gpt": "4k"}
      ]
    }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `agents` | 数组，每项对应一个启用磁盘角色的 Agent |
| `agents[].agent` | Agent 编号（`state/kurrent.db 的 agents 表` 的 key） |
| `agents[].storager_ip` | 数据面地址（与 `/boot-vars` 相同的回退规则） |
| `agents[].masters` | 母盘数组，每项 `{name, size, mtime, gpt}`：文件名 / 字节大小 / 修改时间戳 / GPT 扇区布局（`4k` / `512` / `none`） |
| `agents[].error` | 该节点查询失败时的错误详情（成功节点无此字段） |

---
