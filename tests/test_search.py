"""Search privacy tests without GTK or a network."""

import unittest
from unittest.mock import Mock

from limegrove.bbc import BBCClient, BBCError, search_reference


class SearchTest(unittest.TestCase):
    def test_links_never_reach_title_search(self):
        transport = Mock()
        client = BBCClient(transport=transport, uhd_selector=None)
        for query in (
            "https",
            "http:",
            "https:/",
            "https://",
            "https://[",
            "https://www.bbc.co.uk/iplayer/episode/m01",
            "//example.invalid/invite",
            "example.invalid/invite?key=synthetic",
            "https://example.invalid/invite?key=synthetic",
            "Open https://example.invalid/share",
            "www.example.invalid",
            "file:///test",
            "mailto:viewer@example.invalid",
        ):
            with self.subTest(query=query):
                with self.assertRaises(BBCError):
                    search_reference(query)
                with self.assertRaises(BBCError):
                    client.search(query)
        transport.get.assert_not_called()

    def test_links_keep_only_bbc_identifiers_and_kind(self):
        for route in ("iplayer/episode", "iplayer/episodes", "programmes"):
            reference = search_reference(f"http://bbc.com/{route}/m0123456/title?q=test#fragment")
            self.assertEqual(reference, f"https://www.bbc.co.uk/{route}/m0123456")
        self.assertEqual(search_reference("sherlock"), "sherlock")
        for title in ("Mr. Robot", "Doctor Who: The Movie", "Tom & Jerry", "Catch-22"):
            self.assertIsNone(search_reference(title))
