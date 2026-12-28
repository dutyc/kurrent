# 故障排查

故障按现象定位：先判断失败发生在哪一段边界，再进入对应组件检查。单组件的局部失败表见对应任务页，跨组件定位、证据采集与恢复路径集中于此。

## 先定位失败边界

- **浏览器或 CLI 无法登录**：管理面 443 / nginx / 控制面；`curl -k https://<控制面IP>/healthz`；nginx 日志。
- **能登录但 Agent 非 `ok`**：控制面 → Agent 4840；`kurrent agents list`；节点 `spec.agent.advertiseUrl`。
- **设备没有 DHCP/DHCPv6 应答**：dnsmasq / PXE 网段；设备网段、`interface=`、防火墙 67/UDP、547/UDP 与 ICMPv6 RA。
- **有 DHCP/DHCPv6 但无 TFTP 下载**：TFTP 根 / 69（TFTPv4/TFTPv6）；TFTP 根文件、权限与 IPv6 路由。
- **iPXE 卡在引导 HTTPS**：boot CA / TLS 证书 / 端口（签名固件默认 4443，未签名调试脚本 `KURRENT_HTTPS_PORT` 默认 443）；固件构建使用的 boot CA、叶证书 SAN（含 IPv6 地址）与端口。
- **设备不入池**：部署注册窗口 / TPM AK / Secure Boot / 吊销；Devices 页窗口状态与证明列；设备上报。
- **菜单为空或循环重启**：绑定 / 系统盘 / 默认盘；Worker 详情；`/boot-vars` 投影。
- **菜单后数据面连接失败**：4421 / tlshd / 凭据；`kurrent host check --role storage`；凭据推送状态。
- **系统启动后认证失败**：凭据轮换 / 对账；`kurrent workers credential show`。

## 控制面未就绪

```bash
docker logs kurrent-control-plane
kurrent config status
curl -k https://<控制面IP>/healthz
```

- `/healthz` 返回 503：启动期派生件失败，`config status` 会列出启动错误；修复声明后重跑 `kurrent init`。
- `init` 非零退出并报告回滚：新声明未通过启动检查；回滚只恢复声明文件，证书等派生物以 `config status` 为准。
- `configHash` 与 `config show` 不一致：运行态没有加载当前声明，重新执行 `kurrent init`。
- `init` 报状态根或 `~/.kurrent` 属主不符：按提示执行 `sudo chown -R "$(id -u):$(id -g)" <路径>`，不要以 root 重跑。
- `init` 报仓库内存在旧状态：确认迁移后加 `--adopt-state` 重跑；`bootstrapping` 记录与交换包保留时，修复后重跑从凭据交换继续。
- `init` 报状态根不存在而部署记录仍在：从备份恢复状态根，或删除 `<state>/deployment.yaml` 后重新部署；`kurrent deployment show` 可确认记录内容。

## Agent 非 ok

```bash
kurrent agents list
docker logs storager-agent
docker logs kurrent-nvmet-host
```

| 检查 | 说明 |
| --- | --- |
| 控制面能否访问 `spec.agent.advertiseUrl` | 默认 `https://<节点地址>:4840`（IPv6 地址使用方括号）；检查防火墙与地址声明 |
| Agent 是否反复重启 | 常见原因是控制面 443 不可达，或 `bootstrap/agent.token` 缺失 |
| 证书是否被吊销 | Agent 启动自检失败会阻止服务；用新 bootstrap token 重新 `join` |

恢复被吊销节点：

```bash
kurrent token create --agent-id <agent_id>
# 在存储节点执行
kurrent join https://<控制面地址> --token <token> --agent-id <agent_id> --storager-ip <data-plane-ip>
```

旧证书无需手工删除；agent 启动自检会重新 enroll。

## 设备不入池

1. 确认 Devices 页的部署注册窗口处于开启状态，且未超过 TTL 与放行额度。
2. 确认设备上报携带有效 TPM AK：首次启动应执行 `akgen` 与 `akpub`，且 Secure Boot 已开启。
3. 确认设备未被吊销；`revoked` 条目不会因重新上报自动恢复。
4. 检查控制面审计与日志中是否有 `/devices/report` 记录。

窗口关闭后未知设备的上报不入池、不写台账，只留拒绝审计。没有窗口外的注册通道。

## IPv6 首跳

- 确认 dnsmasq 已生成 RA 与 DHCPv6 池（`spec.networking.ipv6`），设备侧放通 UDP 547/546、UDP 69（TFTPv6）与 ICMPv6 RA。
- 确认 DHCPv6 option 59 对 UEFI PXE 下发 `tftp://[<控制面地址>]/snponly.efi`（`boot_firmware=full` 设备下发 `ipxe.efi`）、对 iPXE 用户类下发 `https://[<控制面地址>]:<端口>/boot/ipxe`；IPv6-only 下未签名默认固件通过 `ifconf --any` 并发初始化 IPv6 与 DHCPv4（有界超时，任一成功即取消另一族），在 `${next-server}` 缺失时链 DHCPv6 option 59 下发的 `${netX.dhcpv6/filename}`，不再依赖 `${next-server}`。`/boot/ipxe` 在未声明 `spec.networking.ipv6` 时返回 404。
- `/boot/ipxe` 与 `boot.ipxe.cfg` 复用预置的 `controller_ip`、`https-port`、`https-url`；证书 SAN 须覆盖设备访问的 IPv6 地址，URL 中 IPv6 使用方括号。
- IPv6-only 下没有 DHCPv6 静态主机名/DUID 绑定，主机名为空属正常；设备身份取 `${netX/mac}`，`/boot-vars` 以 MAC 从设备台账识别。`dhcp-hosts.conf` 的 MAC→主机名映射只作用于 IPv4。
- Secure Boot 固件默认在运行时发现控制面地址：显式 `CONTROLLER_IP` 优先，其次 DHCPv4 `next-server`，再次 DHCPv6 option 59 HTTPS URL 的主机地址；option 59 的端口与路径被忽略，连接使用内嵌 boot CA 与引导端口（默认 4443）。`/boot-assets` 的 `secureboot.status=ok` 与证书 SAN 覆盖相应地址同样适用。
- IPv4 与 IPv6 首跳脚本、配置渲染、`/boot/ipxe` 端点，以及 IPv6-only、双栈与 Secure Boot 动态 IPv6 控制面已在本地 QEMU/OVMF 环境验证；8 个发行版均已通过真实控制面完成完整冷启动验收（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot），双栈部署下的 IPv6 引导已在 7 个 Secure Boot + TPM 发行版验证到登录提示符与 TPM `proven`，不声明 IPv4 的 IPv6-only 控制面部署与 8 个发行版的 IPv6-only 矩阵（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot）也已通过验收。真机硬件尚未验证。

## 引导被拒绝

| 检查 | 入口 |
| --- | --- |
| 设备是否已绑定 Worker | Devices 页；绑定权威是设备台账 |
| Worker 是否有系统盘与默认盘 | Worker 详情；无默认盘时控制面返回 `menu-default=reboot` |
| TPM 证明强制是否被关闭 | Devices 页部署注册窗口面板；默认开启，关闭后未通过证明的已绑定设备也可取得菜单变量（凭据仍不注入） |
| `/boot-vars` 是否返回完整连接信息 | `GET /boot-vars`，核对 `disk-nqn`、`storager-ip`、端口与 PSK |

## 数据面连接失败

```bash
kurrent host check --role storage
docker logs kurrent-nvmet-host
ss -tlnp | grep 4421
```

- 宿主内核需要 `CONFIG_NVME_TCP_TLS`、`CONFIG_NVME_TARGET_TCP_TLS`、`CONFIG_NVME_KEYRING`，且 `tlshd >= 1.5.0` 常驻。
- `/capabilities` 的 `port.ready` 应为 `true`；`4421` 未监听时查 nvmet-host 建口日志。
- 引导被拒绝且没有明文回退：检查凭据是否已推送到持有该盘的 Agent。

## 凭据未送达

```bash
kurrent workers credential show 0a1b2c3d4e5f
```

输出包含密钥哈希前缀与逐 Agent 推送状态。推送失败由控制面周期对账重试；检查 `spec.credentials.reconcileIntervalSeconds`、Agent 连通性与节点是否持有该盘。

明文只应出现在控制面与 Agent 的 0600 状态文件、存储节点 configfs 与内核 `.nvme` keyring。需要进一步定位时使用哈希前缀与推送状态，不打印密钥。

## 证书被吊销

```bash
kurrent cert components
kurrent cert list
```

- 人员证书：`kurrent cert revoke <name> [--serial HEX]`，下一次 TLS 握手生效。
- 组件证书：`kurrent cert revoke-component <agent_id>`，写 nodes CRL 并删除该节点 bootstrap token。
- 恢复节点：签发新 token 后重新 `join`，见「Agent 非 ok」。

## 设备身份、TPM 证明与引导信任

设备身份是 TPM 2.0 AK，证明随 `/boot-vars` 提交。控制面把拒绝原因写入 `boot_vars.credential` 审计与设备记录的 `attestation.last_reason`，Devices 页的证明列与展开行显示状态和原因码。

| 原因码 | 含义 | 处置 |
| --- | --- | --- |
| `no_tpm` | 上报未携带有效 AK（无 TPM 或固件未接入 TCG2） | 确认目标机有 TPM 2.0 且固件已开启；Secure Boot 状态见下一行 |
| `missing_tpm_fingerprint` | 有 AK 但缺少 EK 公钥指纹 | 更新固件并使用新镜像引导上报 |
| `invalid_tpm_fingerprint` | 指纹格式非法 | 检查固件上报字段是否为 64 位 hex |
| `fingerprint_unpinned` | 已有 AK 的旧记录未固定指纹 | 删除设备记录后在部署注册窗口内重新注册 |
| `tpm_fingerprint_mismatch` | 已固定 TPM 指纹与本次上报不一致 | 核对是否更换主板或清除 TPM；走设备层解绑、吊销、清除后重新注册 |
| `sb_disabled` | 注册期上报 `sb=0`，Secure Boot 未开启 | 在固件设置中开启 Secure Boot，预置站点信任库后重新入池 |
| `window_closed` | 未知 MAC 在窗口关闭或额度用尽时上报 | 按需开启部署注册窗口后重新上报 |
| `ak_unregistered` | 设备尚无 AK 身份 | 在部署注册窗口内带 AK 上报完成认领 |
| `missing_mac` | `/boot-vars` 未带 MAC，主机名也无法定位设备 | 引导脚本以 `${netX/mac}` 作为 `mac` 参数 |
| `nonce_invalid` | nonce 缺失、已使用、过期或与 MAC 不符 | 重新请求 `/devices/challenge` 后重试，不要复用旧 nonce |
| `quote_invalid` | quote 结构、extraData 或签名不符；v2 信封版本未知或与 v1 字段混用 | 确认固件 quote 对 PCR 0/2/4/7 做 SHA-256，且 extraData 原样等于 nonce |
| `algorithm_unsupported` | v2 信封的 `signature.alg` 与实际 AK 类型不符 | 核对固件 `ak-type` 与信封 `signature.alg`（ECC → `ecdsa-sha256-p256`，RSA → `rsassa-pkcs1v15-sha256-2048`） |
| `pcr_mismatch` | PCR 摘要与平台基线不一致（固件或启动配置变更） | 核对变更后在设备详情点击「批准新基线」，设备下次启动重新证明 |
| `baseline_approved` | 基线刚被批准，等待下次证明 | 重启设备完成一次证明 |

- **引导 HTTPS 被拒**：服务器证书无法链到固件内嵌的 boot CA；核对固件构建用的 `BOOT_CA_CERT` 与控制面 `state/pki/ca/boot/ca.crt`，以及 4443 叶证书 SAN 是否覆盖设备访问的 IPv4/IPv6 地址。
- **访问第二个 HTTPS 主机被拒**：boot CA 为全局单锚；统一引导 HTTPS 入口与证书，其余流量走 TFTP/HTTP。
- **TLS 握手失败**：服务端 TLS 高于 1.2 或套件不兼容；服务端限制到 TLS 1.2。
- **`${quote}` / `${quote-sig}` 为空**：TPM 命令失败或设备没有 TPM；检查固件日志，无 TPM 设备不入池。
- **`device.claim rejected reason=ak_mismatch`**：已登记的 AK 与本次上报不一致；AK 不可在线更换，删除登记后在部署注册窗口内重新入池。
- **`device.claim rejected reason=not_pooled`**：设备已绑定，匿名认领只对池中设备开放；先解绑回池，再启动设备完成认领。已吊销设备不更新、不复活。reason=`sb_disabled` 表示上报时 Secure Boot 未开启；绑定无 TPM 身份的设备会返回 409，同样先启动认领再绑定。

## 收集证据

| 证据 | 位置 |
| --- | --- |
| 控制面启动与派生件 | `docker logs kurrent-control-plane`；`kurrent config status` |
| 管理面请求决策 | 状态根下 `control-plane/state/audit.db 的 auth_audit 表`（`kurrent deployment show` 查看状态根） |
| 操作轨迹 | WebUI Operations / `kurrent ops list` |
| Agent 与数据面 | `docker logs storager-agent`、`docker logs kurrent-nvmet-host` |
| 引导链状态 | WebUI「引导链」/ `GET /boot-assets` |
| 部署探针 | `bash tests/deploy/probe_edge.sh` |

审计写入失败时请求返回 503（fail-closed）。提交问题时附上时间窗口、设备 MAC 与 Worker id，不要附带私钥、token、PSK 或 `admin.conf`。

## 接下来

- [部署](../setup/deployment.md)
- [日常运维](./operations.md)
- [引导链](../concepts/boot-chain.md)
- [存储与数据面](../concepts/storage.md)
- [构建签名固件](./build-firmware.md)、[交付签名固件](./deploy-firmware.md)
