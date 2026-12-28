"""Check resource generation against the same normalized paths used by clients."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from api_tools import operations
from build import SCRATCH
from openapi import describe
from resources import contract, guard_routes


class RouteContract(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name)
        # Feed the exact --routes format through the real OpenAPI normalizer.
        listing = patch("openapi.subprocess.run")
        self.routes = listing.start().return_value
        self.addCleanup(listing.stop)

    def guard(self, listing):
        self.routes.stdout = listing
        with patch("resources.compile_app"):
            guard_routes(self.app, "books", contract("books"))

    def test_wildcards_can_shadow_collection_and_item_operations(self):
        for route in ("GET\t/{*rest}", "POST\t/{*rest}", "PATCH\t/api/{*rest}",
                      "DELETE\t/{area}/{*rest}", "GET\t/api/books/{*rest}"):
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, "conflicts with existing route"):
                self.guard(route)

    def test_wildcards_keep_their_own_method_and_need_a_nonempty_tail(self):
        self.guard("OPTIONS\t/api/{*rest}\nPATCH\t/api/{rest}\nPOST\t/api/books/{*item}\n"
                   "GET\t/assets/{*path}\nDELETE\t/api/books/{id}/{*rest}")

    def test_parameters_must_occupy_whole_segments(self):
        for path in ("/files/v{id}/{*tail}", "/files/{id}v", "/files/{a}{b}", "/files/{id}-{size}",
                     "/files/{*tail}/more", "/files/{id}/{*id}"):
            self.routes.stdout = "GET\t" + path
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Invalid route path"):
                describe(self.app, "server")

    def test_client_restores_only_the_terminal_wildcard(self):
        path = "/{area}/{id}/{*tail}"
        self.routes.stdout = "GET\t" + path
        doc = describe(self.app, "server")
        operation = doc["paths"]["/{area}/{id}/{tail}"]["get"]
        self.assertEqual([p["name"] for p in operation["parameters"]], ["area", "id", "tail"])
        self.assertIn(path, [row["path"] for row in operations(doc, client=True)])
