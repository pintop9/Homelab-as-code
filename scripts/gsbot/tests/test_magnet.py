import unittest

import magnet

H = "c9e15763f722f23e98a29decdfae341b98d53056"
M1 = f"magnet:?xt=urn:btih:{H}&dn=Cosmos+Laundromat&tr=udp%3A%2F%2Ftracker.example%3A1337"
M2 = "magnet:?xt=urn:btih:dd8255ecdc7ca55fb0bbf81323d87062db1f6d1c&dn=Big%20Buck%20Bunny"


class ParseTests(unittest.TestCase):
    def test_finds_magnets_in_text(self):
        text = f"grab this {M1}, and also\n{M2}."
        self.assertEqual(magnet.parse_magnets(text), [M1, M2])

    def test_dedupes_same_hash(self):
        self.assertEqual(magnet.parse_magnets(f"{M1} {M1.upper().replace('MAGNET', 'magnet')}"), [M1])

    def test_ignores_magnets_without_bt_hash(self):
        self.assertEqual(magnet.parse_magnets("magnet:?dn=nothing magnet:?xt=urn:sha1:abc"), [])
        self.assertEqual(magnet.parse_magnets("no links here"), [])

    def test_name_and_trackers(self):
        self.assertEqual(magnet.magnet_name(M1), "Cosmos Laundromat")
        self.assertEqual(magnet.magnet_name(M2), "Big Buck Bunny")
        self.assertTrue(magnet.magnet_name(f"magnet:?xt=urn:btih:{H}").startswith("magnet c9e15763"))
        self.assertTrue(magnet.has_trackers(M1))
        self.assertFalse(magnet.has_trackers(M2))

    def test_detect_regex(self):
        self.assertTrue(magnet._DETECT_RE.search(f"hi {M2}"))
        self.assertIsNone(magnet._DETECT_RE.search("magnet:?dn=x"))

    def test_uppercase_scheme_is_normalized(self):
        self.assertEqual(magnet.parse_magnets(M2.replace("magnet:", "MAGNET:")), [M2])

    def test_v2_only_is_skipped_and_counted(self):
        v2 = "magnet:?xt=urn:btmh:1220" + "ab" * 32
        hybrid = v2 + f"&xt=urn:btih:{H}"
        self.assertEqual(magnet.scan_magnets(f"{v2} {hybrid}"), ([hybrid], 0, 1))

    def test_truncation_is_counted(self):
        links = " ".join(f"magnet:?xt=urn:btih:{i:040x}" for i in range(magnet.MAX_MAGNETS + 3))
        got, left_out, _ = magnet.scan_magnets(links)
        self.assertEqual((len(got), left_out), (magnet.MAX_MAGNETS, 3))

    def test_report_fits_one_message(self):
        lines = ["❌ name\n   " + "x" * 200 for _ in range(20)]
        text = magnet.fit_report(lines)
        self.assertLess(len(text), 4096)
        self.assertIn("more (see", text)
        self.assertEqual(magnet.fit_report(["a", "b"]), "a\nb")


if __name__ == "__main__":
    unittest.main()
