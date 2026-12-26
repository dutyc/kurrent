# Validation and Application

The CLI runs the same schema inside the component images and keeps no local field allowlist. Validation completes before anything is written, so a failure changes no files and starts no containers.

```bash
sudo kurrent config validate              # Control-plane declaration
sudo kurrent config validate --node       # Node declaration
sudo kurrent config show                  # Effective declaration with defaults injected
```

## Validation Rules

| Rule | Behavior |
| --- | --- |
| `extra="forbid"` | Unknown fields, typos and old keys are rejected |
| Default injection | Missing policy blocks use schema defaults |
| Cross-field checks | Subnet/gateway/pool consistency, at least one of `ipv4`/`ipv6`, token TTL caps, certificate day caps and more |
| Address families | `spec.networking` accepts only `interface`, `ipv4` and `ipv6`; legacy flat fields are rejected, as are explicit `null` blocks. When `ipv6` is present, `bootServerIp` is required, must be a single IPv6 address inside the subnet and outside the DHCP pool; `ipv6.dns` and `bootServerIp` reject CIDRs, zone ids, IPv4-mapped, link-local, unspecified, multicast and loopback addresses at declaration time, and `bootServerIp` must not be the subnet network address |
| URL fields | Control-plane URLs and `advertiseUrl` accept only absolute http(s) URLs without userinfo, query or fragment; IPv6 hosts must be bracketed, and zone ids, unbracketed IPv6 and IPv4-mapped IPv6 are rejected |
| Data-plane address | `storagerIp` and `--storager-ip` reject zone ids, IPv4-mapped IPv6, and loopback, unspecified, link-local and multicast addresses; the control-plane iSCSI hostname fallback remains unchanged |
| Paths/NQN | Absolute paths, NQN namespace and addresses are validated at declaration time; node identity is checked against the state file by join |
| Version lock | `apiVersion` and `kind` must match |

## Applying to the Control Plane

```bash
sudo kurrent init --system
```

1. build the validation image (internal step);
2. validate the declaration with the runtime schema inside the image; when `spec.networking.ipv6` is present, the effective server certificate SAN and HTTP redirect allowlist automatically include `IP:<bootServerIp>` without writing it back to the declaration; the default SAN follows the declared families (IPv4 defaults to `IP:127.0.0.1,DNS:localhost`; IPv6 appends `bootServerIp`);
3. apply the declaration to `control_plane/kurrent.yaml`, then to `/etc/kurrent/kurrent.yaml` for system deployments;
4. start or recreate containers and restart the control plane;
5. wait for `/healthz`; a failed startup derivation returns 503;
6. confirm dnsmasq stays running.

On any failure: validation failures write nothing; startup failures restore the previous declaration, restart the control plane and dnsmasq, and return a non-zero exit code.

## Applying to a Storage Node

```bash
sudo kurrent join <cp-url> [--token <token>] [--storager-ip <data-plane-ip>]
```

1. read or generate the node declaration (the nvmet backend needs `--storager-ip <ip>` when generating it or when `spec.agent.storagerIp` is missing);
2. merge defaults and validate with the same schema inside the agent image;
3. write `storager/state/agent.id` and boot credentials under the node state root (first run needs `--agent-id`);
4. inject compose variables from `diskDir`, the node state root and trust anchors, start the agent and confirm it stays running;
5. for the nvmet backend, pre-check host prerequisites (kernel modules, configfs, `tlshd >= 1.5.0`) and restart nvmet-host after derived credentials arrive.

A failed declaration validation writes no files.

## What's next

- Back to [Declarative Configuration](../configuration.md)
- Control-plane declaration: [Control-Plane Declaration](./control-plane.md)
- Node declaration: [Node Declaration](./node.md)
- Runtime state and drift: [Drift and Overrides](./drift.md)
