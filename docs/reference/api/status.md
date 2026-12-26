---
title: "控制面状态"
---

# 控制面状态

只读聚合快照端点，供管理界面、CLI 与自动化客户端以标准 HTTP 轮询获取控制面当前状态。

## GET /status

### 说明

返回控制面当前状态快照：Worker、设备池、Agent（含实时探测）、引导链资产、部署注册窗口与最近 10 条操作。端点只读，不写入台账、不记录操作审计；Agent 条目会按其现有查询语义访问已登记且启用的 Agent（`/healthz` 与 `/capabilities`）。

需管理面认证：主体类 `human` 或 `automation`（与 `/config`、`/settings/*` 相同）。

- 单个分量查询失败时，该字段返回 `null`，原因写入 `errors`；其余分量照常返回，不伪造默认数据。
- 响应设置 `ETag`（内容派生的稳定版本标识，格式为带引号的 `revision`）与 `Cache-Control: private, no-cache`。
- 请求带 `If-None-Match` 且命中当前 `ETag` 时返回 `304 Not Modified`，响应体为空，客户端复用上一次快照。支持弱比较标记前缀 `W/`、逗号分隔列表与 `*`。
- `revision` 不计入 `observed_at` 与 `enrollment_window.remaining_seconds` 等每秒变化的倒计时字段；窗口开启期间响应仍返回 `remaining_seconds`，未变化时保持 `304`。
- 这是标准 REST 条件查询契约，客户端按固定间隔轮询（WebUI 为 15 秒），不使用 WebSocket/SSE 或前端专用消息协议。

### curl

```bash
curl -s -D - "$BASE_URL/status" \
  -H "Authorization: Bearer $TOKEN"
```

保存响应头中的 `ETag` 后发起条件请求：

```bash
curl -s -D - "$BASE_URL/status" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'If-None-Match: "<revision>"'
```

内容未变化时返回 `304` 且无响应体。

### 成功返回

```json
{
  "observed_at": "2026-12-19T10:00:00+00:00",
  "revision": "3f2c...",
  "workers": [
    {
      "hostname": "",
      "arch": "x86_64",
      "state": "registered",
      "cd": "",
      "disks": [],
      "boot": {},
      "default_disk": null,
      "menu_default": null,
      "worker_id": "0a1b2c3d4e5f",
      "mac": null,
      "bound_device": null,
      "readiness": "idle"
    }
  ],
  "devices": [
    {
      "mac": "00:0c:29:b9:8b:2d",
      "uuid": null,
      "state": "pooled",
      "bound_worker_id": null,
      "identity": null,
      "attestation": {"state": "unproven", "last_at": null, "last_reason": null},
      "source": "manual",
      "fingerprint": {},
      "boot_firmware": "snponly",
      "first_seen": "2026-12-19T09:58:00+00:00",
      "last_seen": null,
      "pcr_baseline": null
    }
  ],
  "agents": [
    {
      "id": "a1b2c3d4e5f6",
      "base_url": "https://192.168.80.3:4840",
      "enabled": true,
      "role": {"disk": true, "cd": false},
      "tags": ["storage"],
      "health": "ok",
      "capabilities": {"backend": "nvmet"}
    }
  ],
  "boot_assets": {
    "firmware": [
      {
        "path": "/tftp/snponly.efi",
        "host_path": "tftp/snponly.efi",
        "status": "missing",
        "mode": "uefi",
        "label": "UEFI",
        "file": "snponly.efi",
        "tag": "efi64"
      }
    ],
    "stage2": [
      {"path": "/tftp/boot.ipxe", "host_path": "tftp/boot.ipxe", "status": "missing", "file": "boot.ipxe"}
    ],
    "menu": {"status": "unavailable", "items": 0},
    "ipv6": {"bootfile_urls": []},
    "secureboot": {
      "present": false,
      "status": "missing",
      "manifest_present": false,
      "manifest_matches": false,
      "noshell_matches": false,
      "signer": null,
      "signer_present": false,
      "built_at": null,
      "upstream_commit": null,
      "tofu": null,
      "boot_https_port": 4443,
      "port_matches": false,
      "boot_ca_present": true,
      "boot_ca_sha256": "<sha256>",
      "boot_ca_matches": false,
      "controller_source": null,
      "controller": null,
      "controller_url_host": null,
      "controller_matches": false,
      "declared_boot_ips": ["127.0.0.1"],
      "artifacts": {
        "snponly": {"file": "snponly-sb.efi", "path": "/tftp/secureboot/snponly-sb.efi", "present": false, "sha256": null, "size": null, "sha256_matches": false, "size_matches": false, "matches": false},
        "ipxe": {"file": "ipxe-sb.efi", "path": "/tftp/secureboot/ipxe-sb.efi", "present": false, "sha256": null, "size": null, "sha256_matches": false, "size_matches": false, "matches": false}
      },
      "noshell_artifacts": {}
    }
  },
  "enrollment_window": {
    "open": false,
    "opened_at": null,
    "ttl_minutes": null,
    "closes_at": null,
    "remaining_seconds": 0,
    "max_devices": null,
    "admitted": 0,
    "remaining_devices": null,
    "quota_exhausted": false,
    "platform_enrolled": [],
    "limits": {"ttl_minutes_min": 1, "ttl_minutes_max": 60, "max_devices": 1000}
  },
  "recent_operations": [
    {"id": 2, "ts": "2026-12-19T09:59:00+00:00", "op": "workers.write", "status": "ok"}
  ],
  "errors": {}
}
```

### 字段说明

| 字段 | 说明 |
|---|---|
| `observed_at` | 本次快照生成时间（ISO 8601）；`304` 响应不包含该字段，客户端沿用上次时间 |
| `revision` | 快照内容（不含 `observed_at` 与 `enrollment_window.remaining_seconds`）规范化 JSON 的 SHA-256；与 `ETag` 引号内的值一致 |
| `workers` | Worker 列表（与 `GET /workers` 同口径）；失败时为 `null` |
| `devices` | 设备池全量列表（与 `GET /devices?state=all` 同口径）；失败时为 `null` |
| `agents` | Agent 列表与实时探测结果（与 `GET /agents?live=true` 同口径；单个 Agent 探测失败记在条目的 `health` / `error`）；失败时为 `null` |
| `boot_assets` | 引导链资产清单（与 `GET /boot-assets` 同口径）；失败时为 `null` |
| `enrollment_window` | 部署注册窗口状态（与 `GET /settings/enrollment-window` 同口径，含 `remaining_seconds` 等动态字段）；失败时为 `null` |
| `recent_operations` | 最近 10 条操作记录（按 `id` 新到旧，与 `GET /operations?limit=10&order=desc` 的 `entries` 同口径）；失败时为 `null` |
| `errors` | 分量名到错误信息的映射，键为 `workers` / `devices` / `agents` / `boot_assets` / `enrollment_window` / `recent_operations`；无失败时为空对象 |

### 常见错误

| HTTP 状态 | 常见原因 |
|---:|---|
| `304` | `If-None-Match` 命中当前 `ETag`，内容未变化，响应体为空 |
| `401` | 缺少或无效凭据 |
| `403` | 主体类不符或无权访问 |

单个分量查询失败不会返回 5xx，而是该分量为 `null` 并在 `errors` 中说明。
