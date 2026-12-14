# 设备身份

**设备身份**回答请求方是不是那台设备，并给出可复核的结论：这台机器在台账中是哪一条，它的启动环境是否仍与基线一致。首跳只确认了代码可信，还不知道请求方是谁。信任根放在硬件里：换一块系统盘不会改变设备身份，系统在不同机器之间流动，身份始终锚定在物理机器上。

## 信任根：TPM AK

首次启动时，固件在本机 TPM 内创建证明密钥（AK，一种受限签名密钥，ECC P-256 或 RSA-2048），私钥不可导出。「受限」意味着这把密钥只能对 TPM 内部产生的数据签名，不能被当作普通签名密钥滥用；「不可导出」意味着它只能代表这台物理机器。后续启动复用同一 AK，已存在的 AK 不会被重建。控制面只记录 AK 公钥（SPKI DER 编码）、AK name 与密钥类型，不持有私钥。

AK 不可在线轮换：设备恢复或更换主板时，走设备层流程——已绑定先解绑，吊销设备，清除已吊销条目，再在部署注册窗口内重新入池——不改动 Worker、系统盘或 Worker 凭据。

设备首次上报时固件还会采集 TPM EK 公钥的 SPKI DER 指纹（`ek_public_fingerprint`），证书可读时附带 EK 证书指纹（`ek_cert_fingerprint`）；控制面把 EK 公钥指纹与 AK 身份合并为 `tpm_fingerprint` 并在首次有效上报时 TOFU 固定。指纹是固件自报数据，不是 TPM 证明；没有厂商 EK 证书链时，窗口内首次抢注风险仍然存在。采用 TOFU 的原因在于，通用硬件不保证携带厂商 EK 证书，证书链来源与信任根也不统一，无法作为所有设备的入池前提；当前用固件采集的 EK 公钥指纹建立首次绑定并校验后续连续性，残留的首次抢注风险由受控装机环境与短时部署注册窗口约束。

## 登记与入池

固件向 `/devices/report` 上报 MAC、UUID、SMBIOS、CPU、内存、网卡等 11 项指纹，以及 AK 公钥、AK name、类型、EK 公钥指纹、可选 EK 证书指纹与 Secure Boot 状态。

控制面按 MAC 登记，但**登记不产生权限**：发现一台机器不等于授权它启动：

- 未知设备只有在部署注册窗口开启、放行额度未用尽、携带有效 AK 与 EK 公钥指纹且 `sb=1`（Secure Boot 已开启）时才入池；首次有效上报固定 `tpm_fingerprint`，后续指纹不一致拒绝且不覆盖；
- 窗口关闭后，已有设备的上报仍更新指纹；未知设备不入池、不写台账；
- 无 TPM、缺少 EK 公钥指纹或 Secure Boot 未开启的设备不入池；
- 已入池但未绑定的设备不会获得任何启动凭据。

## 挑战-证明

登记之后，每次启动都要重新证明。设备先向 `/devices/challenge` 请求一个一次性 nonce（随机数）；设备不存在、未认领或已吊销时返回 404。随后固件用 AK 对 PCR 0/2/4/7 做 SHA-256 quote：

```text
extraData = nonce    （原样写入，不做编码变换）
qualifiedSigner = AK
pcrDigest = SHA-256( PCR 0 / 2 / 4 / 7 )
```

nonce 的作用是防重放：它只用一次，旧的 quote 无法拿来冒充新的启动。PCR 读取与 quote 在同一次 TPM 调用内完成，避免两次读取之间启动环境发生变化造成的竞态。quote 与签名随 `/boot-vars` 提交，控制面依次校验结构、AK 签名、nonce 一次性与绑定、PCR 摘要。`report`、`challenge` 与 `boot-vars` 按来源 IP 限速。

## 平台基线

平台基线在首次证明通过时记录。之后 PCR 摘要一旦变化，控制面按 `pcr_mismatch` 拒绝，并保留待批摘要；管理员核对变更确属预期后，通过 `POST /devices/{mac}/approve-baseline` 批准新基线。

首次记录的基线可信度取决于当时的装机环境：如果首次证明发生在攻击者控制下，基线会被污染。因此首次登记应核对装机环境。

## 原因码

| 原因码 | 含义 | 出现位置 |
| --- | --- | --- |
| `no_tpm` | 上报没有有效 AK | 登记 |
| `missing_tpm_fingerprint` | 有 AK 但缺少 EK 公钥指纹 | 登记 / 认领 |
| `invalid_tpm_fingerprint` | 指纹格式非法 | 登记 / 认领 |
| `fingerprint_unpinned` | 已有 AK 的旧记录未固定指纹，需删除后重新注册 | 认领 |
| `tpm_fingerprint_mismatch` | 已知设备指纹或证书指纹变化 | 认领 |
| `sb_disabled` | Secure Boot 未开启 | 登记 |
| `window_closed` | 部署注册窗口关闭或额度用尽 | 登记 |
| `ak_mismatch` | 已知设备换了一把 AK | 认领 |
| `ak_unregistered` | 台账无 AK，无从验签 | `/boot-vars` |
| `quote_invalid` | quote 缺失、格式或签名错误；v2 信封版本未知或与 v1 字段混用 | `/boot-vars` |
| `algorithm_unsupported` | v2 信封的签名算法与 AK 类型不符 | `/boot-vars` |
| `nonce_invalid` | nonce 过期、已用或绑定错误 | `/boot-vars` |
| `pcr_mismatch` | PCR 摘要与基线不符 | `/boot-vars`（留待批） |
| `missing_mac` | 强制模式下未携带 MAC | `/boot-vars` |

设备侧看不到原因码：被拒绝时 `/boot-vars` 返回空脚本，设备没有可用变量。原因码写入审计 `state/kurrent.db 的 auth_audit 表`，并记录为设备的 `attestation.last_reason`（由 `GET /devices` 返回，WebUI 设备详情显示证明状态与基线）。排障入口在管理员一侧，不向设备泄露判断细节。

## 边界

证明只能说明「请求方持有该设备的 AK，并能对指定 PCR 生成有效 quote」，不证明启动后的系统未被控制；运行期被控的设备仍可在轮换窗口内取得当前 PSK。PCR 选择与 AK 创建也需逐型号验证，AMD fTPM 与独立 TPM 的行为不同。展开见[安全模型](../../concepts/architecture/security.md)。

## 接下来

- 返回[引导链](../boot-chain.md)
- 首跳如何建立信任：[首跳](./first-hop.md)
- 证明通过之后：[数据面](./data-plane.md)
- AK、quote 格式与信任锚：[固件契约](../../reference/firmware-contract.md)