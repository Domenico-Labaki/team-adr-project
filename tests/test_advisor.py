import json
import re
import unittest
from collections import OrderedDict
from unittest.mock import Mock, patch

import requests
from flask import template_rendered
from itsdangerous import TimestampSigner, URLSafeTimedSerializer
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError

import api_client
from app import ADVISOR_PREVIEW_SALT, app, db, limiter
from models import Destination, Itinerary, ItineraryCity, ItineraryCountry, ItineraryStop, ItineraryStopLocation, User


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
        self.enterContext(patch.object(api_client, "_trip_cache", OrderedDict()))
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def enable_test_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys = ON").close()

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

    def assert_no_saved_plans(self):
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

    def draft_preview(self):
        return {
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
                    "provider": "geoapify", "place_id": "garden-42",
                    "day": 1, "position": 1,
                },
                {
                    "provider": "geoapify", "place_id": "museum-42",
                    "day": 1, "position": 2,
                },
            ],
        }

    def test_itinerary_list_shows_only_the_owners_trips(self):
        owner, csrf = self.client_for(self.active)
        other, _ = self.client_for(self.second)
        guest, _ = self.client_for()
        serializer = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT)

        self.assertIn("You have no trips yet", owner.get("/itineraries").text)
        saved = owner.post("/itineraries", data={
            "intent": "advisor", "preview_token": serializer.dumps(self.draft_preview()),
            "csrf_token": csrf,
        })
        self.assertEqual(saved.status_code, 303)

        listing = owner.get("/itineraries")
        self.assertEqual(listing.status_code, 200)
        self.assertIn("Beirut, Lebanon", listing.text)
        self.assertIn(f'href="{saved.location}"', listing.text)
        self.assertIn("Draft", listing.text)
        self.assertNotIn("Beirut, Lebanon", other.get("/itineraries").text)
        self.assertEqual(guest.get("/itineraries").location, "/login")

    def test_itinerary_create_rejects_unverified_previews(self):
        owner, csrf = self.client_for(self.active)
        other, other_csrf = self.client_for(self.second)
        guest, guest_csrf = self.client_for()
        serializer = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT)
        payload = self.draft_preview()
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

        self.assert_no_saved_plans()

    def test_advisor_draft_saves_canonical_destination_and_ordered_stops(self):
        owner, csrf = self.client_for(self.active)
        other, _ = self.client_for(self.second)
        preview = self.draft_preview()
        serializer = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT)
        with (
            patch.object(api_client, "resolve_destination") as resolve,
            patch.object(api_client, "search_places") as search,
            patch.object(api_client, "generate_advisor_suggestion") as generate,
        ):
            saved = owner.post("/itineraries", data={
                "intent": "advisor", "preview_token": serializer.dumps(preview),
                "csrf_token": csrf, "city": "Ignored", "user_id": self.second,
            })
            self.assertEqual(saved.status_code, 303)
            detail = owner.get(saved.location)
            self.assertEqual(detail.status_code, 200)
            self.assertIn("Status: Draft", detail.text)
            self.assertLess(detail.text.index("garden-42"), detail.text.index("museum-42"))
            self.assertEqual(other.get(saved.location).status_code, 404)
            resolve.assert_not_called()
            search.assert_not_called()
            generate.assert_not_called()

        with app.app_context():
            itinerary = db.session.execute(db.select(Itinerary)).scalar_one()
            destination = db.session.get(Destination, itinerary.destination_id)
            stops = db.session.scalars(
                db.select(ItineraryStop).filter_by(itinerary_id=itinerary.id)
                .order_by(ItineraryStop.day, ItineraryStop.position)
            ).all()
            self.assertEqual((itinerary.user_id, itinerary.status), (self.active, "draft"))
            self.assertEqual((destination.geoapify_place_id, destination.city), ("geocode-fixture", "Beirut"))
            self.assertEqual(
                [(stop.provider, stop.place_id, stop.day, stop.position) for stop in stops],
                [("geoapify", "garden-42", 1, 1), ("geoapify", "museum-42", 1, 2)],
            )

    def test_owner_can_finalize_and_delete_an_itinerary(self):
        owner, csrf = self.client_for(self.active)
        other, other_csrf = self.client_for(self.second)
        serializer = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT)
        created = owner.post("/itineraries", data={
            "intent": "advisor",
            "preview_token": serializer.dumps(self.draft_preview()),
            "csrf_token": csrf,
        })
        self.assertEqual(created.status_code, 303)
        detail_url = created.location
        action_url = f"{detail_url}/actions"

        finalize = {"action": "finalize"}
        delete = {"action": "delete", "confirm_delete": "yes"}

        self.assertEqual(owner.get(action_url).status_code, 405)
        for form in (finalize, delete):
            with self.subTest(action=form["action"]):
                self.assertEqual(owner.post(action_url, data=form).status_code, 400)
                forbidden = other.post(action_url, data={**form, "csrf_token": other_csrf})
                self.assertEqual(forbidden.status_code, 404)

        unconfirmed = owner.post(action_url, data={
            "action": "delete", "csrf_token": csrf,
        })
        self.assertEqual(unconfirmed.status_code, 400)
        self.assertIn("Confirm that you want to delete", unconfirmed.text)
        self.assertIn("Status: Draft", owner.get(detail_url).text)

        finalized = owner.post(action_url, data={**finalize, "csrf_token": csrf})
        self.assertEqual(finalized.status_code, 303)
        self.assertEqual(finalized.location, detail_url)
        detail = owner.get(detail_url)
        self.assertIn("Status: Finalized", detail.text)
        self.assertIn("garden-42", detail.text)
        self.assertNotIn("Save changes", detail.text)
        self.assertNotIn("Finalize itinerary", detail.text)
        self.assertEqual(
            owner.post(action_url, data={**finalize, "csrf_token": csrf}).status_code,
            409,
        )
        self.assertEqual(
            owner.post(detail_url, data={"title": "Changed", "csrf_token": csrf}).status_code,
            409,
        )

        deleted = owner.post(action_url, data={**delete, "csrf_token": csrf})
        self.assertEqual(deleted.status_code, 303)
        self.assertEqual(deleted.location, "/itineraries")
        self.assertEqual(owner.get(detail_url).status_code, 404)

        with app.app_context():
            self.assertEqual(
                db.session.scalar(db.select(db.func.count()).select_from(Itinerary)), 0,
            )
            self.assertEqual(
                db.session.scalar(db.select(db.func.count()).select_from(ItineraryStop)), 0,
            )
            self.assertEqual(
                db.session.scalar(db.select(db.func.count()).select_from(Destination)), 1,
            )

    def test_manual_draft_reuses_canonical_destination_without_stops(self):
        owner, csrf = self.client_for(self.active)
        destination = self.draft_preview()["destination"]
        with app.app_context():
            existing = Destination(**destination, is_featured=True, description="Featured city")
            db.session.add(existing)
            db.session.commit()

        with patch.object(api_client, "resolve_destination", return_value=destination) as resolve:
            saved = owner.post("/itineraries", data={
                "intent": "manual", "csrf_token": csrf,
                "city": " Beirut ", "country_code": "lb", "region": " Beirut ",
            })
            self.assertEqual(saved.status_code, 303)
            resolve.assert_called_once_with("Beirut", "LB", "Beirut")

        detail = owner.get(saved.location)
        self.assertIn("No stops added yet.", detail.text)
        with app.app_context():
            existing = db.session.execute(db.select(Destination)).scalar_one()
            itinerary = db.session.execute(db.select(Itinerary)).scalar_one()
            self.assertEqual(itinerary.destination_id, existing.id)
            self.assertEqual(itinerary.status, "draft")
            self.assertTrue(existing.is_featured)
            self.assertEqual(existing.description, "Featured city")
            self.assertEqual(db.session.scalar(db.select(db.func.count()).select_from(ItineraryStop)), 0)

    def test_manual_draft_destination_errors_leave_database_unchanged(self):
        owner, csrf = self.client_for(self.active)
        form = {"intent": "manual", "csrf_token": csrf, "city": "Beirut", "country_code": "LB"}
        with patch.object(api_client, "resolve_destination") as resolve:
            invalid = owner.post("/itineraries", data={**form, "country_code": "LEB"})
            self.assertEqual(invalid.status_code, 400)
            resolve.assert_not_called()

            for error, status, message in (
                (api_client.DestinationNotFound, 400, "No matching city"),
                (api_client.DestinationAmbiguous, 400, "More than one city matched"),
                (api_client.AdvisorProviderUnavailable, 503, "Destination lookup is temporarily unavailable"),
            ):
                with self.subTest(error=error):
                    resolve.side_effect = error
                    result = owner.post("/itineraries", data=form)
                    self.assertEqual(result.status_code, status)
                    self.assertIn(message, result.text)
        self.assert_no_saved_plans()

    def test_manual_itinerary_can_find_add_remove_and_finalize_stops(self):
        owner, csrf = self.client_for(self.active)
        other, other_csrf = self.client_for(self.second)
        with (
            patch.object(api_client.requests, "get", side_effect=geoapify_response),
            patch.object(api_client, "get_walking_route", return_value=None) as route,
        ):
            saved = owner.post("/itineraries", data={
                **FORM, "intent": "manual", "csrf_token": csrf,
            })
            self.assertEqual(saved.status_code, 303)
            draft = saved.location
            stops_url = f"{draft}/stops"

            self.assertIn("No stops added yet.", owner.get(draft).text)
            with app.app_context():
                city_id = db.session.scalars(db.select(Destination.id)).one()
            picker = owner.get(f"{draft}/nearby", query_string={"city_id": city_id, "category": "attractions"})
            places = {place["name"]: place["token"] for place in picker.json["places"]}
            self.assertEqual(set(places), {"Museum", "Garden"})

            add = {"action": "add", "place_token": places["Museum"], "day": "1", "csrf_token": csrf}
            self.assertEqual(other.post(stops_url, data={**add, "csrf_token": other_csrf}).status_code, 404)
            self.assertEqual(owner.post(stops_url, data={**add, "csrf_token": "invalid"}).status_code, 400)
            self.assertEqual(owner.post(stops_url, data=add).status_code, 303)
            self.assertEqual(owner.post(stops_url, data=add).status_code, 303)
            self.assertEqual(owner.post(stops_url, data={**add, "place_token": places["Garden"]}).status_code, 303)
            self.assertEqual(owner.get(draft).status_code, 200)
            route.assert_not_called()
            self.assertEqual(owner.get(f"{draft}/days/1/map").status_code, 200)
            route.assert_called_once()

            with app.app_context():
                stops = db.session.scalars(db.select(ItineraryStop).order_by(ItineraryStop.position)).all()
                self.assertEqual([(s.place_id, s.position) for s in stops], [("museum-42", 1), ("garden-42", 2)])
                first_stop_id = stops[0].id
            removed = owner.post(stops_url, data={
                "action": "remove", "stop_id": first_stop_id, "csrf_token": csrf,
            })
            self.assertEqual(removed.status_code, 303)
            with app.app_context():
                remaining = db.session.scalars(db.select(ItineraryStop)).one()
                self.assertEqual((remaining.place_id, remaining.day, remaining.position), ("garden-42", 1, 1))
                remaining_id = str(remaining.id)
            updated = owner.post(draft, data={
                "title": "Beirut", "start_date": "2026-12-06", "end_date": "2026-12-07",
                "stop_id": remaining_id, "day": "2", "position": "1", "csrf_token": csrf,
            })
            self.assertEqual(updated.status_code, 303)
            self.assertEqual(owner.post(stops_url, data={**add, "day": "3"}).status_code, 400)
            finalized = owner.post(f"{draft}/actions", data={"action": "finalize", "csrf_token": csrf})
            self.assertEqual(finalized.status_code, 303)
            self.assertNotIn("Add a stop", owner.get(draft).text)
            self.assertEqual(owner.post(stops_url, data=add).status_code, 409)
            self.assertEqual(owner.post(stops_url, data={
                "action": "remove", "stop_id": remaining_id, "csrf_token": csrf,
            }).status_code, 409)

    def test_planner_keeps_stops_across_cities_and_routes_only_within_one_city(self):
        owner, csrf = self.client_for(self.active)
        other, _ = self.client_for(self.second)
        regions = {"Paris": ("FR", "France", "Île-de-France", 48.85, 2.35),
                   "Lyon": ("FR", "France", "Auvergne-Rhône-Alpes", 45.75, 4.85),
                   "Rome": ("IT", "Italy", "Lazio", 41.90, 12.50)}

        def resolve(city, code):
            country_code, country, region, lat, lon = regions[city]
            self.assertEqual(code, country_code)
            return [{
                "city": city, "country": country, "country_code": code, "region": region,
                "geoapify_place_id": f"geo-{city}", "latitude": lat, "longitude": lon,
            }]

        def places(latitude, longitude, radius, category_filter):
            self.assertEqual(radius, api_client.NEARBY_RADIUS)
            self.assertIn("entertainment.museum", category_filter)
            return [
                {"id": f"{latitude}-{i}", "name": f"Place {i}", "address": "",
                 "lat": latitude + i / 100, "lon": longitude}
                for i in (1, 2)
            ]

        catalog = (
            {"france": "France", "italy": "Italy"},
            {"france": {"paris": "Paris", "lyon": "Lyon"}, "italy": {"rome": "Rome"}},
            {"fr": "france", "it": "italy"},
        )
        with (
            patch.object(api_client, "_get_destination_catalog", return_value=catalog),
            patch.object(api_client, "_destination_matches", side_effect=resolve) as lookup,
            patch.object(api_client, "_fetch_nearby_places", side_effect=places) as nearby,
            patch.object(api_client, "get_walking_route", return_value={"geometry": None}) as walking,
        ):
            start = owner.get("/advisor?manual=1")
            self.assertIn("Which countries will you visit?", start.text)
            self.assertNotIn("Find a city", start.text)
            self.assertNotIn('name="country_code"', start.text)
            self.assertEqual(owner.get("/api/trip/catalog").json["countries"], {"FR": "France", "IT": "Italy"})
            self.assertEqual(owner.get("/api/trip/catalog?country=FR&country=IT").json["cities"],
                             {"FR": ["Lyon", "Paris"], "IT": ["Rome"]})

            created = owner.post("/itineraries", data={
                "intent": "planner", "country": ["FR", "IT"], "csrf_token": csrf,
            })
            self.assertEqual(created.status_code, 303)
            draft = created.location
            editor = owner.get(draft)
            self.assertEqual(editor.status_code, 200)
            self.assertIn("Choose your first city", editor.text)
            self.assertIn("Edit draft", editor.text)
            self.assertNotIn('id="itinerary-map"', editor.text)
            self.assertIn(draft, owner.get("/itineraries").text)
            self.assertEqual(other.get(draft).status_code, 404)
            lookup.assert_not_called()
            self.assertEqual(owner.post(draft, data={
                "title": "Summer trip", "csrf_token": csrf,
            }).status_code, 303)
            self.assertIn("Summer trip", owner.get(draft).text)
            self.assertEqual(owner.post(f"{draft}/actions", data={
                "action": "finalize", "csrf_token": csrf,
            }).status_code, 409)

            tokens = {
                city: owner.get("/api/trip/resolve", query_string={"country": values[0], "city": city})
                .json["choices"][0]["token"]
                for city, values in regions.items()
            }
            owner.get("/api/trip/resolve?country=FR&city=Paris")
            self.assertEqual(lookup.call_count, 3)
            for city in ("Paris", "Lyon", "Rome", "Lyon"):
                added = owner.post(f"{draft}/cities", data={"city_token": tokens[city], "csrf_token": csrf})
                self.assertEqual(added.status_code, 303)
                self.assertIn("city_id=", added.location)
            with app.app_context():
                city_ids = dict(db.session.execute(db.select(Destination.city, Destination.id)).all())
                self.assertEqual(db.session.scalar(db.select(db.func.count()).select_from(ItineraryCity)), 3)
                self.assertEqual(set(db.session.scalars(db.select(ItineraryCountry.code))), {"FR", "IT"})
                itinerary = db.session.scalars(db.select(Itinerary)).one()
                self.assertEqual(itinerary.destination_id, city_ids["Paris"])
                self.assertEqual(itinerary.title, "Summer trip")

            for city, count in (("Paris", 2), ("Lyon", 1), ("Rome", 1)):
                query = {"city_id": city_ids[city]}
                self.assertEqual(other.get(f"{draft}/nearby", query_string=query).status_code, 404)
                response = owner.get(f"{draft}/nearby", query_string=query)
                self.assertEqual(response.status_code, 200)
                owner.get(f"{draft}/nearby", query_string=query)
                for place in response.json["places"][:count]:
                    added = owner.post(f"{draft}/stops", data={
                        "action": "add", "day": "1", "place_token": place["token"], "csrf_token": csrf,
                    })
                    self.assertEqual(added.status_code, 303)
            self.assertEqual(nearby.call_count, 3)
            detail = owner.get(draft)
            for city in regions:
                self.assertIn(f'{city}, {regions[city][1]}', detail.text)
            walking.assert_not_called()
            route = owner.get(f"{draft}/days/1/map")
            self.assertEqual([len(segment["stops"]) for segment in route.json["segments"]], [2, 1, 1])
            owner.get(f"{draft}/days/1/map")
            walking.assert_called_once()

    def test_stop_insert_failure_rolls_back_new_destination_and_draft(self):
        owner, csrf = self.client_for(self.active)
        serializer = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT)

        def fail_stop_insert(mapper, connection, stop):
            raise IntegrityError(None, None, Exception("fixture stop insert failure"))

        event.listen(ItineraryStop, "before_insert", fail_stop_insert)
        self.addCleanup(event.remove, ItineraryStop, "before_insert", fail_stop_insert)
        result = owner.post("/itineraries", data={
            "intent": "advisor", "csrf_token": csrf,
            "preview_token": serializer.dumps(self.draft_preview()),
        })
        self.assertEqual(result.status_code, 500)
        self.assert_no_saved_plans()

    def test_owner_can_swap_stops_and_rejected_edits_preserve_the_draft(self):
        owner, csrf = self.client_for(self.active)
        other, other_csrf = self.client_for(self.second)
        serializer = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT)
        preview = self.draft_preview()
        created = owner.post("/itineraries", data={
            "intent": "advisor", "preview_token": serializer.dumps(preview),
            "csrf_token": csrf,
        })
        self.assertEqual(created.status_code, 303)
        detail_url = created.location

        other_draft = other.post("/itineraries", data={
            "intent": "advisor",
            "preview_token": serializer.dumps({**preview, "user_id": self.second}),
            "csrf_token": other_csrf,
        })
        self.assertEqual(other_draft.status_code, 303)

        with app.app_context():
            draft_id = db.session.execute(
                db.select(Itinerary.id).filter_by(user_id=self.active)
            ).scalar_one()
            stop_ids = [
                str(stop_id) for stop_id in db.session.scalars(
                    db.select(ItineraryStop.id)
                    .filter_by(itinerary_id=draft_id)
                    .order_by(ItineraryStop.position)
                )
            ]
            foreign_stop_id = db.session.scalar(
                db.select(ItineraryStop.id)
                .join(Itinerary, Itinerary.id == ItineraryStop.itinerary_id)
                .where(Itinerary.user_id == self.second)
                .order_by(ItineraryStop.id)
            )

        edit = {
            "csrf_token": csrf,
            "title": "Weekend in Beirut",
            "notes": "Start at the museum.",
            "start_date": "2026-12-05",
            "end_date": "2026-12-06",
            "stop_id": stop_ids,
            "day": ["1", "1"],
            "position": ["2", "1"],
        }
        self.assertEqual(
            other.post(detail_url, data={**edit, "csrf_token": other_csrf}).status_code,
            404,
        )
        self.assertEqual(owner.post(detail_url, data={**edit, "csrf_token": ""}).status_code, 400)

        saved = owner.post(detail_url, data=edit)
        self.assertEqual(saved.status_code, 303)
        detail = owner.get(saved.location)
        self.assertIn("Weekend in Beirut", detail.text)
        self.assertIn("Status: Draft", detail.text)

        for changes in (
            {"end_date": "2026-12-04"},
            {"day": ["1", "3"]},
            {"position": ["1", "1"]},
            {"stop_id": [stop_ids[0], str(foreign_stop_id)]},
            {"status": "finalized"},
        ):
            with self.subTest(changes=changes):
                rejected = owner.post(detail_url, data={
                    **edit, "title": "Should not be saved", **changes,
                })
                self.assertEqual(rejected.status_code, 400)

        with app.app_context():
            draft = db.session.get(Itinerary, draft_id)
            stops = db.session.scalars(
                db.select(ItineraryStop)
                .filter_by(itinerary_id=draft_id)
                .order_by(ItineraryStop.position)
            ).all()
            self.assertEqual(draft.title, "Weekend in Beirut")
            self.assertEqual(draft.notes, "Start at the museum.")
            self.assertEqual(draft.start_date.isoformat(), "2026-12-05")
            self.assertEqual(draft.end_date.isoformat(), "2026-12-06")
            self.assertEqual(draft.status, "draft")
            self.assertEqual([str(stop.id) for stop in stops], stop_ids[::-1])
            self.assertEqual(
                [(stop.place_id, stop.day, stop.position) for stop in stops],
                [("museum-42", 1, 1), ("garden-42", 1, 2)],
            )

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
        self.assert_no_saved_plans()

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

    def test_advisor_message_fills_filters_and_saves_stops_across_cities(self):
        owner, csrf = self.client_for(self.active)
        traveler_message = "Two days for museums in Paris and Rome"
        catalog = {"FR": "France", "IT": "Italy"}
        proposed_filters = {
            "cities": [{"country": "FR", "city": "Paris"}, {"country": "IT", "city": "Rome"}],
            "day_count": 2, "interests": ["attractions"],
            "reply": "This model string must never be displayed.",
        }
        model_filters = response({"candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"text": json.dumps(proposed_filters)}]},
        }]})

        def resolve(name, code):
            return [{
                "geoapify_place_id": name, "city": name, "country": catalog[code], "country_code": code,
                "latitude": 48.85 if code == "FR" else 41.9, "longitude": 2.35 if code == "FR" else 12.5,
            }]

        def places(lat, lon, *, interests):
            return [{
                "provider": "geoapify", "id": f"museum-{lat}", "name": "Museum", "type": "Attraction",
                "lat": lat, "lon": lon,
            }]

        with (
            patch.object(api_client, "trip_catalog", return_value=catalog),
            patch.object(api_client, "trip_city_choices", side_effect=resolve),
            patch.object(api_client, "search_places", side_effect=places),
            patch.object(api_client.requests, "post", side_effect=[model_filters, generated([
                {"day": 1, "stops": [{"candidate_ref": "p1"}]},
                {"day": 2, "stops": [{"candidate_ref": "p2"}]},
            ])]) as post,
        ):
            result = owner.post("/advisor", data={
                "mode": "filters", "csrf_token": csrf, "traveler_message": traveler_message,
                "traveler_history": json.dumps(["I like quiet mornings"]),
            })
            self.assertEqual(result.status_code, 200)
            self.assertIn(traveler_message, result.text)
            self.assertIn("Suggested itinerary for Paris, Rome", result.text)
            self.assertIn("Paris · Attraction", result.text)
            self.assertNotIn(proposed_filters["reply"], result.text)
            self.assertIn('"countries": ["FR", "IT"]', result.text)
            self.assertIn('placeholder="Any" value="2"', result.text)
            self.assertNotIn('name="region"', result.text)
            parse, plan = [
                json.loads(call.kwargs["json"]["contents"][0]["parts"][0]["text"])
                for call in post.call_args_list
            ]
            self.assertEqual(parse["earlier_messages"], ["I like quiet mornings"])
            self.assertEqual(plan["travel_preferences"], ["I like quiet mornings", traveler_message])
            self.assertEqual([item["destination"] for item in plan["candidates"]], ["Paris", "Rome"])

        self.assert_no_saved_plans()
        token = re.search(r'name="preview_token" value="([^"]+)"', result.text)[1]
        saved = owner.post("/itineraries", data={
            "intent": "advisor", "preview_token": token, "csrf_token": csrf,
        })
        self.assertEqual(saved.status_code, 303)
        with app.app_context():
            self.assertEqual(set(db.session.scalars(db.select(ItineraryCountry.code))), {"FR", "IT"})
            self.assertEqual(db.session.scalar(db.select(db.func.count()).select_from(ItineraryCity)), 2)
            locations = db.session.scalars(db.select(ItineraryStopLocation).order_by(ItineraryStopLocation.stop_id)).all()
            self.assertEqual([db.session.get(Destination, location.destination_id).city for location in locations],
                             ["Paris", "Rome"])

    def test_advisor_can_send_filters_only_with_optional_days_and_interests(self):
        owner, csrf = self.client_for(self.active)
        destination = self.draft_preview()["destination"]
        places = [{"provider": "geoapify", "id": "museum-42", "name": "Museum",
                   "type": "Attraction", "lat": 33.89, "lon": 35.5}]
        form = {"mode": "filters", "csrf_token": csrf, "countries": "LB",
                "cities": json.dumps(["LB", "Beirut"])}
        with (
            patch.object(api_client, "trip_catalog", return_value={"LB": "Lebanon"}),
            patch.object(api_client, "trip_city_choices", return_value=[destination]),
            patch.object(api_client, "search_places", return_value=places),
            patch.object(api_client, "interpret_advisor_filters") as interpret,
            patch.object(api_client, "generate_advisor_suggestion", return_value={
                "days": [{"day": 1, "stops": [{"candidate_ref": "p1"}]}],
            }) as generate,
        ):
            result = owner.post("/advisor", data=form)
            self.assertEqual(result.status_code, 200)
            self.assertIn("Suggested itinerary for Beirut", result.text)
            interpret.assert_not_called()
            self.assertEqual(generate.call_args.args[1:3], (1, []))
            mismatch = owner.post("/advisor", data={**form, "countries": "FR"})
            self.assertEqual(mismatch.status_code, 400)
            generate.assert_called_once()

    def test_advisor_skips_an_unmatched_city_and_previews_remaining_stops(self):
        owner, csrf = self.client_for(self.active)
        beirut = self.draft_preview()["destination"]
        places = [
            {"provider": "geoapify", "id": place_id, "name": name,
             "type": "Attraction", "lat": 33.89, "lon": 35.5}
            for place_id, name in (("museum-42", "Museum"), ("garden-42", "Garden"))
        ]

        def resolve(name, _code):
            if name == "Unmatched":
                raise api_client.DestinationNotFound
            return [beirut]

        def generate(_destination, days, _interests, candidates, **_options):
            return {"days": [
                {"day": day, "stops": [{"candidate_ref": ref}]}
                for day, ref in enumerate(list(candidates)[:days], start=1)
            ]}

        form = {
            "mode": "filters", "csrf_token": csrf, "countries": ["IT", "LB"], "day_count": "2",
            "cities": [json.dumps(["IT", "Unmatched"]), json.dumps(["LB", "Beirut"])],
        }
        with (
            patch.object(api_client, "trip_catalog", return_value={"IT": "Italy", "LB": "Lebanon"}),
            patch.object(api_client, "trip_city_choices", side_effect=resolve),
            patch.object(api_client, "destination_suggestions", return_value=([], None)),
            patch.object(api_client, "search_places", side_effect=[places, places[:1]]),
            patch.object(api_client, "generate_advisor_suggestion", side_effect=generate),
        ):
            full = owner.post("/advisor", data=form)
            partial = owner.post("/advisor", data=form)

        self.assertEqual(full.status_code, 200)
        self.assertIn("Couldn’t find Unmatched, Italy.", full.text)
        self.assertIn("Suggested itinerary for Beirut", full.text)
        self.assertIn("<h3>Day 2</h3>", full.text)
        self.assertEqual(partial.status_code, 200)
        self.assertIn("The preview covers 1 of the requested days", partial.text)
        self.assertIn("Suggested itinerary for Beirut", partial.text)
        self.assertNotIn("<h3>Day 2</h3>", partial.text)
        token = re.search(r'name="preview_token" value="([^"]+)"', partial.text)[1]
        with app.app_context():
            saved_plan = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT).loads(token)
            self.assertEqual(saved_plan["countries"], {"LB": "Lebanon"})
            self.assertEqual([stop["place_id"] for stop in saved_plan["stops"]], ["museum-42"])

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
