"""0.7: VPC subnets for group private networks (manifest, plan, guest fix-up)."""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "exo_v2v", "receiver"))
from exo_v2v import group as G  # noqa: E402
from exo_v2v import plan  # noqa: E402
import guestfix  # noqa: E402


def nic(mac, pg, ips=(), origin="manual"):
    return {"label": "Network adapter 1", "mac": mac, "port_group": pg, "connected": True,
            "ips": [{"ip": i, "prefix": 24, "origin": origin} for i in ips]}


def manifest(**kw):
    m = {"name": "shop", "zone": "ch-gva-2",
         "networks": {"front": {"source": "pg-front", "type": "public"},
                      "app": {"source": "pg-app", "type": "private", "cidr": "10.20.0.0/24"},
                      "db": {"source": "pg-db", "type": "private", "cidr": "10.30.0.0/24"}},
         "vms": [{"vm": "db01", "tier": 1}, {"vm": "app01", "tier": 2}]}
    m.update(kw)
    return m


def test_vpc_is_the_default_backend():
    m = G.validate(manifest())
    assert m["vpc"] == {"name": "v2v-shop", "dns_servers": [], "ntp_servers": [], "domain_search": [],
                        "member_rules": True}
    for k in ("app", "db"):
        assert m["networks"][k]["exoscale"] == "vpc" and m["networks"][k]["vpc"] == "v2v-shop"
    assert "exoscale" not in m["networks"]["front"]


def test_existing_vpc_and_dhcp_options():
    m = G.validate(manifest(vpc={"name": "prod", "dns_servers": "10.20.0.53", "ntp_servers": ["10.20.0.123"]}))
    assert m["vpc"]["name"] == "prod" and m["vpc"]["dns_servers"] == ["10.20.0.53"]
    assert m["networks"]["app"]["vpc"] == "prod"
    assert G.validate(manifest(vpc="prod"))["vpc"]["name"] == "prod"


def test_private_network_stays_an_option():
    nets = manifest()["networks"]
    nets["db"]["exoscale"] = "private-network"
    m = G.validate(manifest(networks=nets))
    assert m["networks"]["db"]["exoscale"] == "private-network" and "vpc" not in m["networks"]["db"]
    nets["db"]["exoscale"] = "vlan"
    with pytest.raises(SystemExit):
        G.validate(manifest(networks=nets))
    with pytest.raises(SystemExit):
        G.validate(manifest(vpc={"name": "x", "routers": ["10.0.0.1"]}))


def test_network_map_vpc_routes_and_router():
    m = G.validate(manifest())
    nets, errs = plan.network_map([nic("00:50:56:00:00:31", "pg-app", ["10.20.0.31"]),
                                   nic("00:50:56:00:00:32", "pg-db", ["10.30.0.31"])], m["networks"])
    assert not errs
    app, db = nets[1], nets[2]
    assert app["kind"] == "vpc" and app["vpc"] == "v2v-shop" and app["ip"] == "10.20.0.31"
    assert app["cidr"] == "10.20.0.0/24" and app["router"] == "10.20.0.1"
    assert app["routes"] == [] and db["routes"] == [] and db["router"] == "10.30.0.1"   # on both subnets
    only_app, errs = plan.network_map([nic("00:50:56:00:00:41", "pg-app", ["10.20.0.41"])], m["networks"])
    assert not errs and only_app[1]["routes"] == ["10.30.0.0/24"]       # db's subnet through app's router


def test_network_map_vpc_reserved_addresses():
    m = G.validate(manifest())
    for host in ("10.20.0.1", "10.20.0.2", "10.20.0.3"):
        _, errs = plan.network_map([nic("00:50:56:00:00:31", "pg-app", [host])], m["networks"])
        assert errs and "reserved" in errs[0]
    _, errs = plan.network_map([nic("00:50:56:00:00:31", "pg-app", ["10.20.0.4"])], m["networks"])
    assert not errs
    nets, errs = plan.network_map([nic("00:50:56:00:00:31", "pg-app", ["10.20.0.254"])], m["networks"])
    assert not errs            # the top host is fine on a VPC (a private network keeps it for DHCP)
    nets = manifest()["networks"]
    nets["app"]["exoscale"] = "private-network"
    m = G.validate(manifest(networks=nets))
    _, errs = plan.network_map([nic("00:50:56:00:00:31", "pg-app", ["10.20.0.254"])], m["networks"])
    assert errs and "DHCP" in errs[0]


def test_network_map_renumbered_vpc():
    nets = manifest()["networks"]
    nets["app"]["renumber"] = "10.120.0.0/24"
    m = G.validate(manifest(networks=nets))
    out, errs = plan.network_map([nic("00:50:56:00:00:31", "pg-app", ["10.20.0.31"])], m["networks"])
    assert not errs and out[1]["ip"] == "10.120.0.31" and out[1]["router"] == "10.120.0.1"
    assert out[1]["cidr"] == "10.120.0.0/24"


NETMAP = [{"mac": "06:b5:f4:00:18:db", "mode": "dhcp"},
          {"mac": "0e:00:00:08:fe:79", "mode": "static", "ip": "10.20.0.31", "prefix": 24, "nogw": True,
           "vpc": {"router": "10.20.0.1", "routes": ["10.20.0.0/24", "10.40.0.0/24"]}},
          {"mac": "0e:00:00:08:fe:7a", "mode": "dhcp",
           "vpc": {"router": "10.30.0.1", "routes": ["10.30.0.0/24"]}}]


def test_vpc_list_and_netfix_map():
    lst = guestfix.vpc_list(NETMAP).splitlines()
    assert lst[1:] == ["0e:00:00:08:fe:79 10.20.0.31 10.20.0.1 10.20.0.0/24 10.40.0.0/24",
                       "0e:00:00:08:fe:7a - 10.30.0.1 10.30.0.0/24"]
    assert guestfix.vpc_list(NETMAP[:1]) is None
    # the static config still moves to the VPC NIC (v2v-netfix), v2v-vpc then fixes its routing
    assert "0e:00:00:08:fe:79 static 10.20.0.31/24 nogw" in guestfix.netfix_map(NETMAP)


def test_windows_vpc_script():
    ps1 = guestfix.win_vpc_ps1(NETMAP)
    assert '@{ Mac = "0E-00-00-08-FE-79"; Router = "10.20.0.1"; Routes = @("10.40.0.0/24") }' in ps1
    assert '@{ Mac = "0E-00-00-08-FE-7A"; Router = "10.30.0.1"; Routes = @() }' in ps1
    assert guestfix.win_static_ps1(NETMAP) is None          # VPC NICs are not made static
    assert "exo-v2v\\vpc.log" in ps1 and "schtasks /delete /tn exo-v2v-vpc" in ps1


@pytest.mark.skipif(os.geteuid() != 0 and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode,
                    reason="needs root (network namespace)")
@pytest.mark.skipif(not shutil.which("ip"), reason="needs iproute2")
def test_vpc_script_in_a_netns(tmp_path):
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "v2v-vpc.list").write_text(guestfix.vpc_list(NETMAP))
    (tmp_path / "v2v-vpc").write_text(guestfix.VPC_SH)
    ns = f"v2vt{os.getpid()}"
    run = lambda *c: subprocess.run(sudo + list(c), capture_output=True, text=True)   # noqa: E731
    try:
        assert run("ip", "netns", "add", ns).returncode == 0
        for i, mac in ((1, "0e:00:00:08:fe:79"), (2, "0e:00:00:08:fe:7a")):
            run("ip", "link", "add", f"v{ns[-6:]}{i}", "type", "veth", "peer", "name", f"e{i}", "netns", ns)
            run("ip", "-n", ns, "link", "set", f"e{i}", "address", mac, "up")
            run("ip", "link", "set", f"v{ns[-6:]}{i}", "up")
        run("ip", "-n", ns, "addr", "add", "10.20.0.31/24", "dev", "e1")
        run("ip", "-n", ns, "addr", "add", "10.30.0.40/32", "dev", "e2")
        p = run("ip", "netns", "exec", ns, "env", f"V2V_ROOT={tmp_path}", "sh", str(tmp_path / "v2v-vpc"))
        assert p.returncode == 0
        a, r = run("ip", "-n", ns, "-br", "a").stdout, run("ip", "-n", ns, "r").stdout
        assert "10.20.0.31/32" in a and "10.20.0.31/24" not in a
        assert "10.40.0.0/24 via 10.20.0.1 dev e1" in r and "10.20.0.0/24 via 10.20.0.1 dev e1" in r
        assert "10.30.0.0/24 via 10.30.0.1 dev e2" in r and "10.30.0.1 dev e2 scope link" in r
        assert "10.30.0.40/32" in a
    finally:
        run("ip", "netns", "del", ns)
        run("rm", "-rf", str(tmp_path / "var"))      # the script ran as root: its log is root's


def test_member_rules_security_group():
    m = G.validate(manifest())
    assert m["security_groups"]["v2v-shop-vpc"] == [
        "tcp/1-65535 10.20.0.0/24", "udp/1-65535 10.20.0.0/24", "icmp 10.20.0.0/24",
        "tcp/1-65535 10.30.0.0/24", "udp/1-65535 10.30.0.0/24", "icmp 10.30.0.0/24"]
    assert all("v2v-shop-vpc" in v["security_groups"] for v in m["vms"])
    m = G.validate(manifest(vpc={"member_rules": False}))
    assert "v2v-shop-vpc" not in m["security_groups"]
    nets = manifest()["networks"]
    for n in nets.values():
        if n["type"] == "private":
            n["exoscale"] = "private-network"
    assert "v2v-shop-vpc" not in G.validate(manifest(networks=nets))["security_groups"]


def test_vpc_subnets_must_be_rfc1918():
    nets = manifest()["networks"]
    nets["app"]["cidr"] = "100.64.5.0/24"
    with pytest.raises(SystemExit):
        G.validate(manifest(networks=nets))
    nets["app"]["renumber"] = "10.64.5.0/24"            # renumbered into 10/8: fine
    assert G.validate(manifest(networks=nets))["networks"]["app"]["exoscale"] == "vpc"
    del nets["app"]["renumber"]
    nets["app"]["exoscale"] = "private-network"         # managed private networks took any block
    G.validate(manifest(networks=nets))


from exo_v2v import rehearsal as RH  # noqa: E402


class FakeSt(dict):
    def __init__(self, plan_, name="shop-db01"):
        super().__init__(plan=plan_)
        self.name = name


def test_rehearsal_layout_on_a_vpc(tmp_path, monkeypatch):
    monkeypatch.setenv("EXO_V2V_HOME", str(tmp_path))
    vpcnet = {"kind": "vpc", "vpc": "v2v-shop", "cidr": "10.20.0.0/24"}
    p1 = {"group": "shop", "networks": [{"network": "public"},
                                        {"network": "v2v-shop-app", "ip": "10.20.0.254", "name": "app", **vpcnet}],
          "inventory": {"nics": [{"dns": ["10.20.0.53", "10.20.0.1"]}]}}
    rh = RH.Rehearsal("shop")
    rh.data = {"settings": {**RH.DEFAULTS, "front_cidr": "172.31.255.0/24"}}
    nets = RH.layout(rh, {"db01": FakeSt(p1)}, None)          # a VPC network needs no API call
    front, app = nets
    assert front["relay_ip"] == "172.31.255.254" and front["vpc"] == "v2v-shop-rh"
    assert app["cidr"] == "10.20.0.0/24" and app["relay_ip"] == "10.20.0.253"   # .254 is a member's
    assert app["aliases"] == ["10.20.0.53"] and app["kind"] == "vpc"
    assert app["dns_unanswered"] == ["10.20.0.1"]      # the VPC router's address: not the relay's


def test_relay_files_on_a_vpc():
    rh = RH.Rehearsal("shop")
    rh.data = {"settings": {**RH.DEFAULTS, "front_cidr": "172.31.255.0/24", "hosts": {}},
               "networks": [{"name": "v2v-shop-rh-front", "role": "front", "relay_ip": "172.31.255.254",
                             "aliases": []},
                            {"name": "v2v-shop-rh-app", "role": "private", "relay_ip": "10.20.0.253",
                             "aliases": ["10.20.0.53"]}]}
    f = RH.relay_files(rh, None)
    assert "DHCP=ipv4" in f["/etc/systemd/network/20-v2v-vpc.network"]
    assert "Address=10.20.0.53/32" in f["/etc/systemd/network/05-v2v-lo.network"]
    conf = f["/etc/dnsmasq.d/v2v-relay.conf"]
    assert "listen-address=10.20.0.253" in conf and "listen-address=10.20.0.53" in conf
