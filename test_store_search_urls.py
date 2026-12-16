from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

from app.collectors.url_utils import build_store_search_url


class StoreSearchUrlTest(TestCase):
    def test_metro_preserves_encoded_search_text(self):
        query = "monitor 27 + base & parlantes"
        url = urlsplit(build_store_search_url("metro", query))

        self.assertEqual(url.scheme, "https")
        self.assertEqual(url.hostname, "www.metro.pe")
        self.assertEqual(url.path, "/api/catalog_system/pub/products/search/")
        self.assertEqual(parse_qs(url.query)["ft"], [query])

    def test_efe_normalizes_whitespace(self):
        url = urlsplit(build_store_search_url("efe", "  laptop   Lenovo  "))

        self.assertEqual(url.hostname, "www.efe.com.pe")
        self.assertEqual(url.path, "/catalogsearch/result/")
        self.assertEqual(parse_qs(url.query)["q"], ["laptop Lenovo"])

    def test_blank_query_and_unknown_store_return_none(self):
        self.assertIsNone(build_store_search_url("metro", "   "))
        self.assertIsNone(build_store_search_url("tienda_desconocida", "laptop"))
