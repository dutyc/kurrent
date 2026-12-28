# 构建签名固件

固件在独立仓库 [kurrent-firmware](https://github.com/dutyc/kurrent-firmware) 中构建：拉取固定基线的上游 iPXE、按序应用补丁集、嵌入静态脚本与信任锚，产出 UEFI 产物。部署链路的首跳使用 `build-sb.sh` 的签名产物。

![固件流水线：从上游 iPXE 基线到设备网络引导](/diagrams/zh/firmware-pipeline.svg)

## 开始之前

- Linux x86_64 构建机，具备 `git`、`make`、`gcc`、`openssl`、`python3` 与 `sbsigntool`（`sbsign` / `sbverify`）。
- 能访问上游 iPXE 仓库，首次构建会缓存源码。
- 签名构建需要产物签名密钥与证书、boot CA 证书；需要首次网络启动写入平台密钥时，另需 PK / KEK 的离线密钥与证书。

## 签名构建

```bash
git clone https://github.com/dutyc/kurrent-firmware
cd kurrent-firmware
SB_KEY=/path/to/artifact-signing.key \
SB_CERT=/path/to/artifact-signing.crt \
BOOT_CA_CERT=<状态根>/control-plane/state/pki/ca/boot/ca.crt \
SB_PK_KEY=/path/to/pk.key SB_PK_CERT=/path/to/pk.crt \
SB_KEK_KEY=/path/to/kek.key SB_KEK_CERT=/path/to/kek.crt \
./build/build-sb.sh
```

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `SB_KEY` / `SB_CERT` | 是 | 产物签名密钥与证书 |
| `BOOT_CA_CERT` | 是 | 控制面 boot CA 证书，内嵌进镜像 |
| `BOOT_HTTPS_PORT` | 否 | 引导 HTTPS 端口，默认 `4443`，内嵌进镜像，须与控制面一致 |
| `CONTROLLER_IP` | 否 | 显式覆盖控制面地址，支持 IPv4 或 IPv6 裸字面量；省略时在运行时从 DHCPv4 `next-server` 或 DHCPv6 option 59 HTTPS URL 主机发现。IPv6 字面量在 HTTPS URL 中以方括号表示，证书 SAN 须覆盖该地址；固定覆盖写入 manifest 的 `controller_source=fixed` |
| `KURRENT_SB_NO_CONSOLE_SHELL` | 否 | 设为 `1` 时同时构建两份无 shell 产物 `snponly-sb-noshell.efi` 与 `ipxe-sb-noshell.efi` |
| `SB_PK_KEY` / `SB_PK_CERT` / `SB_KEK_KEY` / `SB_KEK_CERT` | 成组 | 平台密钥注册的 PK / KEK 离线密钥与证书，四者同设或同缺；缺少时镜像不含注册数据，`sbenroll` 恒报 `failed` |
| `SB_MS_UEFI_CA_CERT` | 否 | 写入 `db` 的 Microsoft UEFI CA 证书，默认 `build/certs/MicrosoftUEFI-CA-2011.pem` |
| `SB_OWNER_GUID` | 否 | 平台密钥的 Owner GUID，默认 `a0baa8a3-041d-48a8-bc87-c36d121b5e3d` |

构建脚本据此生成 `sbenroll` 的 PK / KEK / db 签名描述符，db 自动包含产物签名证书与 Microsoft UEFI CA。私钥只参与构建期签名，不进仓库、不进镜像。一次构建同时产出 `dist/secureboot/snponly-sb.efi`、`dist/secureboot/ipxe-sb.efi`（以及 `pxe-uefi/`、`direct-uefi/` 下的同款签名产物）与 `manifest.json`；`manifest.json` 记录两个必需产物的文件、SHA-256 与大小，可选记录 `noshell_artifacts`，并带 `controller_source`（未设 `CONTROLLER_IP` 为 `dynamic`，设了为 `fixed`）。

普通构建 `./build/build.sh` 不签名，产物只用于本地调试与研究；开启 Secure Boot 的目标机拒绝加载。`UPSTREAM_COMMIT=<sha>` 指定上游基线，`JOBS` 控制并行度。

## 流水线

1. 拉取上游 iPXE 并检出固定基线（当前 `e6e51ccb`）。
2. 按文件名顺序应用 `patches/*.patch`，任一补丁无法应用即失败。
3. 安装 `embed/auto.ipxe` 为所有 `pxe-uefi` 与 `direct-uefi` 产物的内置脚本：通过 `ifconf --any` 并发初始化 IPv6 与 DHCPv4（有界超时，任一成功即取消另一族）；`${next-server}` 存在时链 `tftp://${next-server}/boot.ipxe`，缺失时（IPv6-only）链 DHCPv6 option 59 下发的 `${netX.dhcpv6/filename}`（`/boot/ipxe` 的 HTTPS 地址）。签名构建再嵌入静态引导脚本、boot CA 与引导端口，同时构建并签名两份目标。
4. 构建 UEFI 目标，复制到 `dist/`。
5. 生成 `dist/SHA256SUMS` 与签名产物的 `manifest.json`。

补丁基线、逐条职责与升级流程见固件仓库 `patches/README` 与[固件实现参考](../reference/firmware-implementation.md#补丁集)。

## 产物

普通构建 `build.sh` 产出：

| 产物 | 形态 | 用途 |
| --- | --- | --- |
| `pxe-uefi/ipxe.efi` | PXE 网络启动 | 主板 PXE 链加载，脚本由 DHCP/DHCPv6 下发 |
| `pxe-uefi/snponly.efi` | PXE 网络启动 | 默认首跳（IPv4/IPv6） |
| `pxe-uefi/ipxe-debug.efi`、`snponly-debug.efi` | 同上，debug | 网卡初始化与引导定位 |
| `direct-uefi/ipxe.efi` | UEFI 直接引导，内置脚本 | USB/ESP、本地磁盘或 GRUB 链加载 |
| `direct-uefi/ipxe-debug.efi` | 同上，debug | 故障定位 |
| `direct-uefi/snponly.efi` | UEFI 直接引导 | 本地介质引导 |

| 场景 | 选择 |
| --- | --- |
| 主板支持 UEFI Network Boot | `pxe-uefi/snponly.efi`，作为默认首跳（IPv4 或 IPv6） |
| 主板无 PXE 入口，需 USB/ESP 引导 | `direct-uefi/ipxe.efi` |
| 网卡初始化失败 | 对应的 `-debug` 产物 |

`build.sh --no-console-shell`（或 `NO_CONSOLE_SHELL=1`）额外产出七个 `-noshell` 产物并写入 `SHA256SUMS`：移除 `shell` 命令与 Ctrl-B 入口，网络或菜单失败时重启；产物名在扩展名前加 `-noshell`。查看 `nvmetcp` 日志用 `DEBUG=nvmetcp:3` 重建，认证模块日志用 `DEBUG=nvmetcp,nvmetcp_auth:3`。

签名构建 `build-sb.sh` 一次同时产出 `dist/secureboot/snponly-sb.efi`（对应 `pxe-uefi/snponly.efi`，默认首跳）与 `dist/secureboot/ipxe-sb.efi`（对应全驱动首跳），并在 `pxe-uefi/`、`direct-uefi/` 下提供同款签名产物；设置 `KURRENT_SB_NO_CONSOLE_SHELL=1` 时另有 `snponly-sb-noshell.efi` 与 `ipxe-sb-noshell.efi`。主仓库的 `tftp/secureboot/` 与 TFTP 根使用顶层两份必需产物，交付方式见[交付签名固件](./deploy-firmware.md)。

## 校验

```bash
cd dist && sha256sum -c SHA256SUMS
sbverify --cert <artifact.crt> dist/secureboot/snponly-sb.efi
sbverify --cert <artifact.crt> dist/secureboot/ipxe-sb.efi
tools/verify-sb.sh <artifact.crt> dist/secureboot <boot-ca.crt>
```

签名产物以 `manifest.json` 的 `artifacts.snponly` / `artifacts.ipxe` 哈希与大小为准；启用无 shell 产物时 `noshell_artifacts` 同样逐项校验。`manifest.json` 还记录 `controller_source`、`controller`、`controller_url_host`、`boot_https_port`、`signer` 与 `boot_ca_sha256`。控制面 `/boot-assets` 会核对两份必需产物、可选无 shell 产物、端口、boot CA 与控制器字段；USB 导出使用主仓库 `tools/secureboot/export-usb.sh <usb-root> <artifact-signing.crt> <secureboot-dir> <boot-ca.crt>`，只复制 manifest 中列出的公开产物。

IPv4 与 IPv6 首跳脚本、配置渲染、`/boot/ipxe` 端点，以及 IPv6-only、双栈与 Secure Boot 动态 IPv6 控制面已在本地 QEMU/OVMF 环境验证；8 个发行版均已通过真实控制面完成完整冷启动验收（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot），双栈部署下的 IPv6 引导已在 7 个 Secure Boot + TPM 发行版验证到登录提示符与 TPM `proven`，不声明 IPv4 的 IPv6-only 控制面部署与 8 个发行版的 IPv6-only 矩阵（7 个 Secure Boot + TPM，Arch Linux 为非 Secure Boot）也已通过验收。真机硬件尚未验证。

## 接下来

- 交付到控制面：[交付签名固件](./deploy-firmware.md)
- 首次启动写入平台密钥：[预置目标机信任库](./enroll-platform-keys.md)
- 信任锚：[引导信任](../concepts/boot-chain/trust.md)
- 补丁集与网卡矩阵：[固件实现参考](../reference/firmware-implementation.md)
