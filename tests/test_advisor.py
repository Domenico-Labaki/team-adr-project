import json
import re
import unittest
from collections import OrderedDict
from unittest.mock import Mock, patch

import requests
from flask import template_rendered
from itsdangerous import TimestampSigner, URLSafeTimedSerializer
from sqlalchemy import create_engine

import api_client
from app import ADVISOR_PREVIEW_SALT, app, db, limiter
from models import Destination, Itinerary, ItineraryStop, User


GEOCODE_RESULT = {
    "city": "Beirut", "country": "Lebanon", "country_code": "lb",
    "place_id": "geocode-fixture", "lat": 33.8938, "lon": 35.5018,
    "state": "Beirut", "timezone": {"name": "Asia/Beirut"},
}
FORM = {"city": "Beirut", "country_code": "LB", "day_count": "1"}
CONFIG = {
    "GEOAPIFY_API_KEY": "geoapify-fixture-key",
    "GEMINI_API_KEY": "gemini-fixture-key",
    "GEMINI_MODEL": "fixture-model",
}


def response(payload, status=200):
    result = Mock(spec=requests.Response, status_code=status)
    result.json.return_value = payload
    if status >= 400:
        result.raise_for_status.side_effect = requests.HTTPError(response=result)
    return result


def feature(place_id, name, category, *, detail=False):
    properties = {"place_id": place_id, "name": name, "categories": [category]}
    if detail:
        properties["feature_type"] = "details"
    return {
        "properties": properties,
        "geometry": {"type": "Point", "coordinates": [35.5, 33.89]},
    }


PLACES = [
    feature("museum-42", "Museum", "entertainment.museum"),
    feature("garden-42", "Garden", "leisure.park.garden"),
]


def geoapify_response(url, **kwargs):
    if url.endswith("/geocode/search"):
        return response({"results": [GEOCODE_RESULT]})
    if url.endswith("/places"):
        return response({"features": PLACES})
    if url.endswith("/place-details"):
        return response({"features": [
            feature(kwargs["params"]["id"], "Garden", "leisure.park.garden", detail=True),
        ]})
    raise AssertionError(f"Unexpected provider URL: {url}")


def generated(days):
    return response({"candidates": [{
        "finishReason": "STOP",
        "content": {"parts": [{"text": json.dumps({"days": days})}]},
    }]})


class AdvisorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", CONFIG))
        self.enterContext(patch.object(api_client, "_nearby_cache", OrderedDict()))
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)

        # Keep this test database separate even when DATABASE_URL is configured.
        with app.app_context():
            self.enterContext(patch.dict(db.engines, {None: engine}))
            db.create_all()
            users = [
                User(normalized_email="advisor-one@example.test", password_hash="fixture"),
                User(normalized_email="advisor-off@example.test", password_hash="fixture", is_active=False),
                User(normalized_email="advisor-two@example.test", password_hash="fixture"),
            ]
            db.session.add_all(users)
            db.session.commit()
            self.active, self.inactive, self.second = (user.id for user in users)
        limiter.reset()

    def tearDown(self):
        with app.app_context():
            for model in (Destination, Itinerary, ItineraryStop):
                count = db.session.scalar(db.select(db.func.count()).select_from(model))
                self.assertEqual(count, 0)

    def client_for(self, user_id=None):
        client = app.test_client()
        if user_id is not None:
            with client.session_transaction() as session:
                session["user_id"] = user_id
        html = client.get("/login").get_data(as_text=True)
        return client, re.search(r'name="csrf_token" value="([^"]+)"', html)[1]

    def submit(self, client, csrf, **values):
        return client.post("/advisor", data={**FORM, **values, "csrf_token": csrf})

    def test_itinerary_create_verifies_the_signed_preview(self):
        owner, csrf = self.client_for(self.active)
        other, other_csrf = self.client_for(self.second)
        guest, guest_csrf = self.client_for()

        serializer = URLSafeTimedSerializer(
            app.secret_key, salt=ADVISOR_PREVIEW_SALT
        )
        payload = {
            "user_id": self.active,
            "destination": {
                "geoapify_place_id": "geocode-fixture",
                "city": "Beirut",
                "country": "Lebanon",
                "country_code": "LB",
                "latitude": 33.8938,
                "longitude": 35.5018,
            },
            "stops": [
                {
                    "provider": "geoapify",
                    "place_id": "museum-42",
                    "day": 1,
                    "position": 1,
                }
            ],
        }
        token = serializer.dumps(payload)
        with patch.object(TimestampSigner, "get_timestamp", return_value=1):
            expired = serializer.dumps(payload)

        malformed = serializer.dumps({**payload, "stops": []})
        form = {"intent": "advisor", "preview_token": token}

        self.assertEqual(owner.post("/itineraries", data=form).status_code, 400)
        self.assertEqual(
            guest.post("/itineraries", data={**form, "csrf_token": guest_csrf}).location,
            "/login",
        )
        self.assertEqual(
            other.post("/itineraries", data={**form, "csrf_token": other_csrf}).status_code,
            403,
        )

        for case, invalid in (
            ("missing", ""),
            ("tampered", token + "x"),
            ("expired", expired),
            ("malformed", malformed),
        ):
            with self.subTest(case=case):
                result = owner.post("/itineraries", data={
                    **form,
                    "preview_token": invalid,
                    "csrf_token": csrf,
                })
                self.assertEqual(result.status_code, 400)

        accepted = owner.post("/itineraries", data={**form, "csrf_token": csrf})
        self.assertEqual(accepted.status_code, 501)

    def test_access_csrf_and_validation_run_before_provider_calls(self):
        with patch.object(api_client.requests, "get") as get, patch.object(api_client.requests, "post") as post:
            for user in (None, self.inactive):
                client, token = self.client_for(user)
                self.assertEqual(client.get("/advisor").location, "/login")
                self.assertEqual(self.submit(client, token).location, "/login")

            client, token = self.client_for(self.active)
            self.assertEqual(client.get("/advisor").status_code, 200)
            self.assertEqual(client.post("/advisor", data=FORM).status_code, 400)
            self.assertEqual(self.submit(client, "invalid").status_code, 400)
            self.assertEqual(self.submit(client, token, day_count="6").status_code, 400)
            self.assertEqual(self.submit(client, token, interests="unknown").status_code, 400)
            get.assert_not_called()
            post.assert_not_called()

    def test_preview_reuses_geoapify_ids_and_limits_gemini_data(self):
        client, csrf = self.client_for(self.active)
        contexts = []

        def capture(sender, template, context, **kwargs):
            contexts.append(context)

        with (
            template_rendered.connected_to(capture, app),
            patch.object(api_client.requests, "get", side_effect=geoapify_response) as get,
            patch.object(api_client.requests, "post", return_value=generated([
                {"day": 1, "stops": [{"candidate_ref": "p2"}, {"candidate_ref": "p1"}]},
            ])) as post,
        ):
            result = self.submit(client, csrf, interests="attractions")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["Cache-Control"], "private, no-store")
            self.assertIn("Suggested itinerary for Beirut", result.get_data(as_text=True))
            geocoding, nearby = get.call_args_list
            self.assertEqual(geocoding.kwargs["params"]["filter"], "countrycode:lb")
            self.assertEqual(nearby.kwargs["params"]["limit"], api_client.NEARBY_LIMIT)
            self.assertNotIn("catering", nearby.kwargs["params"]["categories"])
            post.assert_called_once()
            request = post.call_args.kwargs
            self.assertEqual(request["headers"]["x-goog-api-key"], CONFIG["GEMINI_API_KEY"])
            raw_input = request["json"]["contents"][0]["parts"][0]["text"]
            payload = json.loads(raw_input)
            self.assertEqual(set(payload), {"city", "country", "day_count", "interests", "candidates"})
            self.assertEqual([place["candidate_ref"] for place in payload["candidates"]], ["p1", "p2"])
            self.assertNotRegex(raw_input, r"fixture-key|@example\.test|user_id|garden-42")

            token = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT).loads(
                contexts[-1]["preview_token"], max_age=900,
            )
            self.assertEqual(token["user_id"], self.active)
            self.assertEqual(token["destination"]["geoapify_place_id"], "geocode-fixture")
            self.assertEqual(token["stops"], [
                {"provider": "geoapify", "place_id": "garden-42", "day": 1, "position": 1},
                {"provider": "geoapify", "place_id": "museum-42", "day": 1, "position": 2},
            ])
            detail = client.get("/place/geoapify/garden-42")
            self.assertEqual(detail.status_code, 200)
            self.assertIn("Garden", detail.get_data(as_text=True))
            self.assertEqual(get.call_args.kwargs["params"]["id"], "garden-42")

    def test_geoapify_resolution_handles_wrong_country_ambiguity_and_invalid_data(self):
        foreign = {**GEOCODE_RESULT, "country_code": "us", "place_id": "foreign"}
        another = {**GEOCODE_RESULT, "state": "North", "state_code": "N", "place_id": "north"}
        with patch.object(api_client.requests, "get", return_value=response({
            "results": [foreign, GEOCODE_RESULT, GEOCODE_RESULT, another],
        })):
            with self.assertRaises(api_client.DestinationAmbiguous):
                api_client.resolve_destination("Beirut", "LB")
            self.assertEqual(api_client.resolve_destination("Beirut", "LB", "N")["geoapify_place_id"], "north")

        with patch.object(api_client.requests, "get", return_value=response({"results": [foreign]})):
            with self.assertRaises(api_client.DestinationNotFound):
                api_client.resolve_destination("Beirut", "LB")

        for payload in ([], {"results": {}}, {"results": [{**GEOCODE_RESULT, "lat": 95}]}):
            with self.subTest(payload=payload), patch.object(api_client.requests, "get", return_value=response(payload)):
                with self.assertRaises(api_client.AdvisorProviderUnavailable):
                    api_client.resolve_destination("Beirut", "LB")

    def test_invalid_model_outputs_offer_manual_planning(self):
        client, token = self.client_for(self.active)
        invalid = [
            generated([{"day": 1, "stops": [{"candidate_ref": "p9"}]}]),
            generated([{"day": 1, "stops": [{"candidate_ref": "p1"}, {"candidate_ref": "p1"}]}]),
            generated([{"day": 2, "stops": [{"candidate_ref": "p1"}]}]),
            generated([]),
            response({"candidates": [{"finishReason": "SAFETY"}]}),
        ]
        with patch.object(api_client.requests, "get", side_effect=geoapify_response):
            for item in invalid:
                with patch.object(api_client.requests, "post", return_value=item):
                    result = self.submit(client, token)
                self.assertEqual(result.status_code, 502)
                self.assertIn("Plan manually", result.get_data(as_text=True))

    def test_missing_candidates_geoapify_errors_and_gemini_limits(self):
        client, token = self.client_for(self.active)
        with patch.object(api_client.requests, "post") as post:
            with patch.object(api_client.requests, "get", side_effect=[
                response({"results": [GEOCODE_RESULT]}), response({"features": []}),
            ]):
                result = self.submit(client, token)
            self.assertEqual(result.status_code, 200)
            self.assertIn("enough nearby places", result.get_data(as_text=True))
            with patch.object(api_client.requests, "get", side_effect=[
                response({"results": [GEOCODE_RESULT]}), requests.Timeout(),
            ]):
                self.assertEqual(self.submit(client, token, interests="food").status_code, 503)
            post.assert_not_called()

        with patch.object(api_client.requests, "get", side_effect=geoapify_response), patch.object(
            api_client.requests, "post", return_value=response({}, status=429),
        ):
            self.assertEqual(self.submit(client, token, interests="attractions").status_code, 503)
        manual = client.get("/advisor?manual=1&city=Beirut&country_code=LB")
        self.assertEqual(manual.status_code, 200)
        self.assertIn("Start a manual itinerary", manual.get_data(as_text=True))

    def test_advisor_throttles_before_calling_providers_and_is_per_user(self):
        client, token = self.client_for(self.active)
        other, other_token = self.client_for(self.second)
        with patch.object(api_client.requests, "get", side_effect=requests.Timeout()) as get:
            for _ in range(5):
                self.assertEqual(self.submit(client, token).status_code, 503)
            throttle = self.submit(client, token)
            self.assertEqual(throttle.status_code, 429)
            self.assertIn("Retry-After", throttle.headers)
            self.assertEqual(get.call_count, 5)
            self.assertEqual(self.submit(other, other_token).status_code, 503)
            self.assertEqual(get.call_count, 6)
