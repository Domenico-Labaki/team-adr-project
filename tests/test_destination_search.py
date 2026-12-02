import unittest
from collections import OrderedDict
from unittest.mock import Mock, patch

import requests

import api_client
from app import app


CATALOG = {
    "error": False,
    "data": [
        {"country": "Japan", "iso2": "JP", "cities": ["Kyōto", "Tokyo", "Osaka"]},
        {"country": "Canada", "iso2": "CA", "cities": ["Toronto", "Ottawa"]},
        {
            "country": "Fixtureland",
            "cities": ["Abcda", "Abcdb", "Abcdc", "Abcdd", "Abcde", "Abcdf"],
        },
    ],
}


def response(payload):
    result = Mock(spec=requests.Response)
    result.json.return_value = payload
    return result


class DestinationSearchTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.now = 100.0
        for name, value in {
            "_catalog": None,
            "_catalog_loaded_at": 0.0,
            "_catalog_retry_at": 0.0,
            "_nearby_cache": OrderedDict(),
            "monotonic": lambda: self.now,
        }.items():
            patcher = patch.object(api_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def suggestions(self, field, q, country=""):
        return self.client.get(
            "/api/destination-suggestions",
            query_string={"field": field, "q": q, "country": country},
        )

    def places(self, lat=33.9, lon=35.5):
        return self.client.get("/api/places", query_string={"lat": lat, "lon": lon})

    def test_matching_and_scoping_reuse_one_catalog(self):
        with patch.object(api_client.requests, "get", return_value=response(CATALOG)) as get:
            self.assertEqual(self.suggestions("country", "Japa").json["suggestions"], ["Japan"])
            self.assertEqual(self.suggestions("country", "Japna").json["correction"], "Japan")
            self.assertIsNone(self.suggestions("country", "Japan").json["correction"])
            self.assertIsNone(self.suggestions("country", "Ja").json["correction"])
            self.assertEqual(self.suggestions("city", "Kytoo", "Japan").json["correction"], "Kyōto")
            self.assertIsNone(self.suggestions("city", "Kyoto", "Japan").json["correction"])
            self.assertEqual(self.suggestions("city", "Kyo", "JP").json["suggestions"], ["Kyōto"])
            for scope in ("", "Canada", "Unknown"):
                self.assertEqual(self.suggestions("city", "Kyo", scope).json["suggestions"], [])
            get.assert_called_once()

    def test_ambiguity_and_prefix_ranking(self):
        with patch.object(api_client.requests, "get", return_value=response(CATALOG)):
            result = self.suggestions("city", "Abcd", "Fixtureland")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json["suggestions"], ["Abcda", "Abcdb", "Abcdc", "Abcdd", "Abcde"])
            self.assertIsNone(result.json["correction"])
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(
                self.suggestions("city", "Abcdb", "Fixtureland").json["suggestions"][0],
                "Abcdb",
            )

    def test_invalid_request_does_not_fetch_catalog(self):
        with patch.object(api_client.requests, "get") as get:
            self.assertEqual(self.suggestions("other", "Japan").status_code, 400)
            self.assertEqual(self.suggestions("city", "x" * 121, "Japan").status_code, 400)
            get.assert_not_called()

    def test_catalog_refresh_and_stale_fallback(self):
        with patch.object(
            api_client.requests, "get",
            side_effect=[response(CATALOG), requests.Timeout(), requests.Timeout()],
        ) as get:
            self.assertEqual(self.suggestions("country", "Japan").status_code, 200)
            self.now += api_client.CATALOG_TTL
            self.assertEqual(self.suggestions("country", "Japan").json["suggestions"], ["Japan"])
            self.assertEqual(self.suggestions("country", "Canada").status_code, 200)
            self.assertEqual(get.call_count, 2)
            self.now += api_client.CATALOG_MAX_AGE - api_client.CATALOG_TTL
            self.assertEqual(self.suggestions("country", "Japan").status_code, 503)
            self.assertEqual(get.call_count, 3)

    def test_catalog_cold_failure_backs_off_then_recovers(self):
        with patch.object(
            api_client.requests, "get",
            side_effect=[response({"data": []}), response(CATALOG)],
        ) as get:
            self.assertEqual(self.suggestions("country", "Japan").status_code, 503)
            self.assertEqual(self.suggestions("country", "Japan").status_code, 503)
            get.assert_called_once()
            self.now += api_client.CATALOG_RETRY_DELAY
            self.assertEqual(self.suggestions("country", "Japan").status_code, 200)
            self.assertEqual(get.call_count, 2)

    def test_nearby_results_are_cached_by_scope_and_expire(self):
        elements = [{
            "type": "way", "id": 42,
            "center": {"lat": 33.9, "lon": 35.5},
            "tags": {"name": "Museum", "tourism": "museum"},
        }]
        with patch.object(
            api_client.requests, "post", return_value=response({"elements": elements}),
        ) as post:
            first = self.places()
            self.assertEqual(first.json["places"][0]["id"], "way/42")
            self.assertEqual(self.places().json, first.json)
            post.assert_called_once()
            self.assertEqual(post.call_args.kwargs["data"]["data"].count("around:1200"), 5)
            self.places(lat=33.9001)
            with patch.object(api_client, "NEARBY_SCOPE", "alternate-scope"):
                self.places()
            self.assertEqual(post.call_count, 3)
            self.now += api_client.NEARBY_TTL
            self.places()
            self.assertEqual(post.call_count, 4)

    def test_nearby_errors_are_retried_but_successful_empty_results_are_cached(self):
        with patch.object(
            api_client.requests, "post",
            side_effect=[
                requests.Timeout(),
                response({"elements": [], "remark": "incomplete"}),
                response({"elements": {}}),
                response({"elements": []}),
            ],
        ) as post:
            for _ in range(3):
                self.assertEqual(self.places().status_code, 502)
            self.assertEqual(self.places().json, {"places": []})
            self.assertEqual(self.places().json, {"places": []})
            self.assertEqual(post.call_count, 4)

    def test_nearby_cache_evicts_least_recently_used_entry(self):
        with (
            patch.object(api_client, "NEARBY_MAX_ENTRIES", 2),
            patch.object(
                api_client.requests, "post",
                return_value=response({"elements": []}),
            ) as post,
        ):
            self.places(lat=33.9)
            self.places(lat=34.0)
            self.places(lat=33.9)
            self.places(lat=34.1)
            self.assertEqual(len(api_client._nearby_cache), 2)
            self.places(lat=34.0)
            self.assertEqual(post.call_count, 4)
