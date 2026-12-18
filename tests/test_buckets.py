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


if __name__ == "__main__":
    unittest.main()
