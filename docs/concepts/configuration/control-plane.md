# 控制面声明

**控制面声明**（`ControlPlaneConfiguration`）定义控制面的网络、PKI、服务器证书、引导策略、认证策略、部署注册窗口与凭据轮换。它是这些参数的唯一输入：dnsmasq 配置与 PKI 都在启动时按它派生，不另行维护配置。

```yaml
apiVersion: kurrent.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: kurrent-cp
spec:
  networking:        # 必填：接口 + 至少一个地址族（ipv4 / ipv6）
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
    # 可选：同一接口再启用 DHCPv6 与 RA；只声明 ipv6 即为 IPv6-only
    # ipv6:
    #   subnet: fd00:80::/64
    #   dhcpRange: fd00:80::100,fd00:80::200
    #   dns: fd00:80::1
    #   bootServerIp: fd00:80::2
  pki: {}            # bootstrap token、组件证书、renew 阈值、CRL 周期
  serverCert: {}     # 服务器证书 SAN/天数/是否随声明轮换
  boot: {}           # 架构、菜单超时、自动启动超时
  auth: {}           # 会话/证书/token 策略
  registration: {}   # 部署注册窗口 TTL 与放行额度上限
  credentials: {}    # DHHC-1 轮换与推送对账周期
  agentTimeoutSec: 10
```

除 `spec.networking` 与 `metadata.name` 外，其余块都有默认值。完整键表见[配置参考](../../reference/configuration.md)。

## 网络声明

`spec.networking` 是 dnsmasq 配置与 nginx 监听片段的唯一权威。`interface` 必填，`ipv4` 与 `ipv6` 至少声明一个；两块结构对称，只声明哪一族就只为哪一族生成配置：

- `interface` 写入 dnsmasq 的 `interface=`；
- `ipv4` 块声明 `subnet`、`dhcpRange`、`gateway`、`dns`，分别推导 netmask、DHCP 地址池与 DHCP option 3/6；
- `ipv6` 块声明 `subnet`、`dhcpRange`、`dns`、`bootServerIp`，在同一接口启用 DHCPv6 地址池、RA 与 DHCPv6 DNS；`bootServerIp` 是控制面在 IPv6 网段中的地址（须为该网段内的单个 IPv6 地址且不在地址池内），生效的服务器证书 SAN 自动并入 `IP:<bootServerIp>`，443/4443 证书与 HTTP 重定向允许列表同步包含该地址；默认路由由 dnsmasq 的 RA 链路本地地址通告；
- 未声明的地址族不生成该地址族的 DHCP 地址池、引导选项或 nginx `listen` 行；仅声明 IPv4 时保留 `dhcp-range=::,static` 占位以禁用动态 DHCPv6。nginx 监听按声明的地址族生成 `listen <port>` 或 `listen [::]:<port> ipv6only=on`。

控制面启动时按声明生成 `<state>/control-plane/dnsmasq/dnsmasq.conf` 与 `<state>/control-plane/state/pki/nginx/listen-{http,https,boot}.conf`。**生成文件不得手工编辑**，否则下次启动时将被覆盖。`kurrent config status` 会报告生成文件是否与声明一致。

## 策略块

| 块 | 约束的运行时行为 |
| --- | --- |
| `pki` | bootstrap token 一次性与 TTL、组件证书有效期、renew 阈值、CRL 重签周期 |
| `serverCert` | 管理面 443 服务器证书的 SAN 与天数；存在 `ipv6` 块时生效 SAN 自动包含 `IP:<ipv6.bootServerIp>`；443 默认只在变更时报告漂移，4443 引导叶证书按生效 SAN 自动重签 |
| `boot` | 引导架构、菜单超时与自动启动超时 |
| `auth` | 会话、人员证书与管理 token 的有效期上限 |
| `registration` | 部署注册窗口 TTL 与放行额度上限；不自动开窗 |
| `credentials` | DHHC-1 定期轮换与推送对账周期 |

## 接下来

- 返回[声明式配置](../configuration.md)
- 节点侧声明：[节点声明](./node.md)
- 校验与生效：[校验与生效](./validation.md)