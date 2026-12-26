# Control-Plane Declaration

The control-plane declaration (`ControlPlaneConfiguration`) defines the control plane's networking, PKI, server certificate, boot policy, authentication policy, deployment enrollment window and credential rotation. It is the only input for these parameters; dnsmasq configuration and PKI are derived from it at startup.

```yaml
apiVersion: kurrent.io/v1
kind: ControlPlaneConfiguration
metadata:
  name: kurrent-cp
spec:
  networking:        # Required: interface plus at least one family (ipv4 / ipv6)
    interface: enp3s0
    ipv4:
      subnet: 192.168.80.0/24
      dhcpRange: 192.168.80.50,192.168.80.100
      gateway: 192.168.80.2
      dns: 223.5.5.5
    # Optional: also enable DHCPv6 and RA on the same interface; omit ipv4 for IPv6-only
    # ipv6:
    #   subnet: fd00:80::/64
    #   dhcpRange: fd00:80::100,fd00:80::200
    #   dns: fd00:80::1
    #   bootServerIp: fd00:80::2
  pki: {}            # Bootstrap tokens, component certificates, renew threshold, CRL period
  serverCert: {}     # Server certificate SAN/days, whether to rotate with the declaration
  boot: {}           # Architecture, menu timeout, auto-boot timeout
  auth: {}           # Session/certificate/token policy
  registration: {}   # deployment enrollment window TTL and admission quota
  credentials: {}    # DHHC-1 rotation and push reconciliation period
  agentTimeoutSec: 10
```

Except for `spec.networking` and `metadata.name`, every block has defaults. The full key table is in the [Configuration Reference](../../reference/configuration.md).

## Network Declaration

`spec.networking` is the single authority for both the dnsmasq configuration and the nginx listen snippets. `interface` is required and at least one of `ipv4` / `ipv6` must be declared; the two blocks are symmetric and only the declared families are rendered:

- `interface` becomes `interface=` in dnsmasq;
- `ipv4` declares `subnet`, `dhcpRange`, `gateway` and `dns`, which derive the netmask, the DHCP pool and DHCP options 3/6;
- `ipv6` declares `subnet`, `dhcpRange`, `dns` and `bootServerIp`, enabling a DHCPv6 pool, RA and DHCPv6 DNS on the same interface; `bootServerIp` is the control plane's address in that subnet (a single IPv6 address inside the subnet and outside the pool), and the effective server certificate SAN automatically includes `IP:<bootServerIp>` so both 443/4443 certificates and the HTTP redirect allowlist cover it; the default route is advertised by dnsmasq RA from the interface link-local address;
- undeclared families render no DHCP pool, boot options, or nginx `listen` line; with only IPv4 declared, the `dhcp-range=::,static` placeholder is kept to disable dynamic DHCPv6. nginx listeners follow the declared families as `listen <port>` or `listen [::]:<port> ipv6only=on`.

At startup the control plane generates `<state>/control-plane/dnsmasq/dnsmasq.conf` and `<state>/control-plane/state/pki/nginx/listen-{http,https,boot}.conf` from the declaration. **Generated files must not be edited by hand**, or they are overwritten on the next start. `kurrent config status` reports whether the generated file matches the declaration.

## Policy Blocks

| Block | Runtime behavior constrained |
| --- | --- |
| `pki` | Bootstrap token single use and TTL, component certificate lifetime, renew threshold, CRL re-sign period |
| `serverCert` | Management (443) certificate SAN and days; when the `ipv6` block is present the effective SAN automatically includes `IP:<ipv6.bootServerIp>`; 443 drift is reported only by default, while the 4443 boot leaf reissues automatically from the effective SAN |
| `boot` | Boot architecture, menu timeout and auto-boot timeout |
| `auth` | Upper bounds for session, user certificate and management token lifetimes |
| `registration` | deployment enrollment window TTL and admission quota; the window is never opened automatically |
| `credentials` | DHHC-1 periodic rotation and push reconciliation period |

## What's next

- Back to [Declarative Configuration](../configuration.md)
- Node-side declaration: [Node Declaration](./node.md)
- Validation and application: [Validation and Application](./validation.md)
