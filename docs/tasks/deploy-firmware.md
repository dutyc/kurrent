# 交付签名固件

签名产物经 TFTP 首跳（默认路径）或本地介质交付给设备。交付完成后，目标机在部署注册窗口内完成首次启动与入池。

## 开始之前

- 控制面已完成部署，PXE 网段就绪（见[部署](../setup/deployment.md)）。
- 已按[构建签名固件](./build-firmware.md)取得 `snponly-sb.efi`、`ipxe-sb.efi` 与 `manifest.json`。
- 目标设备满足[裸机设备要求](../setup/host-prerequisites.md#裸机设备要求)：x86_64 UEFI、TPM 2.0，且处于 Setup Mode 或 Secure Boot 关闭；出厂已锁厂商密钥的机型经其厂商的管理流程处理。

## 交付到控制面

1. 把 `snponly-sb.efi`、`ipxe-sb.efi` 与 `manifest.json` 放入主仓库 `tftp/secureboot/`。该目录是 `/boot-assets` 的产物核对与导出源，不入库。
2. 覆盖 TFTP 首跳并重启 dnsmasq：

   ```bash
   sudo install -m 0644 tftp/secureboot/snponly-sb.efi tftp/snponly.efi
   sudo install -m 0644 tftp/secureboot/ipxe-sb.efi tftp/ipxe.efi
   eval "$(kurrent deployment show -o env)"
   docker compose restart kurrent-dnsmasq
   ```

   `tftp/snponly.efi` 与 `tftp/ipxe.efi` 都是 dnsmasq 的文件级挂载，替换后必须重启容器，否则容器仍持有旧 inode；两份缺一 dnsmasq 无法启动。

3. 核对产物：`GET /api/cp/boot-assets` 的 `secureboot.status` 应为 `ok`（`snponly` 与 `ipxe` 两份必需产物的哈希与大小和 manifest 一致、可选无 shell 产物一致、端口与部署一致、boot CA 指纹一致，且控制器来源/地址匹配当前声明）。

控制面按设备的 `boot_firmware` 选择首跳：默认设备取 `snponly.efi`，`boot_firmware=full` 的设备取全驱动 `ipxe.efi`；同一 PXE 网段可按设备混用。

首跳支持 IPv4 与 IPv6 双栈：IPv4 使用 DHCPv4 `next-server` 与 TFTP，IPv6 使用 RA/DHCPv6 地址、TFTPv6（UDP 69）与 DHCPv6 option 59。IPv6 下 dnsmasq 通过 DHCPv6 option 59 向 UEFI PXE 默认下发 `tftp://[<控制面地址>]/snponly.efi`、`boot_firmware=full` 设备下发 `tftp://[<控制面地址>]/ipxe.efi`，向 iPXE 用户类下发 `https://[<控制面地址>]:<端口>/boot/ipxe`；未签名默认固件通过 `ifconf --any` 并发初始化 IPv6 与 DHCPv4（有界超时，任一成功即取消另一族），在 `${next-server}` 缺失时链 `${netX.dhcpv6/filename}`。IPv6-only 引导不依赖 DHCPv6 静态主机名或 DUID 绑定：设备身份取 `${netX/mac}`，主机名可以为空，`/boot-vars` 以 MAC 从设备台账识别。签名固件默认在运行时发现控制面地址：构建期 `CONTROLLER_IP` 仅作显式覆盖（此时 manifest 为 `controller_source=fixed`，地址须与当前声明的引导地址集合匹配），否则依次使用 DHCPv4 `next-server` 与 DHCPv6 option 59 HTTPS URL 的主机地址（manifest 为 `controller_source=dynamic`）；option 59 的端口与路径被忽略，连接始终使用内嵌 boot CA 与引导端口（默认 4443），证书 SAN 须覆盖该地址。

## 交付路径

| 条件 | 路径 |
| --- | --- |
| 主板有 UEFI 网络启动入口 | PXE：TFTP 交付签名首跳，默认路径 |
| 主板无 PXE 入口 | 本地介质：`direct-uefi` 签名产物写入 USB / ESP |
| 出厂已锁厂商密钥 | 经其厂商的管理流程处理 |

### 本地介质

`direct-uefi` 产物内嵌与 PXE 相同的静态脚本，部署注册窗口开启时同样执行密钥写入。

1. 准备 FAT32 分区（U 盘或本地 ESP）。
2. 创建 `EFI/BOOT/` 目录。
3. 将 `dist/direct-uefi/snponly-sb.efi`（或 `ipxe-sb.efi`）复制为 `EFI/BOOT/BOOTX64.EFI`。
4. 在设备启动菜单中选择该介质。

若主板仅识别固定 ESP，将文件放入内置磁盘的同一路径。GRUB 链加载：

```text
menuentry "Kurrent firmware" {
    chainloader /boot/efi/EFI/kurrent/snponly-sb.efi
}
```

## 首次启动

交付完成后，目标机首次网络启动依次完成：

1. 平台密钥写入：部署注册窗口开启时执行 `sbenroll` 写入 PK / KEK / db，首次成功自动重启（见[预置目标机信任库](./enroll-platform-keys.md)）。
2. 设备身份：执行 `akgen` 在 TPM 内创建 AK，`akpub` 导出公钥。
3. 上报与证明：向 `/devices/report` 上报指纹、AK 与 Secure Boot 状态；此后每次引导经 `/devices/challenge` 取 nonce，用 `quote` 对 PCR 0/2/4/7 生成证明。
4. 投影：经引导 HTTPS（签名固件默认 4443，IPv6 地址使用方括号）取回引导变量，只信任内嵌的 boot CA。

设备必须上报 `sb=1` 才能入池；Secure Boot 关闭时，注册期上报不写台账，只留拒绝审计。身份语义见[设备身份](../concepts/boot-chain/device-identity.md)。

## 验收

| 检查 | 预期 |
| --- | --- |
| 设备启动 | 进入 iPXE 菜单，能看到该 Worker 的系统盘 |
| IPv6 首跳（启用 IPv6 网络时） | DHCPv6 option 59 指向 `/boot/ipxe`，TFTPv6（UDP 69）完成首跳固件下载，菜单加载 |
| WebUI → Devices 平台注册 | 列出已完成密钥写入的 MAC |
| WebUI → Devices | 设备在部署注册窗口内入池 |
| WebUI → 引导链 / `/boot-assets` | 固件 `status=ok`，能力齐全；`secureboot.status=ok` |
| 控制面日志 / 审计 | `/devices/report`、`/devices/challenge`、`/boot-vars` 有对应记录 |
| 数据面 | 选择默认盘后可完成 NVMe/TCP 连接并进入系统 |

`secureboot.status` 不是 `ok` 时，按两份必需产物哈希与大小、可选无 shell 产物、端口、boot CA 与控制器字段分别核对。IPv4 与 IPv6 首跳脚本、配置渲染、`/boot/ipxe` 端点，以及 IPv6-only、双栈与 Secure Boot 动态 IPv6 控制面已在本地 QEMU/OVMF 环境验证；8 个发行版均已通过真实控制面完成完整冷启动验收（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot），双栈部署下的 IPv6 引导已在 7 个 Secure Boot + TPM 发行版验证到登录提示符与 TPM `proven`，不声明 IPv4 的 IPv6-only 控制面部署与 8 个发行版的 IPv6-only 矩阵（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot）也已通过验收。真机硬件尚未验证。

## 更新与回滚

- 替换 `tftp/snponly.efi` 或 `tftp/ipxe.efi` 并重启 dnsmasq 后，PXE 首跳即完成更新。
- 本地介质设备需要重新写入新的 `direct-uefi` 产物。
- 保留上一份产物用于回滚；TPM 身份与指纹不随固件文件变化。
- 更新后至少验证一台设备完成菜单与一次系统启动。

## 失败

- 无 DHCP/DHCPv6/RA 应答、IPv4 无 TFTP 下载、IPv6 无 TFTPv6 下载、DHCPv6 option 59 缺失或引导 HTTPS 证书错误：按[故障排查](./troubleshooting.md)定位。
- 卡在固件启动：产物未签名、签名证书不在目标机 `db`，或 Secure Boot 未开启；用 `sbverify --cert` 与固件仓 `tools/secureboot/check-host.sh` 复核。
- 菜单为空或启动循环：设备未绑定 Worker、Worker 无系统盘或默认盘。

## 接下来

- 构建产物与签名：[构建签名固件](./build-firmware.md)
- 首次启动写入平台密钥：[预置目标机信任库](./enroll-platform-keys.md)
- 引导链准入：[引导链](../concepts/boot-chain.md)
- 故障排查：[故障排查](./troubleshooting.md)
