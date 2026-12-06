import re
import unittest
from unittest.mock import patch

from flask import Flask
from sqlalchemy import MetaData, create_engine, text

from app import app as website
from models import Destination, Favorite, Itinerary, ItineraryStop, User, db, upgrade_place_providers


class PlaceProviderSchemaTests(unittest.TestCase):
    def test_upgrade_preserves_existing_references_and_allows_geoapify(self):
        app = Flask(__name__)
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
        db.init_app(app)

        with app.app_context():
            old_schema = MetaData()
            for table in db.metadata.sorted_tables:
                old_table = table.to_metadata(old_schema)
                for constraint in old_table.constraints:
                    if constraint.name in ("favorite_provider", "itinerary_stop_provider"):
                        constraint.sqltext = text("provider IN ('yelp', 'overpass')")
            old_schema.create_all(db.engine)

            user = User(normalized_email="fixture@example.test", password_hash="fixture")
            destination = Destination(
                geoapify_place_id="fixture-city", city="Beirut", country="Lebanon",
                country_code="LB", latitude=33.9, longitude=35.5,
            )
            db.session.add_all([user, destination])
            db.session.flush()
            itinerary = Itinerary(user_id=user.id, destination_id=destination.id, title="Trip")
            db.session.add(itinerary)
            db.session.flush()
            user_id, itinerary_id = user.id, itinerary.id
            db.session.add_all([
                Favorite(user_id=user_id, provider="overpass", place_id="way-42"),
                ItineraryStop(itinerary_id=itinerary_id, provider="overpass", place_id="way-42", day=1, position=1),
            ])
            db.session.commit()

            upgrade_place_providers()
            upgrade_place_providers()

            db.session.add_all([
                Favorite(user_id=user_id, provider="geoapify", place_id="museum-42"),
                ItineraryStop(itinerary_id=itinerary_id, provider="geoapify", place_id="museum-42", day=1, position=2),
            ])
            db.session.commit()
            expected = {("overpass", "way-42"), ("geoapify", "museum-42")}
            for model in (Favorite, ItineraryStop):
                references = db.session.execute(db.select(model.provider, model.place_id))
                self.assertEqual(set(references), expected)

    def test_retired_provider_favorites_can_be_listed_and_removed(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with website.app_context():
            self.enterContext(patch.dict(db.engines, {None: engine}))
            db.create_all()
            user = User(normalized_email="fixture@example.test", password_hash="fixture")
            db.session.add(user)
            db.session.flush()
            legacy = Favorite(user_id=user.id, provider="overpass", place_id="way-42")
            current = Favorite(user_id=user.id, provider="geoapify", place_id="museum-42")
            db.session.add_all([legacy, current])
            db.session.commit()
            user_id, legacy_id = user.id, legacy.id

        client = website.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id

        with patch("api_client.get_place", return_value=None) as get_place:
            page = client.get("/favorites")
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"overpass", page.data)
            self.assertIn(b"way-42", page.data)
            self.assertNotIn(b"/place/overpass/way-42", page.data)
            self.assertIn(b"/place/geoapify/museum-42", page.data)
            self.assertEqual(client.get("/place/overpass/way-42").status_code, 404)
            csrf = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()
            self.assertEqual(client.post("/favorites/add", data={
                "csrf_token": csrf, "provider": "overpass", "place_id": "way-42",
            }).status_code, 400)
            result = client.post(f"/favorites/{legacy_id}/remove", data={"csrf_token": csrf},
                                 follow_redirects=True)
            self.assertEqual(result.status_code, 200)
            self.assertNotIn(b"way-42", result.data)
            self.assertIn(b"museum-42", result.data)
            # Details are only looked up for providers that still have a details page.
            self.assertNotIn("overpass", [c.kwargs.get("provider") for c in get_place.call_args_list])
