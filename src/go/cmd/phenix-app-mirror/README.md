### mirror

The `mirror` app configures cluster-wide packet mirroring for specific VLANs
to a specific interface on a predefined node using GRE tunnels.

For example, let's assume the app is configured as follows in the scenario
file:

```yaml
apiVersion: phenix.sandia.gov/v2
kind: Scenario
metadata:
  name: foobar
  annotations:
    topology: traffic-gen
spec:
  apps:
  - name: mirror
    metadata:
      version: v1
      tapName: capture-mirror
    hosts:
    - hostname: monitor
      metadata:
        interface: IF0
        vlans:
        - EXP_1
```

| App metadata field | Default | Meaning |
| --- | --- | --- |
| `tapName` | random `<8 chars>-mirror` | Host tap name created on each cluster host for the mirror network. Set it in `v1` metadata when another host-side control needs to know the tap name before `post-start`; it must be a safe Linux interface name of at most 15 characters. |

| Host metadata field | Default | Meaning |
| --- | --- | --- |
| `interface` | required | Interface on the target VM that receives mirrored traffic. This is not the cluster-host mirror tap name. |
| `setupOVS` | `false` | Set up Open vSwitch in the target VM, which must run Linux and have Open vSwitch installed. See below. |

Given the above configuration, each cluster host participating in the
experiment except for the cluster host the `monitor` VM is scheduled on will
create a GRE tunnel port in OVS to the cluster host the `monitor` VM is
scheduled on. Each cluster host will also create an OVS mirror that includes
taps from all VMs with an interface in the `EXP_1` VLAN that are not routers
or firewalls, using the GRE tunnel as the destination port for the mirrored
traffic, except for the cluster host the `monitor` VM is scheduled on, which
will instead use the tap of the `IF0` interface for the `monitor` VM as the
mirror destination.

The tunnel ports have `df_default=false`: a full-size frame does not fit in one
packet of the network between the cluster hosts once the tunnel headers are
added, so it is sent in fragments. With Open vSwitch's default it would be lost.

#### Capture in the target VM

The target VM receives the mirrored frames inside a tunnel. With
`setupOVS: true` the app injects the startup script
`/etc/phenix/startup/99-setup-ovs.sh`, which unpacks them: it creates the bridge
`phenix` with the GRE port `sniffer`, sends every frame that arrives there to the
interface `phenix`, and brings that interface up. Capture on the interface
`phenix`. The frames keep their VLAN tag, so a filter needs `vlan and` first
(`tcpdump -i phenix 'vlan and icmp'`).

If Open vSwitch restarts in the VM, run the script again: Open vSwitch keeps the
bridge and the port, but not the flow.

#### Output

The app prints the experiment it read with `metadata`, `spec` and `status` as
the stage left them. Other top-level fields pass through unchanged, but fields
inside those three that the phenix types the app is built with do not know are
dropped.

#### Failures

The app exits 1 without printing the experiment when a stage fails, when it is
not given exactly one argument (the stage), when that is not one of
`configure`, `pre-start`, `post-start`, `running` and `cleanup` (or
`version`), or when stdin is not an experiment, so phenix fails the stage. A failing `post-start` first removes the
taps and mirrors it created, and the app records `status.apps.mirror` only
when `post-start` succeeds. `cleanup` has nothing to remove without that
status, as after a failed start, and succeeds.
