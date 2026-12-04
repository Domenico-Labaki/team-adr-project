import unittest

from flask import Flask
from sqlalchemy import MetaData, text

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
