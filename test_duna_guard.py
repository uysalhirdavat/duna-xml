import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from lxml import etree
import requests

# Lokal test ortamında BeautifulSoup kurulu değilse yalnızca bağımlılığı
# taklit et. Ağ ve ürün detay ayrıştırması testlerde açıkça mock'lanır;
# GitHub Actions gerçek bağımlılığı kurarak aynı testleri çalıştırabilir.
try:
    import bs4
except ModuleNotFoundError:
    import types
    bs4 = types.ModuleType("bs4")
    def unavailable(*a, **kw):
        raise RuntimeError("test requires a mocked BeautifulSoup call")
    bs4.BeautifulSoup = unavailable
    sys.modules["bs4"] = bs4

import duna_update as duna


def page(*ids):
    return "PAGE_TYPE='category';" + "".join(
        "PRODUCT_DATA.push(JSON.parse('" + json.dumps({"id": str(i), "quantity": "2"}) + "'))"
        for i in ids
    )


def response(status, body=""):
    r = requests.Response()
    r.status_code = status
    r.url = "https://www.duna.com.tr/all-products"
    r.encoding = "utf-8"
    r._content = body.encode("utf-8")
    return r


def xml_root(records):
    root = etree.Element("root")
    for product_id, code, stock, price in records:
        item = etree.SubElement(root, "item")
        for key, value in [("id", product_id), ("code", code),
                           ("label", "Ürün " + code), ("stock", stock), ("price1", price)]:
            etree.SubElement(item, key).text = value
    return root


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.sleep = patch.object(duna.time, "sleep", lambda _: None)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)
        self.minimum = patch.object(duna, "MIN_CATALOG_PRODUCTS", 3)
        self.minimum.start()
        self.addCleanup(self.minimum.stop)
        duna.HTTP_FAILURE_STREAK = 0
        self.ref = {"1", "2", "3"}

    def test_retry_502_then_success(self):
        with patch.object(duna.session, "get", side_effect=[response(502), response(503), response(200, "ok")]) as get:
            self.assertEqual(duna.guvenli_get(duna.CATALOG_URL).text, "ok")
            self.assertEqual(get.call_count, 3)

    def test_retry_exhaustion(self):
        with patch.object(duna.session, "get", return_value=response(502)) as get:
            with self.assertRaises(requests.HTTPError):
                duna.guvenli_get(duna.CATALOG_URL)
            self.assertEqual(get.call_count, 4)

    def test_catalog_complete_short_last_page(self):
        with patch.object(duna, "sayfa_getir", return_value=page(1, 2)), \
             patch.object(duna, "guvenli_get", side_effect=[response(200, page(3)), response(404)]) as get:
            pages, ids = duna.ana_katalog_tara(self.ref)
            self.assertEqual(ids, self.ref)
            self.assertEqual(len(pages), 2)
            self.assertEqual(get.call_args_list[0].kwargs["params"], {"ps": 2})

    def test_catalog_early_404_rejected(self):
        with patch.object(duna, "sayfa_getir", return_value=page(1, 2)), \
             patch.object(duna, "guvenli_get", side_effect=[response(404), response(404)]):
            with self.assertRaisesRegex(RuntimeError, "katalog eksik"):
                duna.ana_katalog_tara(self.ref)

    def test_catalog_full_final_page_404_confirmed(self):
        reference = {"1", "2", "3", "4"}
        with patch.object(duna, "sayfa_getir", return_value=page(1, 2)), \
             patch.object(duna, "guvenli_get", side_effect=[response(200, page(3, 4)), response(404), response(404)]):
            pages, ids = duna.ana_katalog_tara(reference)
            self.assertEqual(ids, reference)

    def test_catalog_repeated_page_rejected(self):
        with patch.object(duna, "sayfa_getir", return_value=page(1, 2)), \
             patch.object(duna, "guvenli_get", return_value=response(200, page(1, 2))):
            with self.assertRaisesRegex(RuntimeError, "tekrar eden"):
                duna.ana_katalog_tara(self.ref)

    def test_catalog_200_non_catalog_rejected(self):
        with patch.object(duna, "sayfa_getir", return_value=page(1, 2)), \
             patch.object(duna, "guvenli_get", return_value=response(200, "<html>Login</html>")):
            with self.assertRaisesRegex(RuntimeError, "beklenmeyen"):
                duna.ana_katalog_tara(self.ref)

    def test_catalog_short_intermediate_page_rejected(self):
        with patch.object(duna, "sayfa_getir", return_value=page(1, 2)), \
             patch.object(duna, "guvenli_get", side_effect=[response(200, page(3)), response(200, page(4))]):
            with self.assertRaisesRegex(RuntimeError, "tutarsız sayfa"):
                duna.ana_katalog_tara(self.ref)

    def test_catalog_malformed_product_rejected(self):
        broken = page(1, 2) + "PRODUCT_DATA.push(JSON.parse('INVALID'))"
        with patch.object(duna, "sayfa_getir", return_value=broken):
            with self.assertRaisesRegex(RuntimeError, "ayrıştırma hatası"):
                duna.ana_katalog_tara(self.ref)

    def test_baseline_used_if_current_is_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            out = tmp / "duna.xml"
            etree.ElementTree(xml_root([("1", "ABC", "2", "15")])).write(str(out))
            base = tmp / "baseline.json"
            base.write_text(json.dumps({"ids": sorted(self.ref), "product_count": 3}))
            with patch.object(duna, "BASELINE_PATH", base):
                ref, prior = duna.referans_katalogu_oku(out)
                self.assertEqual(ref, self.ref)
                self.assertEqual(prior, {"1"})

    def test_missing_catalog_ids_rejected_even_if_count_same(self):
        with self.assertRaisesRegex(RuntimeError, "sağlam katalogdan"):
            duna.katalog_kayip_kontrolu({"4", "5", "6"}, self.ref)

    def test_preserve_file_if_xml_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "duna.xml"
            out.write_bytes(b"ORIGINAL")
            root = xml_root([("1", "A", "2", "10"), ("2", "B", "2", ""), ("3", "C", "2", "20")])
            with self.assertRaisesRegex(RuntimeError, "bayi fiyatı"):
                duna.xml_atomik_yayinla(root, self.ref, self.ref, out)
            self.assertEqual(out.read_bytes(), b"ORIGINAL")
            self.assertEqual(list(out.parent.glob(".duna-*")), [])

    def test_atomic_valid_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "duna.xml"
            out.write_bytes(b"ORIGINAL")
            root = xml_root([("1", "A", "2", "10"), ("2", "B", "0", ""), ("3", "C", "2", "20")])
            duna.xml_atomik_yayinla(root, self.ref, self.ref, out)
            self.assertEqual(len(etree.parse(str(out)).getroot().findall("item")), 3)
            self.assertEqual(list(out.parent.glob(".duna-*")), [])

    def test_main_source_outage_never_touches_current_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                out = Path("duna.xml")
                out.write_bytes(b"ORIGINAL")
                with patch.object(duna, "referans_katalogu_oku", return_value=(self.ref, {"1"})), \
                     patch.object(duna, "duna_giris_yap"), \
                     patch.object(duna, "ana_katalog_tara", side_effect=requests.HTTPError("502")):
                    with self.assertRaises(requests.HTTPError):
                        duna.main()
                    self.assertEqual(out.read_bytes(), b"ORIGINAL")
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
