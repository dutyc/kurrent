# 固件平台参考

固件平台侧的参考包括补丁集、设备信息字段、网卡支持矩阵、Target 配置与服务端错误。固件与主仓库之间的接口（命令、NV、未签名调试的 TOFU、挑战-证明与启动变量）见[固件契约](./firmware-contract.md)；构建与产物选择见[构建签名固件](../tasks/build-firmware.md)，部署见[交付签名固件](../tasks/deploy-firmware.md)。

## 能力概览

| 能力 | 内容 | 参考 |
| --- | --- | --- |
| NVMe/TCP SAN 引导 | 固件内置 `nvmetcp` 驱动，经 TLS 1.3 PSK 连接数据面，完成 DH-HMAC-CHAP 认证后引导系统盘 | [引导链](../concepts/boot-chain.md)、[固件引导流程](#固件引导流程) |
| 凭据接力 | 安装 NBCT 凭据表，initramfs 读取 NBFT/NBCT 并以同一凭据重连 rootfs | [交接给内核](../concepts/boot-chain/handover.md) |
| 网卡支持 | 原生驱动、协议层路径与不支持范围 | [网卡支持](#网卡支持) |
| 发行版矩阵 | 8 个发行版的母盘定制与完整冷启动验收 | [发行版矩阵](./distributions.md) |
| Secure Boot | 签名首跳、内嵌 boot CA 与平台密钥注册 | [构建签名固件](../tasks/build-firmware.md)、[交付签名固件](../tasks/deploy-firmware.md)、[预置目标机信任库](../tasks/enroll-platform-keys.md) |
| 无控制台 shell | `--no-console-shell` 构建移除 shell 与 Ctrl-B、失败重启的产物 | [构建签名固件](../tasks/build-firmware.md#产物) |

## 固件引导流程

固件侧从首跳到交接的顺序如下；控制面准入、变量投影与信任边界见[引导链](../concepts/boot-chain.md)。

1. **首跳与脚本入口**：UEFI 加载经 `db` 验证的签名产物 `snponly.efi` 或 `ipxe.efi`。镜像内嵌引导脚本、boot CA 与引导 HTTPS 端口；`embed/auto.ipxe` 用 `ifconf --any` 并发初始化 IPv6 与 DHCPv4，`${next-server}` 存在时链 `tftp://${next-server}/boot.ipxe`，否则链 DHCPv6 option 59 下发的 `${netX.dhcpv6/filename}`（`/boot/ipxe` 的 HTTPS 地址），由此取得经 boot CA 锚定的菜单、变量与挑战端点。
2. **身份与投影**：固件从 `${netX/mac}` 取 MAC，`akgen`/`akpub` 导出 TPM AK，`quote` 对 PCR 0/2/4/7 生成证明；`/devices/challenge` 与 `/boot-vars` 验证后下发 `disk-nqn`、`storager-uri-host`、`nvmeof-secret`、`nvmeof-tls-psk`、`nvmeof-tls-port` 等变量。命令与变量字段见[固件契约](./firmware-contract.md)。
3. **NVMe/TCP 会话**：`sanboot nvme://<storager-uri-host>:<trsvcid>/<disk_nqn>?...` 由 `nvmetcp` 驱动处理。IPv6 URI 主机带方括号，固件在建立连接与写入 NBCT 前归一化为裸地址。URI 端口等于 `tls_trsvcid` 时，连接先完成 TLS 1.3 PSK 握手（PSK identity 为 `NVMe0R01 <hostnqn> <subsysnqn>`），再进入 NVMe/TCP 协议阶段；否则为明文连接，仅用于本地测试目标，生产路径没有明文回退。
   - 管理连接：建立 TCP/TLS 连接后发送 ICReq/ICResp，再以 Connect 建立管理队列（qid 0）；target 要求认证时执行 DH-HMAC-CHAP（Negotiate → Challenge → Reply → Success1），随后依次 Property Set（`CC.EN=1`）、Identify Controller、Identify Namespace。
   - I/O 连接：Identify Namespace 成功后打开第二条连接，重复 TCP/TLS 与 ICReq/ICResp，再以 Connect 建立 I/O 队列（qid 1）；完成后进入就绪状态提供块读写。
4. **暴露与交接**：`sanboot` 将目标盘作为 EFI Block I/O 设备暴露给盘内 GRUB 与内核；固件安装 NBCT ACPI 表，写入 target、端口、子系统 NQN、Host NQN、DHHC-1 密钥与 TLS 参数。内核启动后 initramfs 的 `nvmeof-connect` 读取 NBFT/NBCT，并以 `--tls` 在同一端口重连 rootfs。

排查连接阶段问题时以 `DEBUG=nvmetcp:3` 或 `DEBUG=nvmetcp,nvmetcp_auth:3` 重建固件；成功会话应出现 `sending Property Set (CC)`、`namespace 1: N blocks of 4096 bytes` 与 `I/O queue established`。

## 补丁集

补丁按文件名顺序应用，任一补丁无法应用到固定基线即构建失败。当前补丁链为 14 个：

| 编号 | 名称 | 内容 |
| --- | --- | --- |
| 0001 | `realtek-adaptation` | RTL8125 全系与 RTL8126 原生驱动适配 |
| 0002 | `makefile-ipxe-debug` | debug 目标继承完整网卡驱动集 |
| 0003 | `snponly-local-boot` | 本地介质引导时回退接管 SNP/NII/MNP 设备 |
| 0004 | `device-info-collection` | SMBIOS 内存字段与 PCI 网卡芯片名 |
| 0005 | `nvmeof-adaptation` | NVMe/TCP SAN 驱动、DH-HMAC-CHAP、认证时序修复与 `hostnqn` |
| 0006 | `efi-nvs-backend` | EFI 变量 NVS 后端，含空块删除语义 |
| 0007 | `tofu-fingerprint` | TOFU 指纹固定与校验 |
| 0008 | `nvclear-command` | 清除 NVRAM 中 TOFU 指纹与信任锚的 `nvclear` 命令 |
| 0009 | `nvmetcp-nbct-acpi-table` | NBCT ACPI 表与内核凭据交接 |
| 0010 | `tls13-psk` | TLS 1.3 PSK 客户端与记录层 |
| 0011 | `tpm-attestation` | TPM 2.0 AK 创建与持久化、PCR quote，导出 `akgen` / `akpub` / `quote` |
| 0012 | `sbenroll` | Secure Boot 平台密钥注册命令 `sbenroll`（按 PK → KEK → db 写入，幂等，结果写入 `sbenroll-result`） |
| 0013 | `dhcpv6-bootfile-host` | 从 DHCPv6 option 59 派生 `bootfile-host` / `bootfile-uri-host`（接受 https URL 中的 IPv4 或方括号 IPv6 字面量主机） |
| 0014 | `ifconf-any-family` | `ifconf --any` 并发初始化地址族，任一成功即取消其余配置器 |

除补丁外，`embed/auto.ipxe` 是构建级 EMBED 资产，经 `EMBED=` 编译进所有 `pxe-uefi` 与 `direct-uefi` 产物，不参与补丁序列。补丁的许可边界不完全一致：RTL8125/8126 适配部分仅按 GPL-2.0 授权，不得以 UBDL 再分发；其余自研补丁按其文件头声明授权。再分发前应阅读 `patches/README`。

## 设备信息字段

固件采集四组设置，经 HTTP GET 上报：

| 组 | 设置 | 来源 |
| --- | --- | --- |
| 身份 | `uuid`、`manufacturer`、`product`、`serial`、`board-serial`、`asset` | SMBIOS type 1/2/3 |
| CPU | `cpuvendor`、`cpumodel` | CPUID |
| 内存 | `mem-total`、`mem-type`、`mem-speed` | SMBIOS type 17（补丁 0004） |
| 网卡 | `netX/mac`、`netX/chip`、`netX/busid`、`netX/bustype`、`netX/linktype` | netdev 设置；`chip` 由补丁 0004 启用 |

数值设置按 iPXE 约定以十六进制展开，服务端需同时兼容十六进制与十进制解析。字符串可能包含空格与特殊字符，上报前应确认 URL 编码行为。

无 SMBIOS type 17 的环境取不到内存字段；SNP 引导时 `${netX/chip}` 显示 `snpnet`，只有原生驱动才显示芯片型号。字段级契约见[固件契约](./firmware-contract.md#设备上报)。引导脚本的设备身份 MAC 取 `${netX/mac}`，不使用仅由 DHCPv4 提供的 `${mac}`。

## 网卡支持

适配重点是 2.5G/5G 及以上速率网卡；千兆与百兆网卡维持上游基线既有支持，不再新增适配。以下依据上游基线加定制补丁的驱动设备表与实测记录整理，上游升级后范围可能变化。

### 原生驱动

- **Intel e1000e 全系（82540 至 I219 最新步进）**：`intel.c`；物理机实测通过（`direct-uefi`）。
- **Intel I210 / I211 / I350 / 82576**：`intel.c`；含服务器常见 I350。
- **Intel I225 / I226（2.5G）**：`intel.c`；全步进覆盖。
- **Intel 82599 / X540 / X550 / X553 / X552（10G）**：`intelx.c`；含 X553-AT。
- **Intel X710 / XL710（10G / 40G）**：`intelxl.c`；服务器常见。
- **Intel E810 / E823（25G / 100G）**：`ice.c`；新驱动。
- **Realtek RTL8136 / 8139 / 8129 / 8167 / 8168 / 8169**：`realtek.c`；上游基线。
- **Realtek RTL8125 全系（2.5G）**：`realtek.c`（0001）；物理机 DHCP 实测通过。
- **Realtek RTL8126（5G）**：`realtek.c`（0001）；编译验证通过；待硬件实测。
- **Marvell/Aquantia AQC100-114（10G / 5G / 2.5G）**：`aqc1xx.c`；设备表全系覆盖。
- **Broadcom BCM57xx 千兆**：`tg3`；覆盖广。
- **Broadcom BCM5706/5708 等**：`bnx2`；1G/10G 旧系。
- **Broadcom NetXtreme-E（BCM957xxx）**：`bnxt`；服务器新系。
- **virtio / vmxnet3 / ENA / GVE / netvsc**：虚拟化场景。
- **AX88179、LAN7800、SMSC95xx/75xx、DM96xx、CDC ECM/NCM**：USB 网卡仅此几类。

### 协议层

服务器网卡自带 UEFI SNP 栈时，可不在固件内移植驱动，直接使用 `snponly.efi`。该路径只覆盖 UEFI；传统 BIOS/UNDI 产物不在当前构建清单内。

| 网卡 | 路径 | 备注 |
| --- | --- | --- |
| Mellanox ConnectX-4 / 5 / 6 / 7（25G-100G） | `pxe-uefi/snponly.efi` 或 `direct-uefi/snponly.efi` | 零适配；受 SNP 的 iSCSI 挂起缺陷影响 |
| Broadcom bnx2x 系（BCM57710/57711/57712/57800/57810/57840） | 同上 | 卡自带官方引导 ROM；受 SNP 的 iSCSI 挂起缺陷影响 |

### 不支持

| 网卡 | 场景 | 备注 |
| --- | --- | --- |
| Realtek USB RTL8152 / 8153 / 8156 | USB-C 转 RJ45 | iPXE 无此驱动 |
| Intel AX、Realtek 88 系列等现代 WiFi | 笔记本无线 | 仅有旧式 prism2/rtl818x |

### 已知问题

- **Realtek RTL8168 部分版本**：原生驱动初始化挂起，需回退到 `snponly`。
- **SNP 的 iSCSI 挂起缺陷**：影响所有只能走固件 SNP 驱动的网卡；`snponly` 路径同样有此风险。
- **Intel I219**：带 `INTEL_PBSIZE_RST` / `NO_PHY_RST` 特殊处理，属于历史缺陷修复。
- **Marvell/Aquantia AQC**：官方轻量实现，链路依赖硬件自协商；AQC113 动态固件加载未实现，固件空白时返回 `-ENOTSUP`。
- **82599 / X550（SFP+）**：兼容性依赖光模块质量。

### 实测记录

| 日期 | 网卡 | 固件 | 结果 |
| --- | --- | --- | --- |
| 2026-08-07 | Realtek RTL8125 | SNP 固件 | iSCSI 挂载挂起 |
| 2026-08-09 | Realtek RTL8168 | 原生驱动 | 部分版本初始化挂起，SNP 回退 |
| 2026-08-10 | Intel e1000（82540EM 等） | `direct-uefi` | 通过 |
| 2026-08-11 | Realtek RTL8125 | 定制固件（0001） | 正常 |

选择顺序：

1. 优先使用原生驱动覆盖的网卡。
2. 无原生驱动但自带 UEFI 引导 ROM 的服务器卡使用 `snponly` 产物，并评估 SNP 的 iSCSI 挂起风险。
3. RTL8126 在生产部署前应在目标主板验证。

USB 网卡与 WiFi 不作为无盘引导路径。

## IPv6 首跳

首跳支持 IPv4 与 IPv6 双栈。IPv4 使用 DHCPv4 `next-server` 与 TFTP；IPv6 使用 RA/DHCPv6 地址、TFTPv6（UDP 69）首跳固件与 DHCPv6 option 59：

- dnsmasq 通过 DHCPv6 option 59（`option6:bootfile-url`）向 UEFI PXE 下发 `tftp://[<控制面地址>]/snponly.efi`，向 iPXE 用户类下发 `https://[<控制面地址>]:<端口>/boot/ipxe`；
- 固件 `embed/auto.ipxe` 通过 `ifconf --any` 并发初始化 IPv6 与 DHCPv4（有界超时，任一成功即取消另一族，仅在 IPv6 已拿到地址但没有引导信息时回落 DHCPv4）；`${next-server}` 存在时链 `tftp://${next-server}/boot.ipxe`，缺失时（IPv6-only）链 DHCPv6 option 59 下发的 `${netX.dhcpv6/filename}`；
- 控制面 `/boot/ipxe` 预置 `controller_ip`、`https-port`、`https-url` 后链入 `boot.ipxe.cfg`，后者只在变量未预置时按 IPv4 `next-server` 与默认端口派生；
- 设备身份取 `${netX/mac}`；IPv6-only 下主机名可以为空，`/boot-vars` 以 MAC 识别设备。系统不维护 DUID 模型，不提供 DHCPv6 静态主机名或地址绑定；
- Secure Boot 构建默认在运行时发现控制面地址：构建期 `CONTROLLER_IP` 仅作显式覆盖，否则依次使用 DHCPv4 `next-server` 与 DHCPv6 option 59 HTTPS URL 的主机地址；IPv6 字面量在 HTTPS URL 中用方括号表示，证书 SAN 须覆盖该地址。

IPv4 与 IPv6 首跳脚本、配置渲染、`/boot/ipxe` 端点，以及 IPv6-only、双栈与 Secure Boot 动态 IPv6 控制面已在本地 QEMU/OVMF 环境验证；8 个发行版均已通过真实控制面完成完整冷启动验收（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot），双栈部署下的 IPv6 引导已在 7 个 Secure Boot + TPM 发行版验证到登录提示符与 TPM `proven`。不声明 IPv4 的 IPv6-only 控制面部署、Arch Linux 的 IPv6 部署矩阵与真机硬件尚未验证。

## Target 配置

以下 NQN 与地址用于本地验证，示例使用生产格式 `nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab`。生产盘 NQN 由控制面按节点 `spec.agent.nqnBase` 生成，默认前缀为 `nqn.2026-07.com.kurrent`。`sanboot` URI 中的 NQN 必须与 target 实际子系统一致。

无认证：

```bash
NQN="nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab"
IMG=/path/to/backing.img
SYS=/sys/kernel/config/nvmet/subsystems/$NQN
PORT=/sys/kernel/config/nvmet/ports/1

mkdir -p "$SYS"
echo 1 > "$SYS/attr_allow_any_host"
mkdir -p "$SYS/namespaces/1"
echo -n "$IMG" > "$SYS/namespaces/1/device_path"
echo 1 > "$SYS/namespaces/1/enable"

mkdir -p "$PORT"
echo ipv4 > "$PORT/addr_adrfam"
echo tcp  > "$PORT/addr_trtype"
echo 127.0.0.1 > "$PORT/addr_traddr"
echo 4420 > "$PORT/addr_trsvcid"
ln -sf "$SYS" "$PORT/subsystems/$NQN"
```

backing 文件应放在有足够权限与空间的目录；部分环境对 `/tmp` 有额外限制。

DH-HMAC-CHAP 密钥格式为 `DHHC-1:XX:<base64(key + CRC32)>`：

```bash
python3 -c 'import zlib,base64; k=b"0123456789abcdef0123456789abcdef"; \
print("DHHC-1:01:"+base64.b64encode(k+zlib.crc32(k).to_bytes(4,"little")).decode())'
```

`XX` 必须为两位数字；`01` 表示 SHA-256。`CRC32` 必须是标准终值（含 final XOR），小端追加在密钥之后；前缀长度或 CRC 不正确时，nvmet 会以 `base64 key decoding error -1` 或 `dhchap status 2` 拒绝。

内核 7.0+ 的 configfs 结构：

```bash
HOSTNQN="nqn.2014-08.org.ipxe:ipxe"
HOST_DIR=/sys/kernel/config/nvmet/hosts/$HOSTNQN

echo 0 > "$SYS/attr_allow_any_host"
mkdir -p "$HOST_DIR"
echo -n "$KEY" > "$HOST_DIR/dhchap_key"
echo ffdhe4096 > "$HOST_DIR/dhchap_dhgroup"
ln -sf "$HOST_DIR" "$SYS/allowed_hosts/$HOSTNQN"
```

`allowed_hosts/` 使用符号链接，不能以目录方式创建；`attr_allow_any_host=1` 会使内核跳过认证。旧版内核的认证接口不同，应以实际内核文档为准。

### 服务端错误速查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `base64 key decoding error -1` | `DHHC-1:XX:` 前缀不足 10 字节 | 保持两位数字 |
| `dhchap status 2` | 密钥 CRC32 不是终值 | 用 `zlib.crc32` 重新生成 |
| 免认证直连 | `attr_allow_any_host=1` | 置 0 后重建子系统 |
| `Can't set allow_any_host when explicit hosts are set!` | 残留 `allowed_hosts/` 链接 | 清理旧链接后重试 |

### Host NQN

固件的 Host NQN 默认来自 SMBIOS UUID；QEMU/OVMF 不提供 UUID 时回退为固定 `nqn.2014-08.org.ipxe:ipxe`。控制面按 Worker 下发 `hostnqn`，并通过 `hostnqn` 设置项覆盖默认值。target 启用 `allow_any_host=0` 时，`hosts/` 目录名必须与设备实际发送的值一致。

## sanboot 与数据面 TLS

```text
sanboot nvme://<traddr>:<trsvcid>/<nqn>[?secret=<DHHC-1 key>]
```

无认证示例：

```text
sanboot nvme://10.0.2.2:4420/nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab
```

带认证示例：

```text
sanboot nvme://10.0.2.2:4420/nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab?secret=DHHC-1:01:...
```

IPv6 目标在 URI 中使用方括号，固件解析后将 `traddr` 归一化为裸 IPv6 再写入目标连接与 NBCT：

```text
sanboot nvme://[fd00:80::3]:4421/nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0123456789ab?secret=DHHC-1:01:...
```

成功时日志应出现 `sending Property Set (CC)`、`namespace 1: N blocks of 4096 bytes` 与 `I/O queue established`，随后控制权交给盘上的 GRUB。

密钥不固化在固件中。设备身份是 TPM 2.0 AK（私钥不可导出）：首次启动由 `akgen` 创建并持久化，`akpub` 导出 SPKI 与 TPM2B_NAME，随 `/devices/report` 入池。

之后每次启动用 `quote` 对 PCR 0/2/4/7 做 SHA-256 证明，以 v2 信封（单个 URL 编码的 `attestation` 参数）上报，控制面在 `/boot-vars` 验证签名、nonce 绑定与 PCR 基线后才注入凭据：

```ipxe
dhcp || goto failed
set q-mac ${net0/mac}
set q-hostname ${hostname}
chain --autofree https://<control-plane>/devices/challenge?mac=${q-mac:uristring} || goto failed
isset ${nonce} || goto failed
quote ${nonce} || goto failed
set q-nonce ${nonce}
set sigalg ecdsa-sha256-p256
iseq ${ak-type} rsa2048 && set sigalg rsassa-pkcs1v15-sha256-2048 ||
set attestation {"version":2,"ak":{"type":"${ak-type}","public":"${ak-public}"},"signature":{"alg":"${sigalg}","value":"${quote-sig}"},"quote":"${quote}","pcr":{"bank":"sha256","selection":[0,2,4,7]}}
chain --autofree https://<control-plane>/boot-vars?mac=${q-mac:uristring}&hostname=${q-hostname:uristring}&nonce=${q-nonce:uristring}&attestation=${attestation:uristring} \
  || goto failed
sanboot nvme://<traddr>:<trsvcid>/<nqn>?secret=${nvmeof-secret}
:failed
shell
```

启用数据面 TLS 时，控制面同时下发 `nvmeof-tls-psk` 与 `nvmeof-tls-port`，脚本在 URI 追加 `&tls_psk=${nvmeof-tls-psk}&tls_trsvcid=${nvmeof-tls-port}`。端口或密钥缺失时，引导脚本应进入失败分支，不回落明文端口。

`/boot-vars` 不要求登录会话，凭据只在一次性 nonce 与设备 quote 证明（AK 签名有效、`extraData` 等于 nonce、PCR 与基线一致）通过后注入；未证明的请求只能取得非凭据变量。

当 `sanboot` URI 的端口等于 `tls_trsvcid` 时，固件对该连接执行 TLS 1.3 PSK 握手：

- PSK identity 为 `NVMe0R01 <hostnqn> <subsysnqn>`。
- 握手与记录层由 0010 补丁实现，使用 `TLS_AES_128_GCM_SHA256` 与 `psk_dhe_ke`。
- 同一组参数随 NBCT 交给 initramfs；内核侧在 `.nvme` keyring 注入 PSK，并以 `--tls` 重连数据端口。

默认路径为固件段与内核段双段加密；HTTPS 引导资产仍走 iPXE 原生 TLS（上限 1.2），与数据面 TLS 1.3 相互独立。

## 接下来

- [固件契约](./firmware-contract.md)
- [构建签名固件](../tasks/build-firmware.md)、[交付签名固件](../tasks/deploy-firmware.md)
- [发行版矩阵](./distributions.md)
- [引导链](../concepts/boot-chain.md)
- [安全模型](../concepts/architecture/security.md)
- 固件仓库源码、补丁与研究记录：<https://github.com/dutyc/kurrent-firmware>
