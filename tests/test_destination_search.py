import re
import unittest
from collections import OrderedDict
from unittest.mock import Mock, patch

import requests
from itsdangerous import URLSafeTimedSerializer

import api_client
import app as website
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


def response(payload, status=200):
    result = Mock(spec=requests.Response)
    result.status_code = status
    result.json.return_value = payload
    return result


NEARBY_PLACES = {
    "type": "FeatureCollection",
    "features": [{
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [35.5, 33.9]},
        "properties": {
            "place_id": "museum-42",
            "name": "Museum",
            "categories": ["entertainment.museum"],
        },
    }],
}


class DestinationSearchTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.now = 100.0
        self.enterContext(patch.dict("os.environ", {"GEOAPIFY_API_KEY": "fixture-key"}))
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
        with patch.object(
            api_client.requests, "get", return_value=response(NEARBY_PLACES),
        ) as get:
            first = self.places()
            self.assertEqual(first.status_code, 200)
            place = first.json["places"][0]
            self.assertEqual((place["provider"], place["id"]), ("geoapify", "museum-42"))
            self.assertEqual(place["detail_url"], "/place/geoapify/museum-42")
            self.assertEqual((place["lat"], place["lon"]), (33.9, 35.5))
            self.assertEqual(self.places().json, first.json)
            get.assert_called_once()
            params = get.call_args.kwargs["params"]
            self.assertEqual(params["filter"], "circle:35.5,33.9,1200")
            self.assertIn("accommodation.hotel", params["categories"].split(","))
            self.places(lat=33.9001)
            api_client.search_places(33.9, 35.5, interests=("attractions", "food"))
            self.assertEqual(get.call_count, 3)
            params = get.call_args.kwargs["params"]
            self.assertIn("entertainment.museum", params["categories"].split(","))
            self.assertIn("catering.bar", params["categories"].split(","))
            self.assertNotIn("accommodation.hotel", params["categories"].split(","))
            self.assertEqual(params["limit"], 12)
            api_client.search_places(33.9, 35.5, interests=("food", "attractions"))
            self.assertEqual(get.call_count, 3)
            self.now += api_client.NEARBY_TTL
            self.places()
            self.assertEqual(get.call_count, 4)

    def test_browse_result_opens_geoapify_details_using_the_same_id(self):
        detail = {
            "properties": {
                **NEARBY_PLACES["features"][0]["properties"],
                "feature_type": "details", "place_id": "equivalent-museum-id",
                "lat": 33.9, "lon": 35.5, "formatted": "Museum Street, Beirut",
            },
            "geometry": {"type": "Polygon", "coordinates": [[[35.5, 33.9]]]},
        }
        with patch.object(api_client.requests, "get", side_effect=[
            response(NEARBY_PLACES), response({"features": [detail]}),
            response({"features": []}), response({"message": "Invalid Place ID"}, status=400),
        ]) as get:
            place = self.places().json["places"][0]
            page = self.client.get(place["detail_url"])
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"Museum Street, Beirut", page.data)
            self.assertTrue(get.call_args.args[0].endswith("/place-details"))
            self.assertEqual(get.call_args.kwargs["params"]["id"], place["id"])
            self.assertEqual(self.client.get("/place/geoapify/missing").status_code, 404)
            self.assertEqual(self.client.get("/place/geoapify/invalid").status_code, 404)

    def test_advisor_uses_geoapify_candidates_and_signs_their_place_references(self):
        with (
            patch.object(website, "get_current_user", return_value=Mock(id=7, favorites=[])),
            patch.object(api_client, "resolve_destination", return_value={
                "city": "Beirut", "country": "Lebanon", "latitude": 33.9, "longitude": 35.5,
            }),
            patch.object(api_client.requests, "get", return_value=response(NEARBY_PLACES)) as get,
            patch.object(api_client.requests, "post") as post,
            patch.object(api_client, "generate_advisor_suggestion", return_value={
                "days": [{"day": 1, "stops": [{"candidate_ref": "p1"}]}],
            }),
            patch.object(website, "render_advisor", wraps=website.render_advisor) as render,
        ):
            form = self.client.get("/advisor")
            csrf = re.search(rb'name="csrf_token" value="([^"]+)"', form.data)[1].decode()
            preview = self.client.post("/advisor", data={
                "csrf_token": csrf, "city": "Beirut", "country_code": "LB",
                "day_count": "1", "interests": "attractions",
            })
            self.assertEqual(preview.status_code, 200)
            self.assertIn(b'href="/place/geoapify/museum-42"', preview.data)
            self.assertIn("entertainment.museum", get.call_args.kwargs["params"]["categories"])
            post.assert_not_called()
            token = render.call_args.kwargs["preview_token"]
            draft = URLSafeTimedSerializer(app.secret_key, salt=website.ADVISOR_PREVIEW_SALT).loads(token)
            self.assertEqual(draft["stops"], [{
                "provider": "geoapify", "place_id": "museum-42", "day": 1, "position": 1,
            }])

    def test_nearby_errors_are_retried_but_successful_empty_results_are_cached(self):
        invalid_json = response(None)
        invalid_json.json.side_effect = ValueError("Invalid JSON")
        failures = [
            requests.Timeout(),
            invalid_json,
            response({"type": "FeatureCollection"}),
            response({"features": {}}),
            response({"features": [None]}),
            response({"features": [{"properties": {"name": "Broken place"}}]}),
        ]
        with patch.object(
            api_client.requests, "get",
            side_effect=[*failures, response({"features": []})],
        ) as get:
            for _ in failures:
                self.assertEqual(self.places().status_code, 502)
                self.assertFalse(api_client._nearby_cache)
            self.assertEqual(self.places().json, {"places": []})
            self.assertEqual(self.places().json, {"places": []})
            self.assertEqual(get.call_count, len(failures) + 1)

    def test_nearby_cache_evicts_least_recently_used_entry(self):
        with (
            patch.object(api_client, "NEARBY_MAX_ENTRIES", 2),
            patch.object(
                api_client.requests, "get",
                return_value=response({"features": []}),
            ) as get,
        ):
            self.places(lat=33.9)
            self.places(lat=34.0)
            self.places(lat=33.9)
            self.places(lat=34.1)
            self.assertEqual(len(api_client._nearby_cache), 2)
            self.places(lat=34.0)
            self.assertEqual(get.call_count, 4)
