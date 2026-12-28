# 首跳

**首跳**是设备从加电到取得第一个可执行引导程序的阶段。它决定后续所有脚本的来源，必须先获得信任。这一步的下载走明文 DHCP 与 TFTP，网络本身提供不了保护，因此可信性只能由目标机固件自己保证：固件验证签名，不依赖网络中的任何声明。

## 取地址与下载

设备经 IPv4 或 IPv6 完成首跳。IPv4 路径由 DHCP 提供地址与 `next-server`；IPv6 路径由 RA/DHCPv6 提供地址，DHCPv6 option 59 将 UEFI PXE 默认指向 `tftp://[<控制面地址>]/snponly.efi`，将 `boot_firmware=full` 设备指向 `tftp://[<控制面地址>]/ipxe.efi`。首跳固件在两条路径上都经 TFTP 下载，IPv6 使用 TFTPv6（UDP 69）。IPv4 下控制面按设备的 `boot_firmware` 在 DHCP 里选中其一：`snponly.efi`（UEFI SNP，默认）或 `ipxe.efi`（全驱动，给无 UEFI SNP 的网卡）。TFTP 根只暴露这两份首跳固件与 `boot.ipxe` 指针，不提供其他内容，把明文可下载的面收到最小。

IPv4 路径下，iPXE 经 TFTP 取回 `boot.ipxe`；`boot.ipxe` 只在 `https-port` 未预置时默认 443，并在 `next-server` 存在时链入 `https://${next-server}:${https-port}/tftp/boot.ipxe.cfg`。IPv6 路径下，dnsmasq 的 DHCPv6 option 59 为 iPXE 用户类下发 `https://[<控制面地址>]:<端口>/boot/ipxe`；未签名默认固件通过 `ifconf --any` 并发初始化 IPv6 与 DHCPv4（有界超时，任一成功即取消另一族），在 `${next-server}` 缺失时链 DHCPv6 option 59 下发的 `${netX.dhcpv6/filename}` 取回该脚本，脚本预置 `controller_ip`（裸 IPv6）、`https-port`、`https-url` 后再链入 `${https-url}tftp/boot.ipxe.cfg`。`boot.ipxe.cfg` 在 IPv4 下按 `next-server` 与默认端口派生未预置的变量，在 IPv6 下复用上述预置值，两条路径共用同一份设备身份链与 `/boot-vars` 流程。

设备身份取网卡自身的 `${netX/mac}`（快照为 `q-mac` / `q-net-mac`），不使用仅由 DHCPv4 提供的 `${mac}`。IPv6-only 下主机名可以为空，`/boot-vars` 以 MAC 经设备台账识别绑定，主机名仅作存量回退；系统不维护 DUID 模型，也不提供 DHCPv6 静态主机名或地址绑定。

替换首跳固件后需要重启 dnsmasq 容器：容器以文件级挂载这些文件，挂载固定的是原文件的 inode，直接覆盖文件内容不会反映到容器里。

## 验签

UEFI 用目标机 `db`（固件内置的受信签名证书库）中的站点证书验证 `snponly.efi`。镜像未签名、签名不符或被篡改时，固件直接拒绝执行，网络引导不会开始。

站点证书属于一次性预置：首次网络启动时由部署注册窗口将 PK / KEK / db 写入固件，不随每次启动重复，也不依赖控制面在线。写入流程见[预置目标机信任库](../../tasks/enroll-platform-keys.md)。首跳二进制由固件仓构建，见[构建签名固件](../../tasks/build-firmware.md)。

## 内嵌脚本与 boot CA

签名镜像内嵌静态脚本、boot CA 与引导 HTTPS 端口。内嵌的意义是把这些内容一起纳入签名保护：攻击者即使控制了网络，也无法单独替换脚本或信任锚。控制面地址默认不入镜像：固件在运行时按显式 `CONTROLLER_IP` 覆盖、DHCPv4 `next-server`、DHCPv6 option 59 HTTPS URL 主机地址的顺序发现控制面地址；option 59 的端口与路径被忽略，连接始终使用内嵌 boot CA 与引导端口（默认 4443）。IPv6 字面量在 HTTPS URL 中以方括号表示，证书 SAN 须包含该地址。未签名默认固件经 DHCPv6 option 59 的 `/boot/ipxe` 取得脚本。

签名镜像使用内嵌的菜单与脚本，经内嵌的引导 HTTPS 端口（默认 4443）访问变量与设备接口，只信任内嵌的这张 boot CA，不采用首次连接信任（TOFU，即第一次连上谁就信谁）。未签名调试脚本经 nginx HTTPS（`KURRENT_HTTPS_PORT`，默认 443）以 TOFU 固定叶证书。因此引导服务器无法被冒充。

## 验证范围

IPv4 与 IPv6 首跳脚本、配置渲染、`/boot/ipxe` 端点，以及 IPv6-only、双栈与 Secure Boot 动态 IPv6 控制面已在本地 QEMU/OVMF 环境验证；8 个发行版均已通过真实控制面完成完整冷启动验收（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot），双栈部署下的 IPv6 引导已在 7 个 Secure Boot + TPM 发行版验证到登录提示符与 TPM `proven`，不声明 IPv4 的 IPv6-only 控制面部署与 8 个发行版的 IPv6-only 矩阵（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot）也已通过验收。真机硬件尚未验证。

## 失败

- 验签失败：固件拒绝执行，设备停在 UEFI 引导菜单。
- 引导 HTTPS 握手失败：签名固件的 boot CA 与控制面 `state/pki/ca/boot/ca.crt` 不一致，或叶证书的 SAN 未覆盖设备访问的 IPv4/IPv6 地址、端口与构建不一致；未签名调试脚本为 TOFU 指纹不匹配。
- DHCP/DHCPv6/RA、TFTP/TFTPv6（UDP 69）或 DHCPv6 option 59 不可达：网络引导无法开始；这类失败只造成拒绝服务，不改变信任判断。

## 接下来

- 返回[引导链](../boot-chain.md)
- 首跳之后如何证明设备：[设备身份](./device-identity.md)
- 信任锚与预置：[引导信任](./trust.md)、[预置目标机信任库](../../tasks/enroll-platform-keys.md)
- 威胁模型：[安全模型](../../concepts/architecture/security.md)