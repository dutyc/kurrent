# 引导链

一台设备从加电到挂载根文件系统，依次要完成三件事：确认执行的代码可信、确认请求方就是那台设备、确定要连接的存储目标。传统装机把这三件事的结果固定在机器和磁盘里；Kurrent 在每次启动时按当前绑定关系重新投影给设备。系统因此可以在不同机器之间流动，机器本身不携带任何固定身份。

主路径为 NVMe/TCP + TLS 1.3：系统盘通过网络以 NVMe 协议访问，传输全程加密。

## 一次启动的三个阶段

| 阶段 | 目标 | 信任锚 | 失败结果 |
| --- | --- | --- | --- |
| 首跳 | 确认代码可信 | UEFI `db` 站点证书 | 固件拒绝执行 |
| 身份 | 确认请求方就是那台设备 | TPM AK + PCR 基线 | 不入池、无凭据 |
| 数据面 | 确定要连接的存储目标 | DHHC-1 + TLS 1.3 | 拒绝连接 |

三个阶段依次进行，后一阶段以前一阶段的结论为前提。任一阶段失败，启动即停止，不会改走其他路径。

## 固件执行流程

固件从加电到把控制权交给盘内引导器，依次执行以下步骤：

1. **首跳**：UEFI 校验并加载签名镜像 `snponly.efi` 或 `ipxe.efi`。镜像内嵌引导脚本、boot CA 与引导 HTTPS 端口，控制面地址在运行时从 DHCPv4 `next-server` 或 DHCPv6 option 59 发现。
2. **取脚本与变量**：签名镜像内嵌脚本与菜单，经 boot CA 锚定的引导 HTTPS 端口（默认 4443）取得引导变量与一次性 nonce；未签名调试固件通过 `ifconf --any` 初始化地址族，取回 `boot.ipxe` 或 DHCPv6 option 59 下发的 `/boot/ipxe`，再经 nginx HTTPS（TOFU）取得菜单与引导变量。
3. **证明身份**：TPM AK 对 PCR 0/2/4/7 生成 quote；`/boot-vars` 校验证明与绑定后下发 `disk-nqn`、`storager-uri-host`、`nvmeof-secret`、`nvmeof-tls-psk` 等启动变量。
4. **连接 NVMe/TCP target**：`sanboot nvme://...` 启动 `nvmetcp` 驱动：建立 TCP 连接，启用 TLS 时先完成 TLS 1.3 PSK 握手，再经 ICReq/ICResp、管理队列 Connect、DH-HMAC-CHAP（Negotiate → Challenge → Reply → Success1）、Property Set（`CC.EN=1`）、Identify Controller/Namespace，建立 I/O 队列（qid 1）并进入块读写。
5. **交接**：目标盘以 EFI Block I/O 设备暴露给盘内的 GRUB 与内核；固件安装 NBCT 表记录本次会话的 target、端口、NQN、Host NQN、DHHC-1 密钥与 TLS 参数，内核启动后由 initramfs 的 `nvmeof-connect` 读取 NBFT/NBCT 并以 `--tls` 重连 rootfs。

固件侧的协议阶段、URI 参数与调试日志见[固件实现参考 · 固件引导流程](../reference/firmware-implementation.md#固件引导流程)。

## 首跳

设备开机后先取得地址与引导服务器信息，再从 TFTP 下载第一个执行文件 `snponly.efi`。IPv4 路径经 DHCP 取得地址与 `next-server`（下一跳服务器地址）；IPv6 路径经 RA/DHCPv6 取得地址，DHCPv6 option 59 将 UEFI PXE 指向 `tftp://[<控制面地址>]/snponly.efi`，首跳固件由 TFTPv6（UDP 69）提供。这段下载是明文的，无法用网络手段保护，是整个引导链里唯一一段可信性必须由目标机固件自己保证的过程。

这个文件必须经过签名，签名证书要装在目标机的 UEFI `db`（固件内置的受信签名证书库）中，默认由首次网络启动时的部署注册窗口写入；写入流程见[预置目标机信任库](../tasks/enroll-platform-keys.md)。出厂已锁厂商密钥的机型经其厂商的管理流程处理。验签不通过，固件直接拒绝执行，网络引导不会开始。

签名镜像里内嵌了三样东西：

- 静态引导脚本
- boot CA 证书
- 引导 HTTPS 端口（默认 4443）

内嵌的意义在于：脚本与信任锚随镜像一起被签名保护，攻击者无法单独替换其中任何一项。控制面地址默认不在镜像里：固件在运行时按显式 `CONTROLLER_IP` 覆盖、DHCPv4 `next-server`、DHCPv6 option 59 HTTPS URL 主机地址的顺序发现控制面地址；option 59 的端口与路径被忽略，签名固件始终使用内嵌 boot CA 与引导 HTTPS 端口（默认 4443），不请求 option 59 指向的 `/boot/ipxe`。IPv6 首跳中，dnsmasq 的 DHCPv6 option 59 为 UEFI PXE 下发 `tftp://[<控制面地址>]/snponly.efi`（`boot_firmware=full` 设备下发 `ipxe.efi`），为 iPXE 用户类下发 `https://[<控制面地址>]:<端口>/boot/ipxe`；未签名默认固件通过 `ifconf --any` 并发初始化 IPv6 与 DHCPv4（有界超时，任一成功即取消另一族），在 `${next-server}` 缺失时链 DHCPv6 option 59 下发的 `${netX.dhcpv6/filename}`，控制面返回预置 `controller_ip`、`https-port`、`https-url` 的脚本并链入 `boot.ipxe.cfg`。此后的变量与设备接口都只通过 boot CA 锚定的 HTTPS 访问；部署路径的签名镜像使用内嵌菜单与脚本，经内嵌的引导 HTTPS 端口（默认 4443）访问，未签名调试脚本经 nginx HTTPS（`KURRENT_HTTPS_PORT`，默认 443）以 TOFU 固定叶证书。

## 设备身份

首跳确认了代码可信，接下来要确认设备身份。首次启动时，固件在本机 TPM 内创建证明密钥（AK），私钥不可导出，因此这把密钥只能代表这台物理机器。设备向控制面上报指纹与 AK 公钥后按 MAC 入池。引导脚本从网卡设置 `${netX/mac}` 取得 MAC，不使用仅由 DHCPv4 提供的 `${mac}`；IPv6-only 下主机名可以为空，`/boot-vars` 以 MAC 经设备台账识别绑定，主机名仅作存量回退。系统不维护 DUID 模型，也不提供 DHCPv6 静态主机名或地址绑定。

登记不产生权限。每次启动，设备用 AK 对 PCR 0/2/4/7（记录启动过程度量值的平台寄存器）生成 quote，即 TPM 对这些寄存器当前值的签名报告。控制面把报告里的值与平台基线比对，确认启动环境没有被改动。证明通过的设备才可能取得凭据。

## 数据面

身份确认后，控制面把当前绑定投影成一组启动变量。`/boot-vars` 依次检查设备身份、绑定、证明与凭据四个条件，一次成功请求的返回形如：

```ipxe
#!ipxe
# boot vars for 0a1b2c3d4e5f
set disk-nqn nqn.2026-07.com.kurrent:0a1b2c3d4e5f.ubuntu.0d26b6f33a89
set storager-ip 192.168.80.3
set data-plane-adrfam ipv4
set storager-uri-host 192.168.80.3
set hostnqn nqn.2026-07.com.kurrent:host.0a1b2c3d4e5f
set nvmeof-secret DHHC-1:01:<base64>
set nvmeof-tls-psk <64 hex>
set nvmeof-tls-port 4421
set os ubuntu
set menu-default boot-os
set menu-timeout 5000
```

这些变量告诉固件：连哪台存储节点（`storager-ip` 与用于 URI 的 `storager-uri-host`）、使用哪个地址族（`data-plane-adrfam`）、挂哪块盘（`disk-nqn`）、以什么身份连（`hostnqn`）、用什么密钥认证（`nvmeof-secret`）和加密（`nvmeof-tls-psk`）。固件按这些变量在端口 `4421` 上完成 DH-HMAC-CHAP 认证与 TLS 1.3 握手，没有明文回退。示例中的密钥与 PSK 为占位符，实际值只下发给证明通过的设备。

## 交接给内核

固件建立的连接只服务引导阶段；操作系统启动后，根文件系统要由内核自己挂载。固件在 `sanboot` 时安装 NBCT 凭据表，记录本次会话的 target、NQN 与 DHHC-1 密钥。

initramfs 里的 `nvmeof-connect` 读取 NBCT 与 NBFT（网络与子系统发现信息表），在同一端口以 `--tls` 重新连接并挂载根文件系统。盘内不包含固定的机器身份，内核拿到的一切连接信息都来自本次启动的投影。

## 失败与观测

任一阶段失败都不会回退到其他路径：

- 首跳验签失败：固件不执行。
- 身份或准入失败：`/boot-vars` 返回空脚本。
- 数据面缺凭据或端口未就绪：拒绝下发。

设备反复重启通常是未绑定或没有默认盘。原因码写入审计与设备的证明状态，管理员可以在 WebUI 设备详情里看到。

## 信任边界

首跳（DHCP 或 DHCPv6/RA → TFTP/TFTPv6 `snponly.efi`）由 UEFI Secure Boot 验证。目标机 `db` 只信任站点签名证书（由部署注册窗口写入），未签名或被篡改的首跳不会执行，内嵌的静态脚本也随之不可替换。

首跳之后的 HTTPS 由内嵌的 boot CA 锚定，设备身份由 TPM AK 与 PCR 基线保护。

同二层攻击者能造成拒绝服务（伪 DHCP/ARP、链路中断），但无法替换首跳、替换脚本或冒充引导服务器。被控宿主、运行期被控设备与物理访问不在该边界内解决。

## 协议边界

- 仅支持 x86_64 UEFI 与 NVMe/TCP，不提供 Legacy/CSM 形态，也不支持 RDMA 与 FC。
- 引导路径为单控制器、单命名空间；Identify 解析 512 B 与 4 KB 块。
- DH-HMAC-CHAP 为单向认证，双向认证不在固件实现范围内。
- 引导 HTTPS 使用 iPXE 原生 TLS，上限 TLS 1.2；数据面使用 TLS 1.3 PSK，两者相互独立。
- 首跳支持 IPv4 与 IPv6 双栈：IPv4 使用 DHCPv4 `next-server` 与 TFTP，IPv6 使用 RA/DHCPv6、TFTPv6（UDP 69）与 DHCPv6 option 59；不提供 DHCPv6 静态主机名/地址绑定（无 DUID 模型）。
- IPv4 与 IPv6 首跳脚本、配置渲染、`/boot/ipxe` 端点，以及 IPv6-only、双栈与 Secure Boot 动态 IPv6 控制面已在本地 QEMU/OVMF 环境验证；8 个发行版均已通过真实控制面完成完整冷启动验收（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot），双栈部署下的 IPv6 引导已在 7 个 Secure Boot + TPM 发行版验证到登录提示符与 TPM `proven`，不声明 IPv4 的 IPv6-only 控制面部署与 8 个发行版的 IPv6-only 矩阵（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot）也已通过验收。真机硬件尚未验证。
- 未签名产物只用于本地调试；开启 Secure Boot 的目标机拒绝加载，也不满足设备入池条件。

## 固件分工

| 能力 | 提供方 |
| --- | --- |
| DHCP/DHCPv6/RA/TFTP（含 TFTPv6）客户端、HTTPS、boot CA 固定、NVRAM | 固件 |
| TPM AK 创建、PCR quote | 固件 |
| NVMe/TCP 驱动、DH-HMAC-CHAP、NBCT | 固件 |
| 引导脚本、部署注册窗口、`/boot-vars` 准入 | 主仓库控制面 |
| 系统盘、凭据、菜单生成 | 主仓库控制面 |

## 接下来

- 各阶段的完整机制：[首跳](./boot-chain/first-hop.md)、[设备身份](./boot-chain/device-identity.md)、[数据面](./boot-chain/data-plane.md)、[交接给内核](./boot-chain/handover.md)
- 三段信任的锚与轮换：[引导信任](./boot-chain/trust.md)
- 构建与预置：[构建签名固件](../tasks/build-firmware.md)、[预置目标机信任库](../tasks/enroll-platform-keys.md)
- AK、quote 格式与信任锚：[固件契约](../reference/firmware-contract.md)
- 盘、凭据与数据面：[存储与数据面](./storage.md)
- 完整威胁模型：[安全模型](../concepts/architecture/security.md)
- 失败后的操作入口：[日常运维](../tasks/operations.md)
