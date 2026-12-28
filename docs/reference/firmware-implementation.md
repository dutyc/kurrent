# 固件实现参考

本页记录固件实现侧资料：引导与连接流程、补丁集、网卡支持与已知问题。固件与平台之间的接口（TPM 身份命令、NV 设置、挑战-证明、设备上报与启动变量）见[固件契约](./firmware-contract.md)；构建与产物选择见[构建签名固件](../tasks/build-firmware.md)，部署见[交付签名固件](../tasks/deploy-firmware.md)，引导链概念见[引导链](../concepts/boot-chain.md)。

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
| Mellanox ConnectX-4 / 5 / 6 / 7（25G-100G） | `pxe-uefi/snponly.efi` 或 `direct-uefi/snponly.efi` | 零适配；受 SNP 固件存储引导挂起缺陷影响 |
| Broadcom bnx2x 系（BCM57710/57711/57712/57800/57810/57840） | 同上 | 卡自带官方引导 ROM；受 SNP 固件存储引导挂起缺陷影响 |

### 不支持

| 网卡 | 场景 | 备注 |
| --- | --- | --- |
| Realtek USB RTL8152 / 8153 / 8156 | USB-C 转 RJ45 | iPXE 无此驱动 |
| Intel AX、Realtek 88 系列等现代 WiFi | 笔记本无线 | 仅有旧式 prism2/rtl818x |

### 已知问题

- **Realtek RTL8168 部分版本**：原生驱动初始化挂起，需回退到 `snponly`。
- **SNP 固件存储引导挂起缺陷**：影响所有只能走固件 SNP 驱动的网卡；`snponly` 路径同样有此风险。
- **Intel I219**：带 `INTEL_PBSIZE_RST` / `NO_PHY_RST` 特殊处理，属于历史缺陷修复。
- **Marvell/Aquantia AQC**：官方轻量实现，链路依赖硬件自协商；AQC113 动态固件加载未实现，固件空白时返回 `-ENOTSUP`。
- **82599 / X550（SFP+）**：兼容性依赖光模块质量。

### 实测记录

| 日期 | 网卡 | 固件 | 结果 |
| --- | --- | --- | --- |
| 2026-08-07 | Realtek RTL8125 | SNP 固件 | 存储引导挂载挂起 |
| 2026-08-09 | Realtek RTL8168 | 原生驱动 | 部分版本初始化挂起，SNP 回退 |
| 2026-08-10 | Intel e1000（82540EM 等） | `direct-uefi` | 通过 |
| 2026-08-11 | Realtek RTL8125 | 定制固件（0001） | 正常 |

选择顺序：

1. 优先使用原生驱动覆盖的网卡。
2. 无原生驱动但自带 UEFI 引导 ROM 的服务器卡使用 `snponly` 产物，并评估 SNP 固件存储引导挂起风险。
3. RTL8126 在生产部署前应在目标主板验证。

USB 网卡与 WiFi 不作为无盘引导路径。

## 接下来

- [固件契约](./firmware-contract.md)
- [构建签名固件](../tasks/build-firmware.md)、[交付签名固件](../tasks/deploy-firmware.md)
- [发行版矩阵](./distributions.md)
- [引导链](../concepts/boot-chain.md)
- [安全模型](../concepts/architecture/security.md)
- 固件仓库源码、补丁与研究记录：<https://github.com/dutyc/kurrent-firmware>
