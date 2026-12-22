# Moving an application (groups)

> **Experimental.** exo-v2v 0.7.0 is an early release, validated in one lab (ESXi 7.0 U3 to Exoscale ch-gva-2 and de-fra-1). Try it on non-critical VMs first; commands and behaviour may change.

A group moves several VMs that work together, for example a load balancer, a
few application servers and a database, as one unit. Every VM is replicated
while it runs, like a single migration. The cutover is coordinated: one
maintenance window, the VMs stopped and started in a set order, health checks
between the steps, and one command to bring the whole application back on
VMware if something fails.

![Group cutover: the tiers stop front to back, every member converts in parallel, then the tiers start back to front with a health check after each](diagrams/group-cutover.svg)

## What a group adds

| Feature | What it does |
|---|---|
| Order | Tiers: tier 1 is the back end (databases), higher tiers are closer to the users. The cutover stops the highest tier first and starts tier 1 first |
| Downtime | Each VM's final copy and conversion start as soon as that VM is off, and the conversions run in parallel: the window is close to the slowest member's downtime, not the sum |
| Private addresses | A vSphere port group maps to a subnet of an Exoscale VPC (a managed private network on request). Each VM keeps its address there, so configurations that name other servers by IP keep working |
| Health checks | TCP, HTTP or a command, run from the appliance after each tier starts. The next tier starts only when the checks pass |
| Hooks | Commands run on the appliance before the first VM stops and after the last tier is healthy (maintenance page, DNS switch) |
| Placement | Anti-affinity groups keep VMs such as the two application servers on different hypervisors |
| Rollback | `group rollback` stops the Exoscale instances and powers the sources on, back end first |
| Resume | The cutover records every step. If the appliance or the command stops, `group cutover` again continues where it stopped |

Members are ordinary migrations named `GROUP-VM` (`shop-db01`): `exo-v2v status`
and the [web status page](web.md) show them, and their logs are in
`~/.exo-v2v/groups/GROUP/logs/`.

## Commands

```bash
exo-v2v group discover shop --vm lb01 --vm app01 --vm app02 --vm db01 --zone ch-gva-2   # draft shop.yaml
#   or --folder DC1/vm/shop, --tag app:shop (vCenter), mixed with --vm
vi shop.yaml                                     # tiers, security groups, health checks, hooks
exo-v2v group plan     shop -f shop.yaml         # every member's plan + the cutover runbook
exo-v2v group create   shop                      # VPC and subnets, anti-affinity groups, receivers
sudo -E exo-v2v group sync shop                  # a cycle on every member, in parallel
sudo -E exo-v2v group sync shop --every 900      # keep them fresh until the window
sudo -E exo-v2v group rehearse shop              # airgapped copies to check first (optional)
exo-v2v rehearsal destroy shop
sudo -E exo-v2v group cutover shop               # the window
exo-v2v group status   shop
sudo -E exo-v2v group rollback shop              # if needed: back on VMware
exo-v2v group cleanup  shop                      # after validation
```

`group plan` checks every VM as `plan` does, plus the group: every port group
mapped, no address used twice, security groups present, instance and private
network quotas. Nothing is created before `group create`.

## The manifest

`group discover` writes a draft from vSphere: one network per port group, with
the addresses VMware Tools reports. A port group that carries the default route
of a VM with several NICs is taken for the front end (the public interface).
Check every line.

```yaml
name: shop
zone: ch-gva-2

defaults:                               # any per-VM key, for every VM
  receiver_template: exo-v2v-linux-legacy
  receiver_template_visibility: private

networks:                               # vSphere port group -> Exoscale
  front:
    source: pg-front
    type: public                        # the instance's public interface (DHCP)
  app:
    source: pg-app
    type: private                       # a subnet v2v-shop-app of the VPC v2v-shop
    cidr: 10.20.0.0/24
    keep_addresses: true                # the VMs' current addresses, fixed on the subnet

# vpc: v2v-shop                         # the default; name an existing VPC to use it as is, or
# vpc: {name: v2v-shop, dns_servers: [10.20.0.53], ntp_servers: [...], domain_search: [...]}

security_groups:                        # created by `group create` when missing
  v2v-shop-web: [tcp/80 0.0.0.0/0, tcp/443 0.0.0.0/0]
  v2v-shop-closed: ["tcp/5432 sg:v2v-shop-closed"]   # a CIDR or sg:GROUP as source

anti_affinity:
  app: [app01, app02]                   # different hypervisors (set at creation)

vms:
  - vm: db01
    tier: 1                             # started first, stopped last
    security_groups: [v2v-shop-closed]
    health: {tcp: 5432}
  - vm: app01
    tier: 2
    security_groups: [v2v-shop-closed]
    health: {http: "http://{public_ip}:8080/health", expect: ok}
  - vm: app02
    tier: 2
    security_groups: [v2v-shop-closed]
    health: {http: "http://{public_ip}:8080/health", expect: ok}
  - vm: lb01
    tier: 3                             # stopped first, started last
    security_groups: [v2v-shop-web]
    health: {http: "http://{public_ip}/", expect: "beats"}
    name: lb01                          # renamed at cleanup (default: v2v-shop-lb01)
    public: {elastic_ip: new, reverse_dns: shop.example.com}

dns:                                    # Exoscale DNS: switched once the last tier is healthy
  ttl: 60
  records: {www.example.com: lb01}

hooks:
  pre_cutover: ./maintenance-page.sh on
  post_cutover: ./notify.sh {lb01.address}

cutover:
  parallel: 8                           # member cutovers at a time
  max_window: 30m                       # stop when exceeded
  rollback_on_failure: false            # true: roll back on any failure
  health_timeout: 10m
  max_sync_age: 6h                      # members must have synced this recently

rehearsal:                              # see Rehearsal
  access: [203.0.113.0/24]
  ssh_keys: [ssh-ed25519 AAAA... alice@example.com]
  ttl: 8h
```

| Key | Meaning |
|---|---|
| `networks.NAME.source` | A vSphere port group. Every NIC of every member must be on a mapped port group |
| `networks.NAME.type` | `public`: the instance's public interface, DHCP. `private`: a VPC subnet (default), or a managed private network |
| `networks.NAME.exoscale` | `vpc` (default) or `private-network`: Exoscale deprecated managed private networks, but organizations that have them (or use them with Private Connect) still can. Manifests from before 0.7 keep private networks |
| `networks.NAME.cidr` | The port group's subnet. On a VPC it must be in RFC 1918 (10/8, 172.16/12, 192.168/16) and its first four addresses (`.0` to `.3`, the router is `.1`) and the broadcast address are reserved; on a private network the top host address (`.254` of a /24) belongs to Exoscale's DHCP server. A VM on a reserved address must be renumbered |
| `networks.NAME.exoscale_name` | The subnet (or private network) name, `v2v-GROUP-NAME` by default; an existing one is used as is (the appliance role only attaches `v2v-*` networks) |
| `vpc` | The VPC of the group's subnets: a name (default `v2v-GROUP`, created by `group create`; an existing VPC is used and never deleted), or `{name, dns_servers, ntp_servers, domain_search, member_rules}`. DHCP options apply to every subnet of the VPC. `member_rules: false` leaves out the `v2v-GROUP-vpc` security group (below) |
| `networks.NAME.renumber` | A new subnet of the same size: every member keeps its host part there, and the guests' configurations are rewritten ([renumbering](public.md#renumbering-private-addresses)) |
| `vms[].tier` | 1 = back end. Members of a tier stop and start together |
| `vms[].ip` | `{NETWORK: ADDRESS}` when VMware Tools do not report the address, or to give the VM a new one (renumbered in the guest) |
| `vms[].public` | `elastic_ip: new` or an existing Elastic IP, `reverse_dns: NAME` ([Public IPs and DNS](public.md)) |
| `vms[].security_groups` | Attached at cutover. Existing groups, or ones defined under `security_groups:` |
| `vms[].health` | `tcp: PORT`, `http: URL` (2xx/3xx, optional `expect: TEXT` in the body), `command: SHELL` (exit 0), `timeout` |
| `vms[].name` | The instance's final name, applied by `group cleanup` |
| `vms[]` other keys | As the `plan` options: `instance_type`, `system_disk`, `receiver_template`, `receiver_template_visibility`, `fold`, `no_fold` |
| `dns` | `ttl` and `records: {FQDN: VM}`: A records of Exoscale DNS zones pointed at the member's Elastic IP (or instance IP) at cutover |
| `security_groups` | `{NAME: [RULE, ...]}`, a rule `tcp/PORT[-PORT] SOURCE`, `udp/...` or `icmp SOURCE`, the source a CIDR or `sg:GROUP`. `group plan` shows how existing groups differ; `group create --update-rules` adds what they miss |

Unknown top-level keys are refused (a typo would otherwise be ignored).

Placeholders in health checks and hooks: `{public_ip}`, `{private_ip}`,
`{ip.NETWORK}`, `{elastic_ip}`, `{address}` (the Elastic IP, or the public IP
without one) for the member's own, and `{VM.public_ip}`, `{VM.address}`, ...
for any member. Hooks also get `V2V_GROUP`, `V2V_STEP` and
`V2V_<VM>_PUBLIC_IP` / `V2V_<VM>_PRIVATE_IP` in their environment, and run in
the manifest's directory.

## Networks

Each Exoscale instance gets its public interface first, then one NIC per
private network, in the order of the source NICs. `group create` attaches the
subnets (or private networks) to the receivers, each with the VM's address, so
their MAC addresses are known before the cutover (a VPC NIC's MAC is not in the
Exoscale API: the receiver's DHCP lease tells which NIC has which address). The
conversion then writes a map into the guest (`/etc/v2v-netfix.map`) that the
first-boot network fix follows:

| Source NIC | On Exoscale |
|---|---|
| On a public port group (DHCP) | The public interface, DHCP |
| Static address on a private port group | The NIC with the same address. Its gateway is removed: the default route goes through the public interface |
| Only private NICs (a typical database) | The same, plus a DHCP configuration for the public interface |

The fix works on ifupdown, netplan, NetworkManager keyfiles and ifcfg files,
whatever the interface names were on VMware (`ens192`, `eth0`...). Windows gets
its addresses from a first-boot task that matches the new adapters by MAC.

A VPC subnet is routed: an instance reaches another one through the subnet's
router (`.1`), never on-link (the static `/24` a guest kept from VMware would
ask for its neighbours by ARP, and get no answer). So on a VPC:

- Linux guests get `v2v-vpc.service`, whatever their network stack: once the
  network is up, each VPC NIC's address becomes a `/32`, the router is on-link,
  and the NIC's subnet plus the group's other subnets go through it (a subnet
  the VM has a NIC on goes through that NIC). Log: `/var/log/v2v-vpc.log`.
  NetworkManager puts the configured `/24` back next to the `/32`, with its
  own on-link route at a higher metric: the routes through the router still
  win (tested across reboots on AlmaLinux 9).
- Windows guests switch their VPC NICs to DHCP (the VPC's DHCP server hands out
  the same fixed address, with the routes), plus persistent routes to the
  group's other subnets. DNS servers set on the NIC stay. Log:
  `C:\ProgramData\exo-v2v\vpc.log`.

Every member keeps a public IP. Its security groups decide what reaches it:
with `v2v-shop-closed` above, nothing does except the appliance, which the
migration's own `exo-v2v-<member>` group lets in (SSH and the health check
ports) until `cleanup`. Security groups do filter VPC traffic: every member also
gets `v2v-GROUP-vpc`, which lets in TCP, UDP and ICMP from the group's subnets
(leave it out with `vpc: {member_rules: false}` and write your own rules).
Traffic between members on a managed private network is not filtered.

The load balancer's public IP is its receiver's IP, known from `group create`
on, so DNS can be prepared before the window. An [Elastic IP](public.md) is
known from `group create` too and outlives the instance; DNS records on
Exoscale DNS can be switched by the cutover itself (`dns:`).

Static DNS servers in the guests' configurations are kept. If they are on
premises, change them before the cutover or in the `post_cutover` hook.

## The cutover

1. **Preflight**: every member synced within `max_sync_age`, its receiver running
   and attached to its private networks, no blocking problem in the preflight
   reports, no other command running on it.
2. **Last warm cycle** on every member in parallel, to make the final copies small.
3. **`pre_cutover` hook.** Nothing is stopped before this point: a failure here
   leaves the application running on VMware.
4. **Stop, front to back.** The members of the highest tier shut down; each
   member's final copy and conversion start as soon as it is off. When the whole
   tier is off, the next one shuts down.
5. **Conversions** run in parallel, each on its own instance, with the volume
   rebuilds that some filesystems need.
6. **Instances stopped and resized** to their final types.
7. **Start, back to front.** Tier 1 starts and its health checks must pass, then
   tier 2, and so on.
8. **DNS records** (`dns:`) pointed at the new addresses; the cutover waits
   until Exoscale's nameservers serve them (at most 3 minutes, see
   [DNS records](public.md#dns-records)).
9. **`post_cutover` hook**, then the report: the window (first stop to the last
   tier healthy) and each member's downtime.

If a step fails, the cutover stops there and prints the state. The members that
were converting finish first, so each one stops in a consistent state. Then
either fix the problem and run `group cutover` again, which resumes, or run
`group rollback`. With `rollback_on_failure: true`, or when `max_window` is
exceeded with it, the rollback starts by itself.

The VMs are shut down cleanly in order, so the database stops after the
applications that write to it and each disk is consistent: no snapshot across
VMs is needed.

## Rollback

`group rollback` stops the Exoscale instances, front first, then powers the
sources on, back end first, waiting for VMware Tools in each tier before the
next one. Members whose conversion had not started keep their receivers:
`group sync` continues from their last cycle. Converted members must be created
again for another attempt: `group cleanup shop --delete-instances`, then
`group plan`, `create` and `sync`.

Data written on Exoscale after the cutover is not copied back.

## Clean-up

After you validated the application, `group cleanup` removes each member's
`exo-v2v-<member>` security group and rollback volumes, and renames the
instances to their `name`. The private networks, anti-affinity groups and
security groups stay: the migrated instances use them.

`group cleanup --delete-instances` abandons the move: it deletes the instances
and volumes (`--force` for members already cut over), then the networks, groups
and security groups `group create` made.

## Limits

- One appliance replicates every member: it must see all their datastores.
- Members are listed by name or path (`--vm`), by vCenter folder or tag (`group discover`).
- One zone per group.
- One VPC per group (an instance's subnets are all in one VPC). Exoscale allows 15 VPCs per
  organization, and each zone's default VPC counts: name an existing VPC when the quota is full.
- VPC subnets: RFC 1918 blocks only; addresses `.0` to `.3` and the broadcast address are reserved.
