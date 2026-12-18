import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from mikrotik_pcc import Config, Link, calcular_buckets, gerar_script, validar  # noqa: E402


def share_error(vels, buckets):
    sv, sb = sum(vels), sum(buckets)
    return max(abs(v / sv - b / sb) * 100 for v, b in zip(vels, buckets))


class TestBuckets(unittest.TestCase):
    def test_exact_ratio(self):
        self.assertEqual(calcular_buckets([700, 600], tolerancia=0), [7, 6])
        self.assertEqual(calcular_buckets([1000, 500, 500]), [2, 1, 1])
        self.assertEqual(calcular_buckets([300, 300, 300, 300]), [1, 1, 1, 1])

    def test_old_bug_700_600(self):
        # o código antigo dava 2:1 (66%/33%) para 54%/46%
        b = calcular_buckets([700, 600])
        self.assertLessEqual(share_error([700, 600], b), 1.0)

    def test_decimal_speeds(self):
        self.assertEqual(calcular_buckets([2.5, 5]), [1, 2])

    def test_single_link(self):
        self.assertEqual(calcular_buckets([500]), [1])

    def test_many_links_any_count(self):
        for n in range(2, 16):
            vels = [100 + 37 * i for i in range(n)]
            b = calcular_buckets(vels, max_buckets=64)
            self.assertEqual(len(b), n)
            self.assertTrue(all(x >= 1 for x in b))
            self.assertLessEqual(sum(b), 64)
            self.assertLessEqual(share_error(vels, b), 1.5, (vels, b))

    def test_respects_max(self):
        b = calcular_buckets([997, 991, 983], max_buckets=10)
        self.assertLessEqual(sum(b), 10)
        self.assertEqual(b, [1, 1, 1])

    def test_very_unequal(self):
        b = calcular_buckets([1000, 10], max_buckets=32)
        self.assertEqual(len(b), 2)
        self.assertEqual(b[1], 1)
        self.assertLessEqual(sum(b), 32)

    def test_rejects_zero(self):
        with self.assertRaises(ValueError):
            calcular_buckets([100, 0])


class TestScript(unittest.TestCase):
    def cfg(self, **kw):
        links = [
            Link("LINK1", "ether2", "192.168.18.1", "8.8.8.8", velocidade=700),
            Link("LINK2", "pppoe-out1", "", "1.1.1.1", velocidade=600, dist_main=2),
            Link("LINK3", "ether4", "192.168.8.1", "9.9.9.9", velocidade=300, dist_main=3, ativo=False),
        ]
        return Config(links=links, **kw)

    def test_pcc_rules_cover_all_buckets(self):
        s = gerar_script(self.cfg(tolerancia=0))
        pcc = [l for l in s.splitlines() if "per-connection-classifier" in l]
        self.assertEqual(len(pcc), 13)
        for i in range(13):
            self.assertIn(f":13/{i} ", s)
        self.assertNotIn("new-connection-mark=LINK3 passthrough=yes comment=\"PCC LINK3", s)

    def test_no_hardcoded_links(self):
        s = gerar_script(self.cfg())
        for nome in ("LINK1", "LINK2", "LINK3"):
            self.assertIn(f"new-routing-mark={nome}", s)

    def test_pppoe_uses_interface_as_gateway(self):
        s = gerar_script(self.cfg())
        self.assertIn("gateway=pppoe-out1 routing-table=LINK2", s)

    def test_failover_routes(self):
        s = gerar_script(self.cfg())
        self.assertIn("gateway=pppoe-out1 routing-table=LINK1 distance=2", s)

    def test_validation(self):
        c = self.cfg()
        c.links[1].ip_teste = "8.8.8.8"
        c.links[0].nome = "LINK 1"
        erros = validar(c)
        self.assertTrue(any("8.8.8.8" in e for e in erros))
        self.assertTrue(any("LINK 1" in e for e in erros))


class TestNatFirewall(unittest.TestCase):
    def cfg(self, **kw):
        links = [
            Link("LINK1", "ether2", "192.168.18.1", "8.8.8.8", velocidade=700),
            Link("LINK2", "pppoe-out1", "", "1.1.1.1", velocidade=600),
            Link("LINK3", "ether4", "", "9.9.9.9", velocidade=50, tipo="dhcp"),
        ]
        return Config(links=links, **kw)

    def test_pppoe_detected(self):
        self.assertEqual(Link("X", "pppoe-out2").tipo, "pppoe")

    def test_nat_lista(self):
        s = gerar_script(self.cfg())
        self.assertIn("action=masquerade out-interface-list=WAN", s)
        self.assertNotIn("action=masquerade out-interface=ether2", s)

    def test_nat_interface(self):
        s = gerar_script(self.cfg(nat="interface"))
        self.assertIn("action=masquerade out-interface=ether2", s)
        self.assertNotIn("out-interface-list=WAN", s)

    def test_pppoe_snat_script_escapes_dollar(self):
        s = gerar_script(self.cfg())
        self.assertIn('to-addresses=\\$\\"local-address\\"', s)
        self.assertIn("profile=PCC-LINK2", s)

    def test_dhcp_script(self):
        s = gerar_script(self.cfg())
        self.assertIn("add-default-route=no", s)
        self.assertIn('gateway=\\$\\"gateway-address\\"', s)
        self.assertIn('to-addresses=\\$\\"lease-address\\"', s)
        # rota sem gateway conhecido nasce desativada
        self.assertIn("gateway=ether4 routing-table=LINK3 distance=1 check-gateway=ping disabled=yes", s)

    def test_static_needs_gateway(self):
        c = self.cfg()
        c.links[0].gateway = ""
        self.assertTrue(any("gateway" in e for e in validar(c)))

    def test_firewall(self):
        from mikrotik_pcc import _firewall_cfg
        fw = _firewall_cfg({"portas_router": [{"proto": "udp", "porta": "51820"}],
                            "encaminhamentos": [{"proto": "tcp", "porta": "80", "para": "192.168.1.5", "link": "LINK1"}]})
        s = gerar_script(self.cfg(firewall=fw))
        self.assertIn("chain=input action=accept in-interface-list=WAN protocol=udp dst-port=51820", s)
        self.assertIn("in-interface=ether2 protocol=tcp dst-port=80 to-addresses=192.168.1.5", s)
        self.assertIn('chain=forward action=drop comment="PCC FWD bloqueia o resto"', s)
        self.assertIn("src-address-list=Scanner", s)
        self.assertNotIn("fasttrack", s)

    def test_blackholes(self):
        from mikrotik_pcc import _firewall_cfg
        c = self.cfg(firewall=_firewall_cfg(True), redes_locais=["192.168.10.0/24", "10.0.0.0/8"])
        s = gerar_script(c)
        for rede in ("10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16", "198.18.0.0/15", "240.0.0.0/4"):
            self.assertIn(f"/ip route add dst-address={rede} blackhole distance=254", s)
        self.assertNotIn("dst-address=224.0.0.0/4 blackhole", s)
        # sem duplicar na lista do PCC: 192.168.10.0/24 já está dentro de 192.168.0.0/16
        self.assertNotIn("address=192.168.10.0/24", s)
        self.assertEqual(s.count("list=PCC-LOCAL address=10.0.0.0/8"), 1)
        self.assertIn("dst-address-list=!PCC-LOCAL", s)

    def test_blackholes_off(self):
        from mikrotik_pcc import _firewall_cfg
        s = gerar_script(self.cfg(firewall=_firewall_cfg({"blackholes": False})))
        self.assertNotIn("blackhole distance=254", s)

    def test_firewall_invalid_port(self):
        from mikrotik_pcc import _firewall_cfg
        fw = _firewall_cfg({"portas_router": [{"proto": "icmp", "porta": "abc"}]})
        self.assertEqual(len(validar(self.cfg(firewall=fw))), 2)


if __name__ == "__main__":
    unittest.main()
