---
title: "Worker"
---

# Worker

Worker 是计算身份。Worker 的创建、查询、状态、删除、换绑与批量操作端点如下。

## POST /workers

### 说明

注册一台 Worker 的**身份**：`worker_id` 由控制面在创建时分配（12 位小写 hex），客户端不得传入；可选 hostname 绑定。**存储与身份分离**——本接口不创建任何系统盘，系统盘须另调 `POST /workers/{worker_id}/luns/disk`（见[系统盘](./disks.md)）。

`mac` 现为**可选**：

- 不传 `mac` → 纯空转 Worker（不授权任何设备），后续可用 `POST /devices/{mac}/bind` 绑定设备
- 传 `mac` → 设备须已在设备池中（`state=pooled`）且已有 TPM 身份，校验后直接绑定（一对一授权）；设备池外、无 TPM 身份或已绑定 → `409`——**先注册并启动认领，后绑定**

`hostname` 可留空：不传或空白时记录为空字符串（不再回落 `worker_id`），跳过 hostname 唯一性检查与 dnsmasq 投影写入；设备绑定关系仍写入设备台账。多个空 hostname 的 Worker 可以并存。

设备绑定校验失败时，`detail` 为 `{"error": ..., "code": ..., "params": ...}`，`code` 与设备绑定规则共用（见[设备池](./devices.md)）。

控制面会：

1. 分配唯一的 12 位小写 hex `worker_id`；传了 `hostname` 时校验格式（不得为 12 位小写 hex），非空时检查 hostname 唯一性；传了 `mac` 时校验 `mac`
2. 写入 `state/kurrent.db 的 workers 表`（`disks` 为空数组，`state=registered`）
3. 传了 `mac` 时绑定设备（写 `state/kurrent.db 的 devices 表` 的 `bound_worker_id`；hostname 非空时同步写 `dnsmasq/dhcp-hosts.conf`，dnsmasq 自监听该文件变化，无需 HUP）

### 请求体字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `mac` | 否 | Worker 网卡 MAC 地址，格式如 `00:0c:29:b9:8b:2d`。传入时设备须已在设备池中（见[设备池](./devices.md)），本调用同时完成绑定 |
| `hostname` | 否 | 主机名。不传或留空时为空字符串（不回落 `worker_id`）；空值跳过唯一性检查与 dnsmasq 投影写入。不能是 12 位小写 hex（Worker ID 格式），否则返回 `400` |
| `arch` | 否 | 架构。不传时默认 `x86_64` |
| `boot` | 否 | iPXE 菜单默认项与超时配置；不传则由 `/boot-vars` 按默认启动盘和全局默认值推导。与 `PUT /workers/{worker_id}/default-disk` 写的是同一组台账字段，后设覆盖先设 |

`worker_id` 由控制面生成并在 `201` 响应中返回；请求体（含 `boot`）携带 `worker_id` 或未知字段返回 `422`。后续接口路径中的 `worker_id` 须为 12 位小写 hex，格式非法返回 `400`。

### `boot` 字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `menu_default` | 否 | iPXE 主菜单默认项（菜单超时后自动选中启动），合法值见[系统盘](./disks.md)合法值表；不区分大小写，如 `config`、`reboot`、`exit`；非法值返回 `422` |
| `menu_timeout` | 否 | iPXE 菜单超时，单位毫秒，如 `5000`；传 `0` 表示菜单无限等待、永不自动选择；负数返回 `422` |

不传 `boot` 时：

- `menu_default` 默认使用 `default_disk`（首块盘自动设为默认；多盘用[设置默认盘](./disks.md)指定）；未设置时默认 `reboot`（循环重启等待配置，见[引导链](./boot.md)）；
- `menu_timeout` 已配置默认启动时默认使用 `spec.boot.menuTimeoutMs`（当前 `5000`）；处于 `reboot` 循环时固定用 `spec.boot.autoBootTimeoutMs`（当前 `1`，见[引导链](./boot.md)）。

因此大多数 Worker 不需要传 `boot`。例如：

```json
{
  "mac": "00:0c:29:b9:8b:2d"
}
```

创建成功后返回完整 Worker 台账（示例）：

```json
{
  "worker_id": "0a1b2c3d4e5f",
  "hostname": "",
  "arch": "x86_64",
  "state": "registered",
  "cd": "",
  "disks": [],
  "boot": {},
  "default_disk": null,
  "menu_default": null,
  "mac": "00:0c:29:b9:8b:2d",
  "bound_device": "00:0c:29:b9:8b:2d",
  "readiness": "partial"
}
```

注册后 Worker 还没有系统盘，`/boot-vars` 会返回 `menu-default reboot` + 1 毫秒超时——Worker 进入快速重启循环，等待管理员建盘/配置默认启动系统：

```ipxe
set menu-default reboot
set menu-timeout 1
```

创建系统盘后，调用 `PUT /workers/{worker_id}/default-disk`（见[系统盘](./disks.md)）设置默认启动盘（os_tag 引用具体盘），`menu-default` 随即切换为通用 OS 项 `boot-os`。

只有要覆盖菜单行为时才传 `boot`：

```json
{
  "mac": "00:0c:29:b9:8b:2d",
  "boot": {
    "menu_default": "exit",
    "menu_timeout": 0
  }
}
```

如需默认进入 iPXE 配置界面，可以这样传：

```json
{
  "mac": "00:0c:29:b9:8b:2d",
  "boot": {
    "menu_default": "config",
    "menu_timeout": 3000
  }
}
```

## PUT /workers/{worker_id}/mac

### 说明

修改指定 Worker 的 **MAC 地址绑定**（hostname 不变），内部映射为**设备换绑**。绑定关系以设备台账 `state/kurrent.db 的 devices 表` 为权威，`dnsmasq/dhcp-hosts.conf` 只是派生投影。控制面会：

1. 校验 Worker 存在（不存在时返回 `404`）
2. 校验新 MAC 格式（非法返回 `400`）与设备状态：新 MAC 须已登记、已有 TPM 身份，且为池中设备（`pooled`）或已绑定到本 Worker（幂等，`changed=false`）；未登记、无 TPM 身份、已吊销或已绑定其他 Worker 返回 `409`
3. 从设备台账反查当前绑定到该 Worker 的旧设备（**不依赖 dnsmasq 绑定**）：旧设备回池，新设备绑定到该 Worker
4. hostname 非空时写 `dnsmasq/dhcp-hosts.conf`：该 hostname 已有绑定则替换，没有则补写（dnsmasq 自监听文件变化，无需 HUP）；空 hostname 不写投影；投影写入失败则回滚台账
5. **审计记录 `worker.mac.update`（含 `old_mac` / `new_mac` / `changed` / `client`）**——即修改历史，可通过 `GET /operations` 查询；台账未发生绑定变更（如重复设置同一 MAC）时 `changed=false`，此时只做投影补写

> **注意**：`dnsmasq/dhcp-hosts.conf` 是设备台账的派生视图（`MAC -> hostname`），不是 MAC 的权威来源。即使绑定文件缺失或与台账不一致，本端点也能按台账完成换绑并补写投影。

改完后 Worker 需重新获取 DHCP 租约（重启网卡 / 重新 PXE 启动）才会使用新 MAC 对应身份。

换设备（旧设备存在且 MAC 改变）时，本端点围栏该 Worker：吊销凭据并推送吊销（Agent 摘除 host 准入、删除目标端 PSK 并踢断既有连接），审计 `device.fence`；新设备引导前须用 `PUT /workers/{worker_id}/credential` 重新签发凭据。

### Body 参数

| 参数 | 必填 | 说明 |
|---|---:|---|
| `mac` | 是 | 新 MAC 地址，格式 `XX:XX:XX:XX:XX:XX`（大小写均可，统一规范化） |

### 示例

```bash
curl -s -X PUT "$BASE_URL/workers/0a1b2c3d4e5f/mac" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mac": "00:0c:29:b9:8b:01"}'
```

### 成功返回

返回该 Worker 的完整台账（`mac` 字段来自设备台账的绑定反查）。

### 常见错误

| HTTP 状态码 | 常见原因 |
|---:|---|
| `400` | `mac` 格式非法 |
| `401` | 缺少 Token 或 Token 错误 |
| `404` | Worker 不存在 |
| `409` | 新设备未登记 / 已吊销 / 已绑定其他 Worker / dnsmasq 投影冲突（该 MAC 已绑定其他 hostname） |
| `500` | 设备台账或 dnsmasq 绑定写入失败（台账已回滚） |

---

## POST /workers/batch

### 说明

批量创建 Worker（**逐项独立**，单项失败不影响其余）。每个 Worker 的 `worker_id` 由控制面逐项分配（12 位小写 hex），`hostname` 留空。

- 仅单条且带 `hostname` 的创建使用 `POST /workers`；其余创建（多台或空转）使用本端点，每批最多 100 台；设备向导自动补建也走本端点分块创建
- 不传 `macs` → 全部为**纯空转** Worker（不授权任何设备），后续可用 `POST /devices/{mac}/bind` 绑定
- 传 `macs`（须与 `count` 等长）→ 逐项校验设备池并直接绑定（语义同 `POST /workers` 传 `mac`：设备须 `state=pooled` 且已有 TPM 身份，池外 / 无身份 / 已绑定 → 该项 `failed` 且**该项不创建**，可修正后重试）

### 请求体字段

| 字段 | 必填 | 说明 |
|---|---:|---|
| `count` | 是 | 创建数量，1–100 |
| `macs` | 否 | MAC 地址数组（格式 `00:0c:29:b9:8b:2d`），提供时长度必须等于 `count`，逐项校验并直接绑定 |
| `arch` | 否 | 架构。不传时默认 `x86_64` |
| `boot` | 否 | iPXE 菜单默认项与超时配置，字段同 `POST /workers` |

请求体携带 `name_prefix`、`worker_id` 或其他未知字段返回 `422`。

### 结果分类

- `succeeded`：本次创建成功（传了 `macs` 时含绑定——绑定成功才创建该项），返回控制面分配的 `worker_id`
- `failed`：设备池外 / 已吊销 / 已绑定 / MAC 非法等——该项不创建，其余项不受影响；修正后可重试。失败项带 `index`（请求下标）、`code`（稳定错误码）、`params`（错误参数）与人类可读 `error`

### 示例

```bash
curl -s -X POST "$BASE_URL/workers/batch" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "count": 3,
    "macs": ["00:0c:29:b9:8b:01", "00:0c:29:b9:8b:02", "00:0c:29:b9:8b:03"]
  }'
```

### 成功返回（200）

```json
{
  "succeeded": [
    {"worker_id": "0a1b2c3d4e5f", "hostname": "", "mac": "00:0c:29:b9:8b:01"}
  ],
  "failed": [
    {
      "index": 1,
      "worker_id": "1a2b3c4d5e6f",
      "hostname": "",
      "mac": "00:0c:29:b9:8b:02",
      "error": "device already bound to 0a1b2c3d4e5f: 00:0c:29:b9:8b:02",
      "code": "device_already_bound",
      "params": {"worker_id": "0a1b2c3d4e5f"}
    }
  ]
}
```

### 常见错误

| HTTP 状态码 | 常见原因 |
|---:|---|
| `400` | `macs` 长度不等于 `count` |
| `401` | 缺少 Token 或 Token 错误 |
| `422` | `count` 缺失 / 不在 1–100 范围 / 携带 `name_prefix` 等未知字段 |

---

## GET /workers

### 说明

列出当前所有 Worker 台账。返回结果中的 `mac` 字段来自设备台账（`state/kurrent.db 的 devices 表` 中绑定到该 Worker 的设备）的反查。`dnsmasq/dhcp-hosts.conf` 只是派生投影。

### curl

```bash
curl -s "$BASE_URL/workers" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回示例

```json
[
  {
    "hostname": "worker-01",
    "arch": "x86_64",
    "state": "ready",
    "disks": [
      {
        "agent": "a1b2c3d4e5f6",
        "nqn": "nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
        "iqn": "iqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
        "filename": "0a1b2c3d4e5f.ubuntu.0d26b6f33a89.img",
        "backing": "/home/iscsi_img/0a1b2c3d4e5f.ubuntu.0d26b6f33a89.img",
        "os": "ubuntu",
        "os_version": "24.04",
        "os_tag": "0d26b6f33a89",
        "remark": "",
        "source": {
          "type": "empty",
          "size": "40G"
        }
      }
    ],
    "cd": null,
    "default_disk": "0d26b6f33a89",
    "worker_id": "0a1b2c3d4e5f",
    "mac": "00:0c:29:b9:8b:2d",
    "bound_device": "00:0c:29:b9:8b:2d",
    "readiness": "ready"
  }
]
```

---

## GET /workers/connection-status

### 说明

批量返回全部 Worker 的在线连接状态与总体统计。控制面按存储节点 NVMe-oF 子系统的实时活跃 controller 汇聚每个 Worker 的状态，并统一给出 `summary`；WebUI 与自动化直接消费 `state` 与 `summary`，不在客户端重复判定。统计范围为 NVMe-oF 系统盘。

响应支持条件查询：`ETag` 由 `summary` 与 `workers` 的内容计算，`observed_at` 不参与；请求携带 `If-None-Match` 且内容未变化时返回 `304`（空响应体），并保留 `ETag` 与 `Cache-Control: private, no-cache`。

### 状态语义

| `state` | 含义 |
|---|---|
| `online` | 至少一块 NVMe-oF 系统盘的子系统存在活跃 controller（设备已连接） |
| `offline` | 所属存储节点均可查询，且活跃 controller 为 0 |
| `unknown` | 活跃 controller 为 0，且至少一个所属存储节点不可达或查询失败；不能视为离线 |
| `unconfigured` | 没有 NVMe-oF 系统盘（无系统盘） |

### curl

```bash
curl -s "$BASE_URL/workers/connection-status" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回示例

```json
{
  "observed_at": "2026-12-27T08:00:00+00:00",
  "revision": "9f2c4d1e7a8b3c5d6e0f1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b1c2d",
  "summary": {
    "total": 4,
    "online": 1,
    "offline": 1,
    "unknown": 1,
    "unconfigured": 1
  },
  "workers": [
    {
      "worker_id": "0a1b2c3d4e5f",
      "state": "online",
      "online_disks": 1,
      "total_disks": 1,
      "active_connections": 2,
      "errors": []
    },
    {
      "worker_id": "1a2b3c4d5e6f",
      "state": "offline",
      "online_disks": 0,
      "total_disks": 1,
      "active_connections": 0,
      "errors": []
    },
    {
      "worker_id": "2a3b4c5d6e7f",
      "state": "unknown",
      "online_disks": 0,
      "total_disks": 1,
      "active_connections": 0,
      "errors": [{"agent": "a1b2c3d4e5f6", "error": "agent unreachable: a1b2c3d4e5f6"}]
    },
    {
      "worker_id": "3a4b5c6d7e8f",
      "state": "unconfigured",
      "online_disks": 0,
      "total_disks": 0,
      "active_connections": 0,
      "errors": []
    }
  ]
}
```

### 字段说明

- `summary`：全量 Worker 的分类计数，不受搜索或筛选影响；`total` 为 Worker 总数。
- `workers[]`：按 `worker_id` 排序。`online_disks` / `total_disks` 为纳入统计的 NVMe-oF 系统盘数量，`active_connections` 为所有相关子系统的活跃 controller 总数。
- `errors[]`：`{agent, error}`，列出查询失败的存储节点及原因；`unknown` 时用于定位不可达节点。
- `revision`：`summary` 与 `workers` 内容的 SHA-256 十六进制摘要，与 `ETag` 对应。

### 条件查询

首次请求返回 `200` 与 `ETag`；后续携带 `If-None-Match: "<revision>"`，内容未变化时返回 `304`。

---

## GET /workers/{worker_id}

### 说明

查询单个 Worker 的台账记录。

### Path 参数

| 参数 | 必填 | 说明 |
|---|---:|---|
| `worker_id` | 是 | Worker 编号（12 位小写 hex） |

### curl

```bash
curl -s "$BASE_URL/workers/0a1b2c3d4e5f" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回

返回结构与 `POST /workers` 成功结果一致。

---

## GET /workers/{worker_id}/status

### 说明

查询 Worker 的台账信息，并实时检查：

- `dnsmasq/dhcp-hosts.conf` 中是否存在该 Worker 的 `MAC,hostname` 投影（缺失只表示派生物不一致，绑定权威仍是设备台账）
- Agent 上对应的 disk target 是否存在（按盘 NQN / 派生 IQN 匹配）
- Agent 上对应的 cd target 是否存在

### Path 参数

| 参数 | 必填 | 说明 |
|---|---:|---|
| `worker_id` | 是 | Worker 编号（12 位小写 hex） |

### curl

```bash
curl -s "$BASE_URL/workers/0a1b2c3d4e5f/status" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回示例

```json
{
  "worker": {
    "hostname": "worker-01",
    "arch": "x86_64",
    "state": "ready",
    "disks": [
      {
        "agent": "a1b2c3d4e5f6",
        "nqn": "nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
        "iqn": "iqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
        "filename": "0a1b2c3d4e5f.ubuntu.0d26b6f33a89.img",
        "backing": "/home/iscsi_img/0a1b2c3d4e5f.ubuntu.0d26b6f33a89.img",
        "os": "ubuntu",
        "os_version": "24.04",
        "os_tag": "0d26b6f33a89",
        "remark": "",
        "source": {
          "type": "master",
          "name": "_tpl_ubuntu_2404.img"
        }
      }
    ],
    "cd": null,
    "default_disk": "0d26b6f33a89",
    "worker_id": "0a1b2c3d4e5f",
    "mac": "00:0c:29:b9:8b:2d",
    "bound_device": "00:0c:29:b9:8b:2d",
    "readiness": "ready"
  },
  "actual": {
    "dnsmasq": {
      "hostname": "worker-01",
      "mac": "00:0c:29:b9:8b:2d"
    },
    "disks": [
      {
        "os": "ubuntu",
        "exists": true,
        "target": {
          "nqn": "nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
          "iqn": "nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
          "luns": [
            {
              "lun": 1,
              "backing": "/home/iscsi_img/0a1b2c3d4e5f.ubuntu.0d26b6f33a89.img"
            }
          ]
        }
      }
    ],
    "cd": null
  }
}
```

---

## GET /workers/{worker_id}/boot-diagnostic

### 说明

返回指定 Worker 的**脱敏引导变量诊断投影**（需管理面认证）。判定与固件实际调用的 `/boot-vars` 完全一致，但 DHHC-1 认证密钥与派生 TLS-PSK 只返回存在标志与 `<redacted>` 占位符，绝不下发明文；`ipxe` 为对应的脱敏脚本。

**响应字段**：与 `/boot-vars` JSON 相同的非敏感字段（`menu_default`、`menu_timeout`、`disk_nqn`、`storager_ip`、`hostnqn` 等），另含：

| 字段 | 说明 |
|---|---|
| `available` | 该 Worker 当前是否可下发引导变量（`false` 时 `denial_reason` 给出原因） |
| `denial_reason` | 拒绝原因（如 `no_credential`、`port_not_ready`、`invalid_storager_ip`、`data_plane_family_mismatch`、`backend_unavailable`、`system_resources_unavailable`）；无拒绝为 `null` |
| `nvmeof_secret_configured` | 认证密钥是否已注入（布尔） |
| `nvmeof_tls_psk_configured` | TLS-PSK 是否已注入（布尔） |
| `nvmeof_tls_port` | 数据面 TLS 端口（可用时） |
| `ipxe` | 脱敏 iPXE 脚本（密钥值显示为 `<redacted>`） |

### 示例

```bash
curl -s "$BASE_URL/workers/0a1b2c3d4e5f/boot-diagnostic" \
  -H "Authorization: Bearer $TOKEN"
```

## GET /workers/{worker_id}/disks/status

### 说明

逐盘运行时状态：导出在线、凭据生效、活跃会话、盘占用（逻辑大小 + 物理分配）。盘可能分布在不同 Agent，按盘所属 Agent 分组取状态；凭据为 Worker 级关联展示。进入 WebUI 的 disks Tab 时调用。

### Path 参数

| 参数 | 必填 | 说明 |
|---|---:|---|
| `worker_id` | 是 | Worker 编号（12 位小写 hex） |

### curl

```bash
curl -s "$BASE_URL/workers/0a1b2c3d4e5f/disks/status" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回示例

```json
{
  "worker_id": "0a1b2c3d4e5f",
  "credential": { "worker_id": "0a1b2c3d4e5f", "exists": true, "secret_hash": "d3f4a9c1b2e3d4e" },
  "disks": [
    {
      "os_tag": "0d26b6f33a89",
      "os": "ubuntu",
      "nqn": "nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
      "iqn": "iqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89",
      "exported": true,
      "hosts": ["nqn.2026-07.com.kurrent:host.0a1b2c3d4e5f"],
      "controllers": ["nqn.2026-07.com.kurrent:host.0a1b2c3d4e5f"],
      "size": 42949672960,
      "physical_bytes": 12884901888,
      "error": null
    }
  ]
}
```

### 字段说明

- `exported`：子系统已挂到数据面端口（导出生效）。
- `hosts`：已登记 DHHC-1 认证的 Host NQN（准入白名单）。
- `controllers`：当前活跃的 NVMe/TCP 会话（设备正连接）。
- `size` / `physical_bytes`：盘文件逻辑大小与物理分配（`st_blocks×512`；reflink 共享会重复计数，不代表独占空间）。
- `error`：该盘所属 Agent 不可达时的错误；盘文件缺失时占用字段为 `null`。

## DELETE /workers/{worker_id}

### 说明

删除 Worker。控制面会：

1. 从 `kurrent.db 的 workers 表` 找到该 Worker 的 disk/cd 台账
2. **吊销凭据推送**：向持有其盘的已登记 Agent 推送吊销（Agent 摘除 hosts 登记并清缓存）——删除前唯一一次凭据推送
3. **联动解绑设备**：所有 `bound_worker_id` 为该 Worker 的设备回池（`state=pooled`、`bound_worker_id=null`，设备**不吊销**）——先解绑落盘，解绑失败则中止删除
4. 如果存在 cd target，先删 cd
5. 再删 disk target
6. 从 `kurrent.db 的 workers 表` 删除该 Worker
7. **清空该 Worker 的凭据痕迹**：删掉 `state/kurrent.db 的 credentials 表` 的密钥条目与该 Worker 的推送台账（审计 `credential.forget`）。Worker 已不存在，若留下孤儿条目它既不可见（`GET /credential` 对不存在的 Worker 返回 404）也不可删，且同 id 的 Worker 重建时会**静默继承旧密钥**并把旧钥推给新机器的盘
8. hostname 非空时从 `dnsmasq/dhcp-hosts.conf` 删除 `mac,hostname` 这一行（dnsmasq 自监听文件变化，无需 HUP）

`POST /workers/delete/batch` 同样联动解绑并清理凭据痕迹。

### Path 参数

| 参数 | 必填 | 说明 |
|---|---:|---|
| `worker_id` | 是 | 要删除的 Worker 编号（12 位小写 hex） |

### Query 参数

| 参数 | 必填 | 默认值 | 说明 |
|---|---:|---|---|
| `delete_disk` | 否 | `false` | 是否连 backing `.img` 文件一起删除 |
| `ignore_missing_target` | 否 | `false` | 删除时若 Agent 返回 `404 iqn not found`，是否忽略继续执行；盘所在 Agent 的登记已删除时同义（ignore=false 报 404 `agent not registered`，ignore=true 视为已缺失，凭据推送跳过并记审计） |

### curl

只删 target，保留 `.img`：

```bash
curl -s -X DELETE "$BASE_URL/workers/0a1b2c3d4e5f?delete_disk=false" \
  -H "Authorization: Bearer $TOKEN"
```

连 `.img` 一起删：

```bash
curl -s -X DELETE "$BASE_URL/workers/0a1b2c3d4e5f?delete_disk=true" \
  -H "Authorization: Bearer $TOKEN"
```

忽略 Agent 上 target 已不存在的情况：

```bash
curl -s -X DELETE "$BASE_URL/workers/0a1b2c3d4e5f?delete_disk=true&ignore_missing_target=true" \
  -H "Authorization: Bearer $TOKEN"
```

### 成功返回示例

```json
{
  "deleted": "0a1b2c3d4e5f",
  "delete_disk": false,
  "dnsmasq_removed": true
}
```

---

## POST /workers/delete/batch

### 说明

批量删除 Worker。每项独立执行，**单项失败不影响其余**，返回 `succeeded` / `failed` 汇总。

每个 Worker 的处理与单删（`DELETE /workers/{worker_id}`）一致（删 CD/系统盘 target → 移台账 → 移除 dnsmasq 绑定），全部成功项统一保存台账并**只 reload 一次** dnsmasq。不存在的 Worker 计入 `failed`（`worker not found`）。

### 请求体字段

| 字段 | 必填 | 默认值 | 说明 |
|---|---:|---|---|
| `worker_ids` | 是 | — | 要删除的 Worker 编号数组 |
| `delete_disk` | 否 | `false` | 是否连 backing `.img` 文件一起删除 |
| `ignore_missing_target` | 否 | `false` | 删除时若 Agent 返回 `404 iqn not found`，是否忽略继续执行；盘所在 Agent 的登记已删除时同义（ignore=false 报 404 `agent not registered`，ignore=true 视为已缺失，凭据推送跳过并记审计） |

### curl

```bash
curl -s -X POST "$BASE_URL/workers/delete/batch" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "worker_ids": ["0a1b2c3d4e5f", "1a2b3c4d5e6f"],
    "delete_disk": false,
    "ignore_missing_target": true
  }'
```

### 成功返回示例

```json
{
  "succeeded": [
    {"worker_id": "0a1b2c3d4e5f", "hostname": "worker-01"}
  ],
  "failed": [
    {"worker_id": "2a3b4c5d6e7f", "error": "worker not found: 2a3b4c5d6e7f"}
  ]
}
```

---
