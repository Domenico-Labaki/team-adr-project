"""Database models for the Brom el ARD application."""

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import MetaData, inspect

db = SQLAlchemy()
PLACE_PROVIDER_CHECK = "provider IN ('yelp', 'overpass', 'geoapify')"


class Timestamps:
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=db.func.now()
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        server_default=db.func.now(),
        onupdate=db.func.now(),
    )


class User(Timestamps, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    normalized_email = db.Column(db.String(254), unique=True, nullable=False)
    password_hash = db.Column(db.Text, nullable=False)
    role = db.Column(db.String(16), nullable=False, server_default="user")
    is_active = db.Column(db.Boolean, nullable=False, server_default=db.true())
    favorites = db.relationship(
        "Favorite", backref="user", cascade="all, delete-orphan"
    )
    __table_args__ = (
        db.CheckConstraint("role IN ('user', 'admin')", name="user_role"),
    )


class Favorite(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    provider = db.Column(db.String(16), nullable=False)
    place_id = db.Column(db.Text, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=db.func.now()
    )
    __table_args__ = (
        db.CheckConstraint(PLACE_PROVIDER_CHECK, name="favorite_provider"),
        db.UniqueConstraint("user_id", "provider", "place_id", name="favorite_owner_place"),
    )


class Destination(Timestamps, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    geoapify_place_id = db.Column(db.Text, unique=True, nullable=False)
    country_code = db.Column(db.CHAR(2), nullable=False)
    country = db.Column(db.String(120), nullable=False)
    city = db.Column(db.String(120), nullable=False)
    region = db.Column(db.String(120))
    latitude = db.Column(db.Numeric(9, 6), nullable=False)
    longitude = db.Column(db.Numeric(9, 6), nullable=False)
    timezone = db.Column(db.String(64))
    description = db.Column(db.Text)
    is_featured = db.Column(db.Boolean, nullable=False, server_default=db.false())
    created_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    __table_args__ = (
        db.CheckConstraint("latitude BETWEEN -90 AND 90", name="destination_latitude"),
        db.CheckConstraint("longitude BETWEEN -180 AND 180", name="destination_longitude"),
    )


class Itinerary(Timestamps, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    destination_id = db.Column(db.Integer, db.ForeignKey("destination.id"), nullable=False)
    title = db.Column(db.String(120), nullable=False)
    status = db.Column(db.String(16), nullable=False, server_default="draft")
    start_date = db.Column(db.Date)
    end_date = db.Column(db.Date)
    notes = db.Column(db.Text)
    __table_args__ = (
        db.CheckConstraint("status IN ('draft', 'finalized')", name="itinerary_status"),
        db.CheckConstraint(
            "(start_date IS NULL AND end_date IS NULL) OR "
            "(start_date IS NOT NULL AND end_date IS NOT NULL AND end_date >= start_date)",
            name="itinerary_dates",
        ),
    )


class ItineraryStop(Timestamps, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    itinerary_id = db.Column(
        db.Integer, db.ForeignKey("itinerary.id", ondelete="CASCADE"), nullable=False
    )
    provider = db.Column(db.String(16), nullable=False)
    place_id = db.Column(db.Text, nullable=False)
    day = db.Column(db.Integer, nullable=False)
    position = db.Column(db.Integer, nullable=False)
    note = db.Column(db.Text)
    __table_args__ = (
        db.CheckConstraint(PLACE_PROVIDER_CHECK, name="itinerary_stop_provider"),
        db.CheckConstraint("day > 0 AND position > 0", name="itinerary_stop_positive_order"),
        db.UniqueConstraint("itinerary_id", "day", "position", name="itinerary_stop_slot"),
    )


class ItineraryCountry(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    itinerary_id = db.Column(db.Integer, db.ForeignKey("itinerary.id", ondelete="CASCADE"), nullable=False)
    code = db.Column(db.CHAR(2), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    __table_args__ = (db.UniqueConstraint("itinerary_id", "code"),)


class ItineraryCity(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    itinerary_id = db.Column(db.Integer, db.ForeignKey("itinerary.id", ondelete="CASCADE"), nullable=False)
    destination_id = db.Column(db.Integer, db.ForeignKey("destination.id"), nullable=False)
    __table_args__ = (db.UniqueConstraint("itinerary_id", "destination_id"),)


class ItineraryStopLocation(db.Model):
    stop_id = db.Column(db.Integer, db.ForeignKey("itinerary_stop.id", ondelete="CASCADE"), primary_key=True)
    destination_id = db.Column(db.Integer, db.ForeignKey("destination.id"), nullable=False)
    name = db.Column(db.Text, nullable=False)
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)


class AuditLog(db.Model):
    id = db.Column(db.BigInteger().with_variant(db.Integer(), "sqlite"), primary_key=True)
    admin_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    action = db.Column(db.String(64), nullable=False)
    target_type = db.Column(db.String(32), nullable=False)
    target_id = db.Column(db.Integer, nullable=False)
    request_id = db.Column(db.Uuid, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, server_default=db.func.now()
    )


def backfill_itinerary_locations():
    """Give trips created by older releases their original city and country."""
    with db.engine.begin() as connection:
        connection.exec_driver_sql("""
            INSERT INTO itinerary_country (itinerary_id, code, name)
            SELECT itinerary.id, destination.country_code, destination.country
            FROM itinerary JOIN destination ON destination.id = itinerary.destination_id
            WHERE true
            ON CONFLICT (itinerary_id, code) DO NOTHING
        """)
        connection.exec_driver_sql("""
            INSERT INTO itinerary_city (itinerary_id, destination_id)
            SELECT id, destination_id FROM itinerary WHERE true
            ON CONFLICT (itinerary_id, destination_id) DO NOTHING
        """)


def upgrade_place_providers():
    """Widen the provider checks in existing SQLite and PostgreSQL tables."""
    with db.engine.begin() as connection:
        sqlite = connection.dialect.name == "sqlite"
        if sqlite:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            connection.exec_driver_sql("LOCK TABLE favorite, itinerary_stop IN ACCESS EXCLUSIVE MODE")

        for table in (Favorite.__table__, ItineraryStop.__table__):
            name = table.name
            constraint = f"{name}_provider"
            checks = inspect(connection).get_check_constraints(name)
            if any(check["name"] == constraint and "'geoapify'" in check["sqltext"] for check in checks):
                continue

            if not sqlite:
                connection.exec_driver_sql(
                    f"ALTER TABLE {name} DROP CONSTRAINT IF EXISTS {constraint}, "
                    f"ADD CONSTRAINT {constraint} CHECK ({PLACE_PROVIDER_CHECK})"
                )
                continue

            # SQLite requires a table rebuild to change a CHECK constraint.
            metadata = MetaData()
            for foreign_key in table.foreign_keys:
                foreign_key.column.table.to_metadata(metadata)
            replacement = table.to_metadata(metadata, name=f"{name}_place_upgrade")
            replacement.create(connection)
            columns = ", ".join(table.columns.keys())
            connection.exec_driver_sql(
                f"INSERT INTO {replacement.name} ({columns}) SELECT {columns} FROM {name}"
            )
            table.drop(connection)
            connection.exec_driver_sql(f"ALTER TABLE {replacement.name} RENAME TO {name}")
