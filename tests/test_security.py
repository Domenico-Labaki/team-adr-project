import json
import os
import re
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import UUID, uuid4

import requests
from itsdangerous import TimestampSigner
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.schema import CreateSchema, DropSchema
from werkzeug.security import generate_password_hash

import api_client
from app import app, db, fetch_unsplash_photo, limiter, request_logger
from models import AuditLog, Destination, Favorite, Itinerary, User


PASSWORD = "fixture-password-24"
EMAIL = "traveler@example.test"
PLACE_ID = "fixture-museum"


def fixture_engine(test):
    postgres_url = os.environ.get("SCRUM24_TEST_POSTGRES_URL")
    if postgres_url:
        url = make_url(postgres_url)
        if url.get_backend_name() != "postgresql":
            raise ValueError("SCRUM24_TEST_POSTGRES_URL must be a PostgreSQL URL.")
        admin = create_engine(url)
        test.addCleanup(admin.dispose)
        schema = f"scrum24_{uuid4().hex}"
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))

        def remove_schema():
            with admin.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))

        test.addCleanup(remove_schema)
        return create_engine(url, connect_args={"options": f"-csearch_path={schema}"})

    directory = test.enterContext(TemporaryDirectory())
    # A file lets concurrent requests use separate connections to the same database.
    engine = create_engine(URL.create("sqlite", database=str(Path(directory) / "test.sqlite3")))

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys = ON").close()

    return engine


class SecurityTests(unittest.TestCase):
    def setUp(self):
        engine = fixture_engine(self)
        self.addCleanup(engine.dispose)
        self.enterContext(patch.dict(app.config, {
            "SESSION_COOKIE_SECURE": False,
            "ALLOWED_PROVIDERS": {"geoapify"},
        }))
        limiter.reset()
        self.addCleanup(limiter.reset)

        with app.app_context():
            self.enterContext(patch.dict(db.engines, {None: engine}))
            db.create_all()
            password_hash = generate_password_hash(PASSWORD, method="pbkdf2:sha256:1000")
            traveler = User(normalized_email=EMAIL, password_hash=password_hash)
            other = User(normalized_email="other@example.test", password_hash=password_hash)
            admin = User(normalized_email="admin@example.test", password_hash=password_hash, role="admin")
            destination = Destination(
                geoapify_place_id="city-fixture", country_code="LB", country="Lebanon",
                city="Beirut", latitude=33.9, longitude=35.5,
            )
            db.session.add_all([traveler, other, admin, destination])
            db.session.flush()
            self.traveler_id, self.other_id, self.admin_id = traveler.id, other.id, admin.id
            self.destination_id = destination.id
            db.session.commit()

    @staticmethod
    def csrf(client):
        page = client.get("/login")
        match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
        if match is None:
            raise AssertionError("Login form did not render a CSRF token.")
        return match[1]

    def client_for(self, user_id):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
        return client, self.csrf(client)

    def sign_in(self, client):
        return client.post("/login", data={
            "email": EMAIL, "password": PASSWORD, "csrf_token": self.csrf(client),
        })

    def test_login_session_is_permanent_expires_and_does_not_refresh(self):
        client = app.test_client()
        issued_at = int(time.time())
        with patch.object(TimestampSigner, "get_timestamp", return_value=issued_at):
            signed_in = self.sign_in(client)
            self.assertEqual(signed_in.status_code, 302)
            self.assertEqual(client.get(signed_in.location).status_code, 200)
            cookie = client.get_cookie(app.config["SESSION_COOKIE_NAME"])
            self.assertIsNotNone(cookie)
            self.assertIsNotNone(cookie.expires)
            self.assertAlmostEqual(cookie.expires.timestamp() - issued_at, 1800, delta=5)
            with client.session_transaction() as session:
                self.assertTrue(session.permanent)
                self.assertEqual(session["user_id"], self.traveler_id)

        with patch.object(TimestampSigner, "get_timestamp", return_value=issued_at + 1799):
            protected = client.get("/favorites")
            self.assertEqual(protected.status_code, 200)
            self.assertNotIn("Set-Cookie", protected.headers)

        with patch.object(TimestampSigner, "get_timestamp", return_value=issued_at + 1801):
            expired = client.get("/favorites")
            self.assertEqual(expired.status_code, 302)
            self.assertEqual(expired.location, "/login")

    def test_admin_deactivation_revokes_access_and_prevents_login(self):
        traveler = app.test_client()
        self.assertEqual(self.sign_in(traveler).status_code, 302)
        self.assertEqual(traveler.get("/favorites").status_code, 200)
        admin, csrf = self.client_for(self.admin_id)
        changed = admin.post(f"/admin/users/{self.traveler_id}/status", data={
            "status": "inactive", "csrf_token": csrf,
        })
        self.assertEqual(changed.status_code, 302)
        self.assertEqual(traveler.get("/favorites").location, "/login")
        with traveler.session_transaction() as session:
            self.assertNotIn("user_id", session)
        self.assertIn("Incorrect email or password.", self.sign_in(app.test_client()).text)

    def test_login_throttles_the_sixth_post_and_reports_retry_after(self):
        client = app.test_client()
        form = {"email": EMAIL, "password": "wrong-password", "csrf_token": self.csrf(client)}
        for _ in range(5):
            response = client.post("/login", data=form)
            self.assertEqual(response.status_code, 200)
            self.assertIn("Incorrect email or password.", response.text)
        blocked = client.post("/login", data={**form, "password": PASSWORD})
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["Retry-After"]), 0)
        self.assertIn("Too many requests", blocked.text)
        self.assertEqual(client.get("/favorites").location, "/login")

    def test_invalid_csrf_and_unauthorized_requests_leave_data_unchanged(self):
        admin, _ = self.client_for(self.admin_id)
        traveler, traveler_csrf = self.client_for(self.traveler_id)
        guest = app.test_client()
        guest_csrf = self.csrf(guest)
        user_url = f"/admin/users/{self.traveler_id}/status"
        destination_url = "/admin/destinations/feature"
        user_form = {"status": "inactive"}
        destination_form = {"city": "Beirut", "country": "Lebanon", "action": "feature"}
        favorite_form = {"provider": "geoapify", "place_id": PLACE_ID}

        with patch.object(api_client, "validate_favorite_reference") as lookup:
            for client, url, form in (
                (admin, user_url, user_form),
                (admin, destination_url, destination_form),
                (traveler, "/favorites/add", favorite_form),
            ):
                for csrf_fields in ({}, {"csrf_token": "invalid-token"}):
                    with self.subTest(url=url, csrf_fields=csrf_fields):
                        response = client.post(url, data={**form, **csrf_fields})
                        self.assertEqual(response.status_code, 400)
                        self.assertIn("Invalid request", response.text)
            self.assertEqual(guest.post(user_url, data={**user_form, "csrf_token": guest_csrf}).location, "/login")
            forbidden = traveler.post(user_url, data={**user_form, "csrf_token": traveler_csrf})
            self.assertEqual(forbidden.status_code, 403)
            self.assertIn("Access denied", forbidden.text)
            lookup.assert_not_called()

        with app.app_context():
            self.assertTrue(db.session.get(User, self.traveler_id).is_active)
            destination = db.session.get(Destination, self.destination_id)
            self.assertIsNone(destination.description)
            self.assertFalse(destination.is_featured)
            self.assertIsNone(db.session.scalar(db.select(AuditLog.id)))
            self.assertIsNone(db.session.scalar(db.select(Favorite.id)))

    def test_concurrent_favorites_deduplicate_per_owner(self):
        first = self.client_for(self.traveler_id)
        second = self.client_for(self.traveler_id)
        other, other_csrf = self.client_for(self.other_id)
        form = {"provider": "geoapify", "place_id": PLACE_ID}
        both_requests_at_provider = Barrier(2, timeout=10)

        def lookup(provider, place_id):
            both_requests_at_provider.wait()
            return provider, place_id

        def save(client_and_csrf):
            client, csrf = client_and_csrf
            return client.post("/favorites/add", data={**form, "csrf_token": csrf})

        with patch.object(api_client, "validate_favorite_reference", side_effect=lookup):
            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(save, (first, second)))
            self.assertEqual(
                [(item.status_code, item.location) for item in responses],
                [(302, "/favorites"), (302, "/favorites")],
            )

        with patch.object(api_client, "validate_favorite_reference", return_value=("geoapify", PLACE_ID)):
            self.assertEqual(save(first).status_code, 302)
            self.assertEqual(save((other, other_csrf)).status_code, 302)

        with app.app_context():
            favorites = db.session.scalars(db.select(Favorite).order_by(Favorite.user_id)).all()
            self.assertEqual(
                [(row.user_id, row.provider, row.place_id) for row in favorites],
                [(self.traveler_id, "geoapify", PLACE_ID), (self.other_id, "geoapify", PLACE_ID)],
            )
            owner_favorite_id = favorites[0].id
        foreign_remove = other.post(f"/favorites/{owner_favorite_id}/remove", data={"csrf_token": other_csrf})
        self.assertEqual(foreign_remove.status_code, 404)
        with app.app_context():
            self.assertIsNotNone(db.session.get(Favorite, owner_favorite_id))

    def test_admin_changes_create_one_correlated_audit_row_each(self):
        admin, csrf = self.client_for(self.admin_id)
        for url, form, action, target_type, target_id, status in (
            (f"/admin/users/{self.traveler_id}/status", {"status": "inactive"},
             "deactivate_user", "user", self.traveler_id, 302),
            ("/admin/destinations/feature",
             {"destination_id": self.destination_id, "action": "description", "description": "Edited"},
             "update_destination", "destination", self.destination_id, 303),
        ):
            response = admin.post(url, data={**form, "csrf_token": csrf})
            self.assertEqual(response.status_code, status)
            self.assertEqual(admin.post(url, data={**form, "csrf_token": csrf}).status_code, status)
            with app.app_context():
                audit = db.session.execute(
                    db.select(AuditLog).filter_by(action=action, target_type=target_type, target_id=target_id)
                ).scalar_one()
                self.assertEqual(audit.admin_id, self.admin_id)
                self.assertEqual(audit.request_id, UUID(response.headers["X-Request-ID"]))
        with app.app_context():
            self.assertFalse(db.session.get(User, self.traveler_id).is_active)
            destination = db.session.get(Destination, self.destination_id)
            self.assertEqual((destination.description, destination.is_featured), ("Edited", False))
            self.assertEqual(db.session.scalar(db.select(db.func.count()).select_from(AuditLog)), 2)

    def test_failed_audit_insert_rolls_back_and_only_logs_request_metadata(self):
        admin, csrf = self.client_for(self.admin_id)
        raw_form_value = "private fixture description"

        def invalidate_audit_insert(_mapper, _connection, audit):
            audit.action = None

        event.listen(AuditLog, "before_insert", invalidate_audit_insert)
        self.addCleanup(event.remove, AuditLog, "before_insert", invalidate_audit_insert)
        with self.assertLogs(request_logger, level="INFO") as logs:
            response = admin.post("/admin/destinations/feature", data={
                "destination_id": self.destination_id, "action": "description",
                "description": raw_form_value, "csrf_token": csrf,
            })
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.text, "The request could not be completed.")
        self.assertEqual([json.loads(record.getMessage()) for record in logs.records], [{
            "request_id": response.headers["X-Request-ID"],
            "endpoint": "admin_feature_destination", "method": "POST",
            "status": 500, "error_type": "IntegrityError",
        }])
        self.assertNotIn(raw_form_value, "\n".join(logs.output))
        self.assertNotIn(csrf, "\n".join(logs.output))
        with app.app_context():
            destination = db.session.get(Destination, self.destination_id)
            self.assertIsNone(destination.description)
            self.assertFalse(destination.is_featured)
            self.assertIsNone(db.session.scalar(db.select(AuditLog.id)))

    def test_admin_can_feature_directly_from_a_city_page(self):
        admin, admin_csrf = self.client_for(self.admin_id)
        traveler, traveler_csrf = self.client_for(self.traveler_id)
        place_page = f"/place/geoapify/{PLACE_ID}"
        city_page = "/search?city=Byblos&country=Lebanon"
        feature_url = "/admin/destinations/feature"
        details = [{
            "properties": {
                "feature_type": "details", "place_id": PLACE_ID, "name": "Museum",
                "city": "Byblos", "country_code": "lb", "state": "Mount Lebanon",
            },
            "geometry": {"type": "Point", "coordinates": [35.65, 34.12]},
        }]
        destination = {
            "geoapify_place_id": "byblos-city", "country_code": "LB", "country": "Lebanon",
            "city": "Byblos", "region": "Mount Lebanon", "latitude": 34.12, "longitude": 35.65,
        }
        fields = {"city": "Byblos", "country": "Lebanon", "action": "feature"}
        with (
            patch.object(api_client, "_geoapify_features", return_value=details),
            patch.object(api_client, "trip_catalog", return_value={"LB": "Lebanon"}),
            patch.object(api_client, "resolve_destination", return_value=destination) as resolve,
        ):
            self.assertEqual(admin.get("/admin/destinations").status_code, 404)
            self.assertNotIn("Feature this destination", admin.get(place_page).text)
            self.assertIn("Feature this destination", admin.get(city_page).text)
            self.assertNotIn("Feature this destination", traveler.get(city_page).text)
            self.assertIn("data-feature-status-url", admin.get("/search?city=Byblos").text)
            self.assertEqual(traveler.post(feature_url, data={**fields, "csrf_token": traveler_csrf}).status_code, 403)
            self.assertEqual(admin.post(feature_url, data=fields).status_code, 400)
            resolve.assert_not_called()

            form = {**fields, "csrf_token": admin_csrf}
            result = admin.post(feature_url, data=form)
            self.assertEqual((result.status_code, result.location), (303, city_page))
            resolve.assert_called_once_with("Byblos", "LB")
            self.assertEqual(admin.post(feature_url, data=form).status_code, 303)

        with app.app_context():
            saved = db.session.scalars(db.select(Destination).filter_by(geoapify_place_id="byblos-city")).one()
            self.assertTrue(saved.is_featured)
            destination_id = saved.id
            audit = db.session.scalars(db.select(AuditLog)).one()
            self.assertEqual((audit.admin_id, audit.target_id), (self.admin_id, saved.id))
            self.assertEqual(audit.request_id, UUID(result.headers["X-Request-ID"]))
            self.assertIsNone(db.session.scalar(db.select(Itinerary.id)))
        self.assertIn("Byblos", app.test_client().get("/").text)
        self.assertIn("Remove from featured", admin.get(city_page).text)
        self.assertNotIn("Remove from featured", traveler.get(city_page).text)
        status_query = {"city": "Byblos", "country": "LB"}
        self.assertEqual(admin.get(feature_url, query_string=status_query).json, {"featured_id": destination_id})
        self.assertEqual(traveler.get(feature_url, query_string=status_query).status_code, 403)
        self.assertIn("Unfeature Byblos", admin.get("/destinations").text)
        self.assertNotIn("Unfeature Byblos", traveler.get("/destinations").text)
        saved = admin.post(feature_url, data={
            "destination_id": destination_id, "action": "description",
            "description": "Explore the old port.", "csrf_token": admin_csrf,
        })
        self.assertEqual((saved.status_code, saved.location), (303, "/destinations#featured"))
        self.assertIn("Explore the old port.", traveler.get("/destinations").text)
        remove_fields = {"destination_id": destination_id, "action": "unfeature", "csrf_token": admin_csrf}
        removed_on_city = admin.post(feature_url, data={**remove_fields, "return_to": "city"})
        self.assertEqual((removed_on_city.status_code, removed_on_city.location), (303, city_page))
        self.assertIn("Feature this destination", admin.get(city_page).text)
        self.assertEqual(admin.get(feature_url, query_string=status_query).json, {"featured_id": None})
        self.assertEqual(admin.post(feature_url, data=form).status_code, 303)
        unfeatured = admin.post(feature_url, data=remove_fields)
        self.assertEqual((unfeatured.status_code, unfeatured.location), (303, "/destinations#featured"))
        self.assertNotIn("Byblos", app.test_client().get("/").text)

    def test_templates_escape_stored_destination_and_itinerary_text(self):
        marker = "<b>Fixture & text</b>"
        with app.app_context():
            destination = db.session.get(Destination, self.destination_id)
            destination.description = marker
            destination.is_featured = True
            itinerary = Itinerary(user_id=self.traveler_id, destination_id=destination.id,
                                  title=marker, notes=marker)
            db.session.add(itinerary)
            db.session.flush()
            itinerary_id = itinerary.id
            db.session.commit()

        owner, _ = self.client_for(self.traveler_id)
        for path in ("/destinations", f"/itineraries/{itinerary_id}"):
            with self.subTest(path=path):
                response = owner.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(escape(marker), response.text)
                self.assertNotIn(marker, response.text)

    def test_route_table_exposes_only_expected_admin_writes(self):
        admin_writes = {
            (rule.rule, frozenset(rule.methods & {"POST", "PUT", "PATCH", "DELETE"}))
            for rule in app.url_map.iter_rules()
            if (rule.rule.startswith("/admin/") or "audit" in rule.rule or "audit" in rule.endpoint)
            and rule.methods & {"POST", "PUT", "PATCH", "DELETE"}
        }
        self.assertEqual(admin_writes, {
            ("/admin/users/<int:user_id>/status", frozenset({"POST"})),
            ("/admin/destinations/feature", frozenset({"POST"})),
        })

    def test_unsplash_failure_does_not_log_the_upstream_query(self):
        query = "scrum24 private location"
        upstream = requests.Response()
        upstream.status_code = 503
        upstream.url = requests.Request(
            "GET", "https://api.unsplash.com/search/photos", params={"query": query},
        ).prepare().url

        fetch_unsplash_photo.cache_clear()
        self.addCleanup(fetch_unsplash_photo.cache_clear)
        with (
            patch.dict(app.config, {"UNSPLASH_ACCESS_KEY": "fixture-unsplash-key"}),
            patch.object(requests, "get", return_value=upstream),
            self.assertLogs(app.logger, level="WARNING") as logs,
        ):
            response = app.test_client().get("/api/unsplash", query_string={"query": query})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json, {"error": "Photos are temporarily unavailable."})
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            ["Unsplash request failed: HTTPError"],
        )
        self.assertIsNone(logs.records[0].exc_info)

    def test_unsplash_reports_exhausted_provider_quota(self):
        upstream = requests.Response()
        upstream.status_code = 403
        upstream.headers["X-Ratelimit-Remaining"] = "0"

        with (
            patch.dict(app.config, {"UNSPLASH_ACCESS_KEY": "fixture-unsplash-key"}),
            patch.object(requests, "get", return_value=upstream),
        ):
            response = app.test_client().get("/api/unsplash", query_string={"query": "quota fixture"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json, {"error": "Unsplash rate limit reached."})
