"""
Brom el ARD -- a Flask web app.
"""
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import lru_cache, wraps
from ipaddress import ip_address
from itertools import groupby
from uuid import uuid4

import click
import requests
from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.helpers import get_load_dotenv
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import event, make_url
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import ArgumentError, IntegrityError, SQLAlchemyError
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

from dotenv import load_dotenv

if get_load_dotenv():
    load_dotenv()

import api_client
from models import (
    AuditLog, Destination, Favorite, Itinerary, ItineraryCity, ItineraryCountry,
    ItineraryStop, ItineraryStopLocation, User, db, upgrade_place_providers,
)
from validators import (
    ADVISOR_INTERESTS,
    ADVISOR_MAX_CITIES,
    ADVISOR_MAX_DAYS,
    ADVISOR_MAX_STOPS_PER_DAY,
    ADVISOR_MESSAGE_LIMIT,
    validate_advisor_filters,
    validate_advisor_request,
    validate_advisor_suggestion,
    validate_destination_request,
    validate_itinerary_edit,
    validate_itinerary_stop_order,
    validate_login,
    validate_signup,
)

app = Flask(__name__)
LOCAL_SECRET_KEY = "dev-only-fallback-secret-key"
app.secret_key = os.environ.get("SECRET_KEY", LOCAL_SECRET_KEY)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("RENDER") == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
    SESSION_REFRESH_EACH_REQUEST=False,
)

PLACE_DETAIL_PROVIDERS = frozenset({api_client.GEOAPIFY, api_client.NUITEE})

configured_favorite_providers = frozenset(
    provider.strip().lower()
    for provider in os.environ.get("ALLOWED_PROVIDERS", api_client.GEOAPIFY).split(",")
    if provider.strip()
)
# Older deployments enabled favorites with Overpass as their only provider.
if configured_favorite_providers == {"overpass"}:
    configured_favorite_providers = frozenset({api_client.GEOAPIFY})
app.config["ALLOWED_PROVIDERS"] = configured_favorite_providers & {api_client.GEOAPIFY}

# Only these public settings are passed to the js pages.
app.config.update(
    GEOAPIFY_API_KEY=os.environ.get("GEOAPIFY_API_KEY", ""),
    GEOAPIFY_TILE_URL=os.environ.get(
        "GEOAPIFY_TILE_URL", "https://maps.geoapify.com/v1/tile/osm-bright/{z}/{x}/{y}{r}.png"
    ),
    GEOCODING_API_URL=os.environ.get(
        "GEOCODING_API_URL", "https://geocoding-api.open-meteo.com/v1/search"
    ),
    FORECAST_API_URL=os.environ.get(
        "FORECAST_API_URL", "https://api.open-meteo.com/v1/forecast"
    ),
    WIKIMEDIA_API_URL=os.environ.get(
        "WIKIMEDIA_API_URL", "https://en.wikipedia.org/w/api.php"
    ),
    COUNTRIESNOW_API_URL=os.environ.get(
        "COUNTRIESNOW_API_URL", "https://countriesnow.space/api/v0.1/countries"
    ),
    UNSPLASH_API_URL=os.environ.get(
        "UNSPLASH_API_URL", "https://api.unsplash.com/search/photos"
    ),
    UNSPLASH_ACCESS_KEY=os.environ.get("UNSPLASH_ACCESS_KEY", ""),
    NUITEE_API_KEY=os.environ.get("NUITEE_API_KEY", ""),
    NUITEE_API_URL=os.environ.get(
        "NUITEE_API_URL", "https://api.liteapi.travel/v3.0"
    ),
)


# Reject oversized bodies when Flask reads a submitted form.
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024


# Assign an ID before CSRF and rate-limit checks so rejected requests can be traced.
@app.before_request
def assign_request_id():
    g.request_id = uuid4()


CSRFProtect(app)


# Count login attempts by Cloudflare's client IP on Render, falling back to the socket IP.
def login_client_key():
    if app.config["SESSION_COOKIE_SECURE"]:
        client_ip = request.headers.get("CF-Connecting-IP")
        if client_ip:
            try:
                return str(ip_address(client_ip))
            except ValueError:
                pass
    return get_remote_address()


# Keep rate-limit counters in one worker and tell blocked clients when to retry.
limiter = Limiter(login_client_key, app=app, storage_uri="memory://", headers_enabled=True)


# Give the advisor route a separate limit per signed-in user before it calls Gemini.
def advisor_rate_limit(user_id):
    return limiter.limit("5/minute", key_func=lambda: str(user_id), scope="advisor")


# Send request logs to stderr at INFO level and prevent duplicates in the parent logger.
request_logger = logging.getLogger("brom_el_ard.requests")
request_logger.addHandler(logging.StreamHandler())
request_logger.setLevel(logging.INFO)
request_logger.propagate = False


# Return the request ID to callers and log only the metadata needed to trace the response.
@app.after_request
def log_response(response):
    request_id = str(g.request_id)
    response.headers["X-Request-ID"] = request_id
    request_logger.info(json.dumps({
        "request_id": request_id,
        "endpoint": request.endpoint,
        "method": request.method,
        "status": response.status_code,
        "error_type": g.get("error_type"),
    }))
    return response


# Give users a short HTTP error message while preserving the original status and headers.
@app.errorhandler(HTTPException)
def handle_http_error(error):
    messages = {
        400: "Invalid request. Reload the page and try again.",
        403: "Access denied.",
        404: "Page not found.",
        405: "Method not allowed.",
        413: "Request is too large.",
        429: "Too many requests. Try again later.",
    }
    response = error.get_response()
    response.set_data(messages.get(error.code, "The request could not be completed."))
    response.mimetype = "text/plain"
    return response


# Return a generic 500 and record only the exception type for unexpected errors.
@app.errorhandler(Exception)
def handle_unexpected_error(error):
    g.error_type = type(error).__name__
    return "The request could not be completed.", 500


def database_uri():
    """Use DATABASE_URL when set, otherwise use the local SQLite file."""
    url = os.environ.get("DATABASE_URL")
    if url:
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
        return url
    return "sqlite:///brom-el-ard.sqlite3"


app.config["SQLALCHEMY_DATABASE_URI"] = database_uri()
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

if os.environ.get("RENDER") == "true": # automatically set by render for the deployed service
    if app.secret_key.strip() in ("", LOCAL_SECRET_KEY):
        raise RuntimeError("Set a private SECRET_KEY environment variable for this Render service")
    # Require a well-formed PostgreSQL database URL on Render
    error = "Set a valid PostgreSQL DATABASE_URL on Render"
    try:
        url = make_url(app.config["SQLALCHEMY_DATABASE_URI"])

        if url.drivername != "postgresql+psycopg2" or not url.host or not url.database:
            raise RuntimeError(error)
    except (ArgumentError, ValueError):
        raise RuntimeError(error) from None


db.init_app(app)
with app.app_context():
    if db.engine.dialect.name == "sqlite":
        @event.listens_for(db.engine, "connect")
        def enable_sqlite_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys = ON").close()


@app.cli.command("init-db")
def init_db():
    """Create missing database tables."""
    db.create_all()
    print("Database initialized.")


@app.cli.command("upgrade-place-providers")
def upgrade_place_providers_command():
    """Allow Geoapify references in an existing database."""
    upgrade_place_providers()
    click.echo("Place provider constraints are up to date.")


@app.cli.command("create-admin")
def create_admin():
    """Provision an admin account from the local operator console."""
    email = click.prompt("Email")
    password = click.prompt("Password", hide_input=True)
    confirm = click.prompt("Confirm password", hide_input=True)

    errors, normalized_email = validate_signup({
        "email": email,
        "password": password,
        "confirm": confirm,
    })
    if errors:
        raise click.ClickException(" ".join(errors.values()))

    existing = db.session.scalar(
        db.select(User.id).where(User.normalized_email == normalized_email)
    )
    if existing is not None:
        raise click.ClickException("An account with this email already exists.")

    db.session.add(User(
        normalized_email=normalized_email,
        password_hash=generate_password_hash(password),
        role="admin",
        is_active=True,
    ))
    try:
        db.session.commit()
    except SQLAlchemyError as error:
        db.session.rollback()
        raise click.ClickException("The admin account could not be created.") from error

    click.echo("Admin account created.")


"""
Look up the signed-in user once per request.
Clear the session if the user ID is invalid or the account is missing or inactive.
"""
def get_current_user():
    if "current_user" in g:
        return g.current_user

    user_id = session.get("user_id")
    user = None
    if type(user_id) is int and 0 < user_id < 2**31:
        user = db.session.get(User, user_id)

    g.current_user = user if user is not None and user.is_active else None
    if g.current_user is None and "user_id" in session:
        session.clear()

    return g.current_user


@app.context_processor
def inject_globals():
    """Make the logged-in user (and their favorite ids) available in templates."""
    user = get_current_user()
    favorite_ids = set()
    if user is not None:
        favorite_ids = {favorite.place_id for favorite in user.favorites}
    return {"current_user": user, "favorite_ids": favorite_ids}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if get_current_user() is None:
            flash("Please log in first.")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


# Allow only active admins to access this route.
def admin_required(view):
    @login_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if get_current_user().role != "admin":
            abort(403)
        return view(*args, **kwargs)

    return wrapped


# Find a record owned by the signed-in user, or return 404.
def owned_or_404(model, record_id):
    user = get_current_user()
    if user is None or not 0 < record_id < 2**31:
        abort(404)

    return db.first_or_404(
        db.select(model).filter_by(id=record_id, user_id=user.id)
    )


# ---------- administration ----------------------------------------
def commit_admin_change(statement, *, action, target_type, target_id):
    try:
        result = db.session.execute(statement)
        if result.rowcount == 0:
            return False

        db.session.add(AuditLog(
            admin_id=get_current_user().id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            request_id=g.request_id,
        ))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise

    return True


@app.route("/admin/users", methods=["GET"])
@admin_required
def admin_users():
    accounts = db.session.execute(
        db.select(User.id, User.normalized_email, User.role, User.is_active)
        .order_by(User.normalized_email)
    ).all()
    return render_template("admin/users.html", accounts=accounts)


@app.route("/admin/users/<int:user_id>/status", methods=["POST"])
@admin_required
def admin_user_status(user_id):
    if not 0 < user_id < 2**31:
        abort(404)
    db.get_or_404(User, user_id)

    status = request.form.get("status")
    if status not in {"active", "inactive"}:
        flash("Choose Active or Inactive.")
        return redirect(url_for("admin_users"))

    is_active = status == "active"
    changed = commit_admin_change(
        db.update(User)
        .where(User.id == user_id, User.is_active != is_active)
        .values(is_active=is_active),
        action="activate_user" if is_active else "deactivate_user",
        target_type="user",
        target_id=user_id,
    )
    flash("Account status updated." if changed else "Account status was already set.")
    return redirect(url_for("admin_users"))


def find_city_destination(city, country):
    if not city or not country:
        return None
    matches = db.session.scalars(
        db.select(Destination).where(
            db.func.lower(Destination.city) == city.lower(),
            (db.func.lower(Destination.country) == country.lower())
            | (db.func.lower(Destination.country_code) == country.lower()),
        ).limit(2)
    ).all()
    return matches[0] if len(matches) == 1 else None


@app.get("/admin/destinations/feature")
@admin_required
def admin_feature_status():
    city = request.args.get("city", "").strip()
    country = request.args.get("country", "").strip()
    if not 1 <= len(city) <= 120 or not re.fullmatch("[A-Z]{2}", country):
        abort(400)
    destination = find_city_destination(city, country)
    featured_id = destination.id if destination and destination.is_featured else None
    return jsonify(featured_id=featured_id), 200, {"Cache-Control": "private, no-store"}


@app.post("/admin/destinations/feature")
@admin_required
def admin_feature_destination():
    action = request.form.get("action")
    if action not in {"feature", "unfeature", "description"}:
        abort(400)

    if action == "feature":
        city = request.form.get("city", "").strip()
        country = request.form.get("country", "").strip()
        if not 1 <= len(city) <= 120 or not 1 <= len(country) <= 120:
            abort(400)
        city_url = url_for("search", city=city, country=country)
        destination = find_city_destination(city, country)
        if destination is None:
            try:
                country_code = country.upper()
                if not re.fullmatch("[A-Z]{2}", country_code):
                    country_code = next((
                        code for code, name in api_client.trip_catalog([]).items()
                        if name.casefold() == country.casefold()
                    ), "")
                if not country_code:
                    flash("Choose a country from Browse destinations, then try again.")
                    return redirect(city_url, code=303)
                resolved = api_client.resolve_destination(city, country_code)
            except (api_client.DestinationNotFound, api_client.DestinationAmbiguous):
                flash("Could not identify a single city to feature.")
                return redirect(city_url, code=303)
            except (api_client.AdvisorProviderUnavailable, api_client.DestinationCatalogUnavailable):
                flash("City lookup is temporarily unavailable. Try again.")
                return redirect(city_url, code=303)
            destination = save_destination(get_current_user().id, resolved)
        return_url = url_for("search", city=destination.city, country=destination.country)
    else:
        destination_id = request.form.get("destination_id", type=int)
        if destination_id is None or not 0 < destination_id < 2**31:
            abort(404)
        destination = db.get_or_404(Destination, destination_id)
        return_url = url_for("destinations_page", _anchor="featured")
        if action == "unfeature" and request.form.get("return_to") == "city":
            return_url = url_for("search", city=destination.city, country=destination.country)

    if action == "description":
        description = request.form.get("description")
        if description is None:
            abort(400)
        description = description.strip()
        if len(description) > 2000 or "\x00" in description:
            flash("Enter a valid description of at most 2,000 characters.")
            return redirect(return_url, code=303)
        values = {"description": description or None}
        differs = Destination.description.is_distinct_from(values["description"])
    else:
        is_featured = action == "feature"
        values = {"is_featured": is_featured}
        differs = Destination.is_featured.is_not(is_featured)

    changed = commit_admin_change(
        db.update(Destination).where(Destination.id == destination.id, differs).values(**values),
        action="update_destination",
        target_type="destination",
        target_id=destination.id,
    )
    flash("Destination updated." if changed else "No destination changes to save.")
    return redirect(return_url, code=303)


ADVISOR_PREVIEW_SALT = "advisor-preview-v1"
ADVISOR_PREVIEW_MAX_AGE = 15 * 60


def render_advisor(
    data, *, errors=None, message=None, destination=None, preview=None,
    preview_token=None, manual=False, status=200, preview_cities=(), location_notices=(),
):
    if manual:
        return render_trip_start(data=data, errors=errors, message=message, status=status)

    draft_action = (
        url_for("itinerary_create")
        if "itinerary_create" in app.view_functions
        else None
    )
    response = make_response(render_template(
        "advisor.html",
        data=data,
        errors=errors or {},
        message=message,
        destination=destination,
        preview=preview,
        preview_token=preview_token,
        preview_cities=preview_cities,
        location_notices=location_notices,
        filter_countries=data.get("countries", [data["country_code"]] if data.get("country_code") else []),
        filter_cities=data.get("cities", [(data["country_code"], data["city"])] if data.get("city") and data.get("country_code") else []),
        message_limit=ADVISOR_MESSAGE_LIMIT,
        draft_action=draft_action,
        interests=ADVISOR_INTERESTS,
        max_days=ADVISOR_MAX_DAYS,
    ), status)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/advisor", methods=["GET", "POST"])
@login_required
def advisor():
    if request.method == "GET":
        return render_advisor({
            "city": request.args.get("city", "")[:120],
            "country_code": request.args.get("country_code", "")[:2],
            "region": request.args.get("region", "")[:120],
            "day_count": "",
            "interests": (),
        }, manual=request.args.get("manual") == "1")

    if request.form.get("mode") == "filters":
        return advisor_from_filters()

    errors, data = validate_advisor_request(request.form)
    if errors:
        return render_advisor(data, errors=errors, status=400)

    user_id = get_current_user().id
    day_count = int(data["day_count"])
    with advisor_rate_limit(user_id):
        try:
            destination = api_client.resolve_destination(
                data["city"], data["country_code"], data["region"],
            )
            places = api_client.search_places(
                destination["latitude"], destination["longitude"], interests=data["interests"],
            )
            if len(places) < day_count:
                return render_advisor(
                    data, message="There aren’t enough nearby places for that many days.",
                )

            candidates = {f"p{index}": place for index, place in enumerate(places, 1)}
            suggestion = api_client.generate_advisor_suggestion(
                destination, day_count, data["interests"], candidates,
            )
        except api_client.DestinationNotFound:
            return render_advisor(
                data, errors={"city": "No matching city was found in that country."},
                status=400,
            )
        except api_client.DestinationAmbiguous:
            return render_advisor(
                data, errors={"region": "More than one city matched. Enter a region."},
                status=400,
            )
        except (api_client.AdvisorProviderUnavailable, requests.RequestException):
            return render_advisor(
                data, message="Suggestions are temporarily unavailable. Try again or plan manually.",
                status=503,
            )
        except api_client.InvalidAdvisorOutput:
            return render_advisor(
                data, message="The advisor returned an incomplete suggestion. Try again or plan manually.",
                status=502,
            )

    try:
        preview = validate_advisor_suggestion(suggestion, day_count, candidates)
    except ValueError:
        return render_advisor(
            data, message="The advisor returned an invalid suggestion. Try again or plan manually.",
            status=502,
        )

    stops = [
        {key: stop[key] for key in ("provider", "place_id", "day", "position")}
        for day in preview
        for stop in day["stops"]
    ]
    token = URLSafeTimedSerializer(app.secret_key, salt=ADVISOR_PREVIEW_SALT).dumps({
        "user_id": user_id,
        "destination": destination,
        "stops": stops,
    })
    return render_advisor(
        data, destination=destination, preview=preview, preview_token=token,
    )


def complete_advisor_filters(data, catalog):
    cities = data["cities"]
    days = int(data["day_count"]) if data["day_count"] else None
    interests = data["interests"]
    missing = set(data["countries"]) - {code for code, _ in cities}
    if data["traveler_message"] or not cities or missing:
        inferred = api_client.interpret_advisor_filters(
            data, catalog, ADVISOR_INTERESTS, ADVISOR_MAX_DAYS, ADVISOR_MAX_CITIES,
        )
        try:
            guessed = [(row["country"], row["city"].strip()) for row in inferred["cities"]]
            guessed_days = inferred["day_count"]
            guessed_interests = inferred["interests"]
            if (
                not guessed or len(guessed) > ADVISOR_MAX_CITIES
                or any(code not in catalog or not 1 <= len(city) <= 120 for code, city in guessed)
                or type(guessed_days) is not int or not 1 <= guessed_days <= ADVISOR_MAX_DAYS
                or not isinstance(guessed_interests, list) or set(guessed_interests) - ADVISOR_INTERESTS.keys()
            ):
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise api_client.InvalidAdvisorOutput from None
        if data["traveler_message"]:
            cities, days, interests = guessed, guessed_days, guessed_interests
        else:
            cities = cities + [pair for pair in guessed if pair[0] in missing or not data["countries"]]
            days = days or guessed_days
            interests = interests or guessed_interests
            if not missing.issubset({code for code, _ in cities}):
                raise api_client.InvalidAdvisorOutput
    cities = list(dict.fromkeys(cities))
    if not cities:
        raise api_client.InvalidAdvisorOutput
    return cities, days or min(len(cities), ADVISOR_MAX_DAYS), list(dict.fromkeys(interests))


def advisor_from_filters():
    errors, data = validate_advisor_filters(request.form)
    if errors:
        return render_advisor(data, errors=errors, status=400)
    user_id = get_current_user().id
    location_notices = []

    with advisor_rate_limit(user_id):
        try:
            catalog = api_client.trip_catalog([])
            if any(code not in catalog for code in data["countries"]):
                return render_advisor(data, errors={"countries": "Choose countries from the list."}, status=400)
            cities, days, interests = complete_advisor_filters(data, catalog)
            data.update(
                countries=list(dict.fromkeys(code for code, _ in cities)),
                cities=cities, day_count=str(days), interests=interests,
            )
            if len(cities) > ADVISOR_MAX_CITIES:
                return render_advisor(data, errors={"cities": "Choose fewer cities for this trip."}, status=400)

            def load_places(pair):
                code, city = pair
                corrected = False
                try:
                    destination = api_client.trip_city_choices(city, code)[0]
                except api_client.DestinationNotFound:
                    try:
                        _, correction = api_client.destination_suggestions("city", city, code)
                        if not correction:
                            return None, (), False
                        destination = api_client.trip_city_choices(correction, code)[0]
                        corrected = True
                    except (api_client.DestinationNotFound, api_client.DestinationCatalogUnavailable,
                            api_client.AdvisorProviderUnavailable):
                        return None, (), False
                places = api_client.search_places(
                    destination["latitude"], destination["longitude"], interests=interests,
                )
                return destination, places, corrected

            with ThreadPoolExecutor(max_workers=min(4, len(cities))) as pool:
                found = list(pool.map(load_places, cities))

            destinations = {}
            candidates = {}
            seen = set()
            skipped = False
            for (code, city), (destination, places, corrected) in zip(cities, found):
                if destination is None:
                    skipped = True
                    location_notices.append(f"Couldn’t find {city}, {catalog[code]}.")
                    continue
                if corrected:
                    location_notices.append(f"Used {destination['city']} for {city}.")
                city_id = destination["geoapify_place_id"]
                if city_id in destinations:
                    continue
                city_places = [place for place in places if (place["provider"], place["id"]) not in seen]
                if not city_places:
                    skipped = True
                    location_notices.append(f"No matching stops were found near {destination['city']}.")
                    continue
                destinations[city_id] = destination
                for place in city_places[:max(4, 60 // len(cities))]:
                    candidates[f"p{len(candidates) + 1}"] = {**place, "destination": city_id}
                    seen.add((place["provider"], place["id"]))

            if not destinations:
                return render_advisor(
                    data, message="Choose another city or change your interests to get an itinerary.",
                    location_notices=location_notices,
                )
            if len(candidates) < days:
                if not skipped:
                    return render_advisor(data, message="There aren’t enough nearby places for that many days.")
                days = len(candidates)
                location_notices.append(f"The preview covers {days} of the requested days based on the stops available.")
            if len(destinations) > days * ADVISOR_MAX_STOPS_PER_DAY:
                return render_advisor(
                    data, errors={"days": "Choose more days or fewer cities."},
                    location_notices=location_notices, status=400,
                )
            data["cities"] = [(item["country_code"], item["city"]) for item in destinations.values()]
            data["countries"] = list(dict.fromkeys(code for code, _ in data["cities"]))
            data["day_count"] = str(days)
            primary = next(iter(destinations.values()))
            preferences = data["history"] + [data["traveler_message"]] if data["traveler_message"] else []
            suggestion = api_client.generate_advisor_suggestion(
                primary, days, interests, candidates,
                destinations=[
                    {"id": city_id, "city": item["city"], "country": item["country"]}
                    for city_id, item in destinations.items()
                ],
                preferences=preferences,
            )
        except (api_client.DestinationCatalogUnavailable, api_client.AdvisorProviderUnavailable, requests.RequestException):
            return render_advisor(data, message="Suggestions are temporarily unavailable. Try again or plan manually.",
                                  location_notices=location_notices, status=503)
        except api_client.InvalidAdvisorOutput:
            return render_advisor(data, message="The advisor returned an incomplete suggestion. Try again or plan manually.",
                                  location_notices=location_notices, status=502)

    try:
        preview = validate_advisor_suggestion(suggestion, days, candidates)
        by_reference = {(place["provider"], place["id"]): place for place in candidates.values()}
        stops = []
        for day in preview:
            for stop in day["stops"]:
                place = by_reference[stop["provider"], stop["place_id"]]
                stop["city"] = destinations[place["destination"]]["city"] if len(destinations) > 1 else None
                stops.append({
                    **{key: stop[key] for key in ("provider", "place_id", "day", "position", "name")},
                    "destination": place["destination"], "latitude": place["lat"], "longitude": place["lon"],
                })
        if {stop["destination"] for stop in stops} != destinations.keys():
            raise ValueError
    except ValueError:
        return render_advisor(data, message="The advisor returned an invalid suggestion. Try again or plan manually.",
                              location_notices=location_notices, status=502)

    token = trip_token(ADVISOR_PREVIEW_SALT).dumps({
        "user_id": user_id, "destination": primary, "destinations": list(destinations.values()),
        "countries": {code: catalog[code] for code in data["countries"]}, "stops": stops,
    })
    return render_advisor(
        data, destination=primary, preview=preview, preview_token=token,
        preview_cities=[item["city"] for item in destinations.values()],
        location_notices=location_notices,
    )


def load_advisor_preview(token, user_id):
    if not token:
        abort(400)

    serializer = URLSafeTimedSerializer(
        app.secret_key, salt=ADVISOR_PREVIEW_SALT
    )
    try:
        preview = serializer.loads(token, max_age=ADVISOR_PREVIEW_MAX_AGE)
    except BadData:
        abort(400)

    if not isinstance(preview, dict):
        abort(400)

    preview_owner = preview.get("user_id")
    if type(preview_owner) is not int:
        abort(400)
    if preview_owner != user_id:
        abort(403)

    destination = preview.get("destination")
    stops = preview.get("stops")
    if not isinstance(destination, dict) or not destination:
        abort(400)
    if not isinstance(stops, list) or not stops:
        abort(400)

    return preview


def save_destination(user_id, destination):
    insert = {
        "postgresql": postgresql_insert,
        "sqlite": sqlite_insert,
    }[db.engine.dialect.name]
    statement = insert(Destination.__table__).values(
        geoapify_place_id=destination["geoapify_place_id"],
        country_code=destination["country_code"],
        country=destination["country"],
        city=destination["city"],
        latitude=destination["latitude"],
        longitude=destination["longitude"],
        region=destination.get("region"),
        timezone=destination.get("timezone"),
        created_by=user_id,
    ).on_conflict_do_nothing(index_elements=["geoapify_place_id"])

    db.session.execute(statement)
    return db.session.scalars(
        db.select(Destination).filter_by(geoapify_place_id=destination["geoapify_place_id"])
    ).one()


def save_itinerary_draft(user_id, destination, stops, countries=None, destinations=()):
    try:
        saved_destination = save_destination(user_id, destination) if destination else None
        if saved_destination and not countries:
            countries = {saved_destination.country_code: saved_destination.country}
        itinerary = Itinerary(
            user_id=user_id,
            destination_id=saved_destination.id if saved_destination else None,
            title=saved_destination.city if saved_destination else ", ".join(countries.values())[:120],
            status="draft",
        )
        db.session.add(itinerary)
        db.session.flush()
        itinerary_id = itinerary.id
        trip_cities = {saved_destination.geoapify_place_id: saved_destination} if saved_destination else {}
        for item in destinations:
            key = item["geoapify_place_id"]
            if key not in trip_cities:
                trip_cities[key] = save_destination(user_id, item)
        db.session.add_all([
            ItineraryCity(itinerary_id=itinerary_id, destination_id=item.id)
            for item in trip_cities.values()
        ])
        db.session.add_all([
            ItineraryCountry(itinerary_id=itinerary_id, code=code, name=name)
            for code, name in countries.items()
        ])
        saved_stops = [
            ItineraryStop(
                itinerary_id=itinerary_id,
                provider=stop["provider"],
                place_id=stop["place_id"],
                day=stop["day"],
                position=stop["position"],
            )
            for stop in stops
        ]
        db.session.add_all(saved_stops)
        if destinations:
            db.session.flush()
            db.session.add_all([
                ItineraryStopLocation(
                    stop_id=saved.id, destination_id=trip_cities[stop["destination"]].id,
                    name=stop["name"], latitude=stop["latitude"], longitude=stop["longitude"],
                )
                for saved, stop in zip(saved_stops, stops)
            ])
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise

    return itinerary_id


def trip_token(salt):
    return URLSafeTimedSerializer(app.secret_key, salt=salt)


def read_trip_city(token):
    try:
        choice = trip_token("trip-city").loads(token or "", max_age=1800)
    except BadData:
        abort(400)
    if choice["user_id"] != get_current_user().id:
        abort(400)
    return choice["destination"]


def render_trip_start(*, data=None, countries=(), errors=None, message=None, status=200):
    data = data or {}
    return render_template(
        "trip_start.html", initial_countries=list(countries) or [data.get("country_code", "").upper()],
        errors=errors or {}, message=message,
    ), status, {"Cache-Control": "private, no-store"}


@app.get("/api/trip/catalog")
@login_required
def trip_catalog():
    codes = request.args.getlist("country")
    if any(not re.fullmatch("[A-Z]{2}", code) for code in codes):
        abort(400)
    try:
        catalog = api_client.trip_catalog(codes)
    except api_client.DestinationCatalogUnavailable:
        return jsonify(error="The destination list is temporarily unavailable. Try again."), 503
    return jsonify({("cities" if codes else "countries"): catalog}), 200, {"Cache-Control": "private, max-age=900"}


@app.get("/api/trip/resolve")
@login_required
def trip_resolve_city():
    city = request.args.get("city", "").strip()
    country = request.args.get("country", "")
    if not 1 <= len(city) <= 120 or not re.fullmatch("[A-Z]{2}", country):
        abort(400)
    try:
        choices = api_client.trip_city_choices(city, country)
    except api_client.DestinationNotFound:
        return jsonify(error="No matching city was found in that country. Choose another city."), 404
    except api_client.AdvisorProviderUnavailable:
        return jsonify(error="City lookup is temporarily unavailable. Try again."), 503
    return jsonify(choices=[
        {
            "city": choice["city"], "region": choice["region"], "country": choice["country"],
            "token": trip_token("trip-city").dumps({
                "user_id": get_current_user().id, "destination": choice,
            }),
        }
        for choice in choices
    ]), 200, {"Cache-Control": "private, no-store"}


@app.route("/itineraries", methods=["GET"])
@login_required
def itinerary_list():
    # Keep drafts that have countries but no city yet in the owner's list.
    trips = db.session.execute(
        db.select(Itinerary, Destination)
        .outerjoin(Destination, Itinerary.destination_id == Destination.id)
        .where(Itinerary.user_id == get_current_user().id)
        .order_by(Itinerary.id.desc())
    ).all()
    return render_template("itineraries.html", trips=trips), 200, {
        "Cache-Control": "private, no-store",
    }


@app.route("/itineraries", methods=["POST"])
@login_required
def itinerary_create():
    user_id = get_current_user().id
    intent = request.form.get("intent")

    countries = None
    destinations = ()
    if intent == "planner":
        codes = list(dict.fromkeys(request.form.getlist("country")))
        try:
            catalog = api_client.trip_catalog([])
        except api_client.DestinationCatalogUnavailable:
            return render_trip_start(countries=codes, message="The destination list is temporarily unavailable.", status=503)
        if not codes or any(code not in catalog for code in codes):
            return render_trip_start(countries=codes, message="Choose a country from the list.", status=400)
        destination = None
        countries = {code: catalog[code] for code in codes}
        stops = []
    elif intent == "advisor":
        preview = load_advisor_preview(request.form.get("preview_token"), user_id)
        destination = preview["destination"]
        stops = preview["stops"]
        countries = preview.get("countries")
        destinations = preview.get("destinations", ())
    elif intent == "manual":
        errors, data = validate_destination_request(request.form)
        if errors:
            return render_advisor(data, errors=errors, manual=True, status=400)
        try:
            destination = api_client.resolve_destination(
                data["city"], data["country_code"], data["region"],
            )
        except api_client.DestinationNotFound:
            return render_advisor(
                data, errors={"city": "No matching city was found in that country."},
                manual=True, status=400,
            )
        except api_client.DestinationAmbiguous:
            return render_advisor(
                data, errors={"region": "More than one city matched. Enter a region."},
                manual=True, status=400,
            )
        except api_client.AdvisorProviderUnavailable:
            return render_advisor(
                data, message="Destination lookup is temporarily unavailable. Try again.",
                manual=True, status=503,
            )
        stops = []
    else:
        abort(400)

    itinerary_id = save_itinerary_draft(user_id, destination, stops, countries, destinations)
    return redirect(url_for("itinerary_detail", itinerary_id=itinerary_id), code=303)


def itinerary_stops(itinerary_id):
    return db.session.scalars(
        db.select(ItineraryStop).filter_by(itinerary_id=itinerary_id)
        .order_by(ItineraryStop.day, ItineraryStop.position)
    ).all()


def itinerary_day_limit(start_date, end_date):
    return (end_date - start_date).days + 1 if start_date else 2**31 - 1


def itinerary_cities(itinerary):
    cities = db.session.scalars(
        db.select(Destination).join(ItineraryCity)
        .where(ItineraryCity.itinerary_id == itinerary.id)
        .order_by(ItineraryCity.id)
    ).all()
    if itinerary.destination_id is not None and all(city.id != itinerary.destination_id for city in cities):
        cities.insert(0, db.session.get(Destination, itinerary.destination_id))
    return cities


def itinerary_countries(itinerary, destination):
    countries = db.session.scalars(
        db.select(ItineraryCountry).filter_by(itinerary_id=itinerary.id)
        .order_by(ItineraryCountry.id)
    ).all()
    return {country.code: country.name for country in countries} or ({
        destination.country_code: destination.country,
    } if destination else {})


def itinerary_stop_locations(itinerary_id, day=None):
    statement = (
        db.select(ItineraryStop, ItineraryStopLocation)
        .outerjoin(ItineraryStopLocation)
        .where(ItineraryStop.itinerary_id == itinerary_id)
        .order_by(ItineraryStop.day, ItineraryStop.position)
    )
    if day is not None:
        statement = statement.where(ItineraryStop.day == day)
    return db.session.execute(statement).all()


def render_itinerary_detail(itinerary, *, errors=None, status=200):
    rows = itinerary_stop_locations(itinerary.id)
    cities = itinerary_cities(itinerary)
    by_id = {city.id: city for city in cities}
    destination = by_id.get(itinerary.destination_id)
    active_city = by_id.get(request.args.get("city_id", type=int), destination)
    return render_template(
        "itinerary.html",
        itinerary=itinerary,
        destination=destination,
        stops=[stop for stop, _ in rows],
        stop_names={stop.id: location.name for stop, location in rows if location},
        stop_cities={
            stop.id: by_id[location.destination_id] if location else destination
            for stop, location in rows
        },
        stop_categories=ADVISOR_INTERESTS,
        day_limit=itinerary_day_limit(itinerary.start_date, itinerary.end_date),
        planner={
            "countries": itinerary_countries(itinerary, destination),
            "cities": [
                {"id": city.id, "name": city.city, "country": city.country_code, "region": city.region}
                for city in cities
            ],
            "activeCity": active_city.id if active_city else None,
        },
        errors=errors or {},
        public_api_config={
            "geoapifyKey": app.config["GEOAPIFY_API_KEY"],
            "geoapifyTileUrl": app.config["GEOAPIFY_TILE_URL"],
        },
    ), status, {"Cache-Control": "private, no-store"}


def lock_itinerary_draft(itinerary):
    # Use the same row lock as draft edits and finalization on PostgreSQL and SQLite.
    dates = db.session.execute(
        db.update(Itinerary)
        .where(
            Itinerary.id == itinerary.id,
            Itinerary.user_id == get_current_user().id,
            Itinerary.status == "draft",
        )
        .values(updated_at=db.func.now())
        .returning(Itinerary.start_date, Itinerary.end_date, Itinerary.destination_id)
    ).one_or_none()
    if dates is None:
        db.session.rollback()
        abort(409)
    return dates


@app.post("/itineraries/<int:itinerary_id>/cities")
@login_required
def itinerary_add_city(itinerary_id):
    itinerary = owned_or_404(Itinerary, itinerary_id)
    if itinerary.status != "draft":
        abort(409)
    choice = read_trip_city(request.form.get("city_token"))
    primary = db.session.get(Destination, itinerary.destination_id) if itinerary.destination_id is not None else None
    if choice["country_code"] not in itinerary_countries(itinerary, primary):
        abort(400)

    try:
        draft = lock_itinerary_draft(itinerary)
        city = save_destination(get_current_user().id, choice)
        if all(existing.id != city.id for existing in itinerary_cities(itinerary)):
            db.session.add(ItineraryCity(itinerary_id=itinerary.id, destination_id=city.id))
        if draft.destination_id is None:
            itinerary.destination_id = city.id
        city_id = city.id
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise
    return redirect(url_for("itinerary_detail", itinerary_id=itinerary.id, city_id=city_id), code=303)


@app.get("/itineraries/<int:itinerary_id>/nearby")
@login_required
def itinerary_nearby(itinerary_id):
    itinerary = owned_or_404(Itinerary, itinerary_id)
    if itinerary.status != "draft":
        abort(409)
    city_id = request.args.get("city_id", type=int)
    category = request.args.get("category", "attractions")
    city = next((city for city in itinerary_cities(itinerary) if city.id == city_id), None)
    if city is None or category not in ADVISOR_INTERESTS:
        abort(400)
    try:
        places = api_client.cached_trip_lookup(
            ("nearby", city.id, category), 0,
            lambda: api_client.search_places(float(city.latitude), float(city.longitude), interests=(category,)),
        )
    except requests.RequestException:
        return jsonify(error="Nearby places are temporarily unavailable. Try again."), 503
    signer = trip_token("trip-stop")
    return jsonify(places=[
        {
            "name": place["name"], "address": place["address"],
            "token": signer.dumps({
                "itinerary_id": itinerary.id, "destination_id": city.id,
                "place_id": place["id"], "name": place["name"],
                "latitude": place["lat"], "longitude": place["lon"],
            }),
        }
        for place in places
    ]), 200, {"Cache-Control": "private, no-store"}


@app.get("/itineraries/<int:itinerary_id>/days/<int:day>/map")
@login_required
def itinerary_day_map(itinerary_id, day):
    itinerary = owned_or_404(Itinerary, itinerary_id)
    if not 1 <= day <= itinerary_day_limit(itinerary.start_date, itinerary.end_date):
        abort(404)
    rows = itinerary_stop_locations(itinerary.id, day)
    segments = []
    for _, group in groupby(rows, key=lambda row: row[1].destination_id if row[1] else itinerary.destination_id):
        points = []
        for stop, location in group:
            if location:
                coords = {"name": location.name, "lat": location.latitude, "lon": location.longitude}
            else:
                coords = api_client.cached_trip_lookup(
                    ("stop", stop.provider, stop.place_id), api_client.NEARBY_TTL,
                    lambda: api_client.get_place_coordinates(stop.provider, stop.place_id),
                )
            if coords:
                points.append({**coords, "stop_id": stop.id})
        if not points:
            continue
        route = None
        if len(points) > 1:
            key = ("route", tuple((point["lat"], point["lon"]) for point in points))
            route = api_client.cached_trip_lookup(key, api_client.NEARBY_TTL, lambda: api_client.get_walking_route(points))
        segments.append({"stops": points, "route": route})
    return jsonify(segments=segments), 200, {"Cache-Control": "private, no-store"}


@app.route("/itineraries/<int:itinerary_id>", methods=["GET", "POST"])
@login_required
def itinerary_detail(itinerary_id):
    itinerary = owned_or_404(Itinerary, itinerary_id)
    if request.method == "GET":
        return render_itinerary_detail(itinerary)

    if itinerary.status != "draft":
        abort(409)

    errors, fields = validate_itinerary_edit(request.form)
    if errors:
        return render_itinerary_detail(itinerary, errors=errors, status=400)

    day_limit = itinerary_day_limit(fields["start_date"], fields["end_date"])

    try:
        updated = db.session.execute(
            db.update(Itinerary)
            .where(
                Itinerary.id == itinerary_id,
                Itinerary.user_id == get_current_user().id,
                Itinerary.status == "draft",
            )
            .values(**fields),
            execution_options={"synchronize_session": False},
        )
        if updated.rowcount != 1:
            db.session.rollback()
            abort(409)

        stops = itinerary_stops(itinerary_id)
        try:
            order = validate_itinerary_stop_order(
                request.form, {str(stop.id) for stop in stops}, day_limit,
            )
        except ValueError as error:
            db.session.rollback()
            return render_itinerary_detail(
                itinerary, errors={"stops": str(error)}, status=400,
            )

        if any(order[str(stop.id)] != (stop.day, stop.position) for stop in stops):
            # Free both the old and requested slots before moving any stops into place.
            occupied_days = {stop.day for stop in stops}
            occupied_days.update(day for day, _ in order.values())
            temporary_day = next(
                day for day in range(1, len(occupied_days) + 2)
                if day not in occupied_days
            )

            for position, stop in enumerate(stops, start=1):
                stop.day = temporary_day
                stop.position = position
            db.session.flush()

            for stop in stops:
                stop.day, stop.position = order[str(stop.id)]

        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise

    return redirect(url_for("itinerary_detail", itinerary_id=itinerary_id), code=303)


@app.route("/itineraries/<int:itinerary_id>/stops", methods=["POST"])
@login_required
def itinerary_change_stops(itinerary_id):
    itinerary = owned_or_404(Itinerary, itinerary_id)
    if itinerary.status != "draft":
        abort(409)

    action = request.form.get("action")
    if action == "add":
        day = request.form.get("day", type=int)
        if day is None or not 1 <= day <= itinerary_day_limit(
            itinerary.start_date, itinerary.end_date,
        ):
            return render_itinerary_detail(
                itinerary, errors={"stop": "Choose a place and a valid itinerary day."}, status=400,
            )
        token = request.form.get("place_token")
        if token:
            try:
                place = trip_token("trip-stop").loads(token, max_age=1800)
            except BadData:
                return render_itinerary_detail(
                    itinerary, errors={"stop": "Refresh nearby places and choose the stop again."}, status=400,
                )
            if place["itinerary_id"] != itinerary.id:
                abort(400)
        else:
            # Accept a form opened in the previous single-city editor.
            place_id = request.form.get("place_id", "").strip()
            if not place_id or itinerary.destination_id is None:
                abort(400)
            try:
                old_place = api_client.get_place(api_client.GEOAPIFY, place_id)
            except requests.RequestException:
                return render_itinerary_detail(
                    itinerary, errors={"stop": "That place is temporarily unavailable. Try again."}, status=503,
                )
            if old_place is None:
                abort(400)
            place = {
                "place_id": old_place["id"], "name": old_place["name"],
                "latitude": old_place["lat"], "longitude": old_place["lon"],
                "destination_id": itinerary.destination_id,
            }
        reference = (api_client.GEOAPIFY, place["place_id"])
    elif action == "remove":
        stop_id = request.form.get("stop_id", type=int)
    else:
        abort(400)

    try:
        draft = lock_itinerary_draft(itinerary)
        stops = itinerary_stops(itinerary_id)
        if action == "add":
            if day > itinerary_day_limit(draft.start_date, draft.end_date):
                db.session.rollback()
                return render_itinerary_detail(
                    itinerary, errors={"stop": "Choose a day within the saved trip dates."}, status=400,
                )
            day_stops = [stop for stop in stops if stop.day == day]
            if any((stop.provider, stop.place_id) == reference for stop in day_stops):
                db.session.rollback()
                flash("That place is already on this day.")
                return redirect(url_for("itinerary_detail", itinerary_id=itinerary_id, city_id=place["destination_id"]), code=303)
            position = day_stops[-1].position + 1 if day_stops else 1
            stop = ItineraryStop(
                itinerary_id=itinerary_id, provider=reference[0], place_id=reference[1],
                day=day, position=position,
            )
            db.session.add(stop)
            db.session.flush()
            db.session.add(ItineraryStopLocation(
                stop_id=stop.id, destination_id=place["destination_id"], name=place["name"],
                latitude=place["latitude"], longitude=place["longitude"],
            ))
        else:
            selected = next((stop for stop in stops if stop.id == stop_id), None)
            if selected is None:
                db.session.rollback()
                abort(404)
            db.session.delete(selected)
            db.session.flush()
            for stop in stops:
                if stop.day == selected.day and stop.position > selected.position:
                    # Move in order so each destination slot is already free.
                    stop.position -= 1
                    db.session.flush()
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise

    flash("Stop added." if action == "add" else "Stop removed.")
    city_id = place["destination_id"] if action == "add" else request.args.get("city_id", type=int)
    return redirect(url_for("itinerary_detail", itinerary_id=itinerary_id, city_id=city_id), code=303)


@app.route("/itineraries/<int:itinerary_id>/actions", methods=["POST"])
@login_required
def itinerary_action(itinerary_id):
    itinerary = owned_or_404(Itinerary, itinerary_id)
    action = request.form.get("action")
    owned_plan = (
        Itinerary.id == itinerary.id,
        Itinerary.user_id == get_current_user().id,
    )

    if action == "finalize":
        if itinerary.destination_id is None:
            return render_itinerary_detail(
                itinerary, errors={"city": "Choose a city before finalizing your trip."}, status=409,
            )
        statement = (
            db.update(Itinerary)
            .where(*owned_plan, Itinerary.status == "draft")
            .values(status="finalized")
        )
    elif action == "delete":
        if request.form.get("confirm_delete") != "yes":
            return render_itinerary_detail(
                itinerary,
                errors={"delete": "Confirm that you want to delete this itinerary."},
                status=400,
            )
        statement = db.delete(Itinerary).where(*owned_plan)
    else:
        abort(400)

    try:
        result = db.session.execute(
            statement, execution_options={"synchronize_session": False},
        )
        if result.rowcount != 1:
            db.session.rollback()
            abort(409 if action == "finalize" else 404)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        raise

    if action == "finalize":
        flash("Itinerary finalized.")
        return redirect(url_for("itinerary_detail", itinerary_id=itinerary_id), code=303)

    flash("Itinerary deleted.")
    return redirect(url_for("itinerary_list"), code=303)


# ---------- content (from your API) --------------------------------
@app.route("/", methods=["GET"])
def home():
    featured_destinations = db.session.scalars(
        db.select(Destination)
        .where(Destination.is_featured.is_(True))
        .order_by(Destination.country, Destination.city, Destination.id)
    ).all()
    return render_template(
        "home.html", featured_destinations=featured_destinations,
        public_api_config={"wikimediaUrl": app.config["WIKIMEDIA_API_URL"]},
    )


@app.route("/search")
def search():
    city = request.args.get("city", "").strip()
    country = request.args.get("country", "").strip()
    public_api_config = {
        "geoapifyKey": app.config["GEOAPIFY_API_KEY"],
        "geoapifyTileUrl": app.config["GEOAPIFY_TILE_URL"],
        "geocodingUrl": app.config["GEOCODING_API_URL"],
        "forecastUrl": app.config["FORECAST_API_URL"],
        "wikimediaUrl": app.config["WIKIMEDIA_API_URL"],
        "unsplashAvailable": bool(app.config["UNSPLASH_ACCESS_KEY"]),
    }
    user = get_current_user()
    can_feature_destination = user is not None and user.role == "admin"
    destination = find_city_destination(city, country) if can_feature_destination else None
    return render_template(
        "results.html", city=city, country=country, public_api_config=public_api_config,
        can_feature_destination=can_feature_destination, destination=destination,
    )

@app.route("/destinations", methods=["GET"])
def destinations_page():
    featured_destinations = db.session.scalars(
        db.select(Destination)
        .where(Destination.is_featured.is_(True))
        .order_by(Destination.country, Destination.city, Destination.id)
    ).all()
    public_api_config = {
        "countriesNowUrl": app.config["COUNTRIESNOW_API_URL"],
        "wikimediaUrl": app.config["WIKIMEDIA_API_URL"],
    }
    return render_template(
        "destinations.html", featured_destinations=featured_destinations, public_api_config=public_api_config,
    )


@app.route("/api/destination-suggestions", methods=["GET"])
def destination_suggestions_api():
    field = request.args.get("field", "")
    query = request.args.get("q", "").strip()
    country = request.args.get("country", "").strip()

    if field not in {"country", "city"} or len(query) > 120 or len(country) > 120:
        abort(400)

    try:
        suggestions, correction = api_client.destination_suggestions(
            field, query, country
        )
    except api_client.DestinationCatalogUnavailable:
        response = jsonify(
            suggestions=[], correction=None, error="Suggestions are unavailable."
        )
        response.status_code = 503
    else:
        response = jsonify(suggestions=suggestions, correction=correction)

    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/places")
def places_api():
    try:
        latitude = float(request.args.get("lat", ""))
        longitude = float(request.args.get("lon", ""))
    except ValueError:
        return jsonify({"error": "Map coordinates are missing or invalid."}), 400

    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return jsonify({"error": "Map coordinates are outside the valid range."}), 400

    try:
        places = api_client.search_places(latitude, longitude)
    except requests.RequestException:
        app.logger.exception("Nearby places request failed")
        return jsonify({
            "error": "Nearby places are temporarily unavailable."
        }), 502

    return jsonify(places=[
        {**place, "detail_url": url_for("place_page", provider=place["provider"], place_id=place["id"])}
        for place in places
    ])

# Cache results so repeated searches for the same city don't use up the Unsplash quota.
@lru_cache(maxsize=256)
def fetch_unsplash_photo(query):
    response = requests.get(
        app.config["UNSPLASH_API_URL"],
        params={"query": query, "per_page": 1, "orientation": "landscape"},
        headers={"Authorization": f"Client-ID {app.config['UNSPLASH_ACCESS_KEY']}"},
        timeout=10,
    )
    response.raise_for_status()
    results = response.json().get("results", [])
    if not results:
        return None
    photo = results[0]
    return photo["urls"]["regular"], photo["user"]["name"], photo["user"]["links"]["html"]


@app.route("/api/unsplash")
@limiter.limit("30/minute")
def unsplash_api():
    query = request.args.get("query", "").strip()
    if not query or len(query) > 120:
        return jsonify({"error": "Enter a search query of at most 120 characters."}), 400

    if not app.config["UNSPLASH_ACCESS_KEY"]:
        return jsonify({"error": "Unsplash is not configured."}), 503

    try:
        photo = fetch_unsplash_photo(query.lower())
    except (requests.RequestException, KeyError, ValueError) as error:
        upstream = error.response if isinstance(error, requests.HTTPError) else None
        if upstream is not None and (
            upstream.status_code == 429
            or (upstream.status_code == 403 and upstream.headers.get("X-Ratelimit-Remaining") == "0")
        ):
            return jsonify({"error": "Unsplash rate limit reached."}), 429
        app.logger.warning("Unsplash request failed: %s", type(error).__name__)
        return jsonify({"error": "Photos are temporarily unavailable."}), 502

    if photo is None:
        return jsonify({"error": "No photo found."}), 404

    url, credit, credit_url = photo
    response = jsonify(url=url, credit=credit, creditUrl=credit_url)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/place/<provider>/<path:place_id>")
@limiter.limit("30/minute")
def place_page(provider, place_id):
    if provider not in PLACE_DETAIL_PROVIDERS:
        abort(404)

    check_in = request.args.get("check_in", request.args.get("checkin", "")).strip()
    check_out = request.args.get("check_out", request.args.get("checkout", "")).strip()
    city = request.args.get("city", "").strip()[:100]
    currency = request.args.get("currency", "USD").strip().upper()
    if not api_client.CURRENCY_PATTERN.fullmatch(currency):
        currency = "USD"

    adults = request.args.get("adults", type=int, default=2)
    if not (1 <= adults <= 4):
        adults = 2

    try:
        place = api_client.get_place(
            provider=provider,
            place_id=place_id,
            check_in=check_in,
            check_out=check_out,
            adults=adults,
            currency=currency,
        )
    except requests.RequestException:
        app.logger.warning("Place provider request failed", exc_info=True)
        abort(503, description="The place provider is currently unavailable.")
    except api_client.ProviderLookupUnavailable:
        abort(503, description="This place provider is not configured properly.")

    if place is None:
        if city:
            flash("Details for this place are not available.")
            return redirect(url_for("search", city=city))
        abort(404, description="Place not found.")

    user = get_current_user()
    is_favorite = user is not None and any(
        (favorite.provider, favorite.place_id) == (place["provider"], place["id"])
        for favorite in user.favorites
    )
    return render_template(
        "place.html", place=place, is_favorite=is_favorite,
        can_save=place["provider"] in app.config["ALLOWED_PROVIDERS"], city=city,
        check_in=check_in, check_out=check_out, adults=adults, currency=currency,
        public_api_config={
            "geoapifyKey": app.config["GEOAPIFY_API_KEY"],
            "geoapifyTileUrl": app.config["GEOAPIFY_TILE_URL"],
            "wikimediaUrl": app.config["WIKIMEDIA_API_URL"],
            "unsplashAvailable": bool(app.config["UNSPLASH_ACCESS_KEY"]),
        },
    )

# ===================================================================
# AUTHENTICATION  --  YOU BUILD THIS (sign-up, log-in, log-out, sessions)
# ===================================================================
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        errors, email = validate_signup(request.form)
        if errors:
            return render_template("signup.html", errors=errors, data={"email": email})
        existing = db.session.scalar(db.select(User).filter_by(normalized_email=email))
        if existing is not None:
            errors["email"] = "An account with this email already exists."
            return render_template("signup.html", errors=errors, data={"email": email})
        password = request.form.get("password", "")
        user = User(normalized_email=email,password_hash=generate_password_hash(password))
        try:
            db.session.add(user)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            errors["email"] = "An account with this email already exists."
            return render_template("signup.html", errors=errors, data={"email": email})
        session.clear()
        session["user_id"] = user.id
        session.permanent = True
        flash("Welcome! Your account has been created.")
        return redirect(url_for("home"))
    return render_template("signup.html", errors={}, data={})


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5/minute", methods=["POST"])
def login():
    if request.method == "POST":
        errors, email = validate_login(request.form)
        if errors:
            return render_template("login.html", errors=errors, data={"email": email})
        user = db.session.scalar(db.select(User).filter_by(normalized_email=email))
        password = request.form.get("password", "")
        if user is None or not check_password_hash(user.password_hash,password) or not user.is_active:
            errors["form"] = "Incorrect email or password."
            return render_template("login.html", errors=errors, data={"email": email})
        session.clear()
        session["user_id"] = user.id
        session.permanent = True
        flash("Welcome back!")
        return redirect(url_for("home"))
    return render_template("login.html", errors={}, data={})


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been logged out.")
    return redirect(url_for("home"))


# ---------- favorites (login required) -----------------------------
@app.route("/favorites")
@login_required
def favorites():
    user = get_current_user()
    
    # 1. Get the raw favorite database rows
    saved_favorites = db.session.scalars(
        db.select(Favorite).filter_by(user_id=user.id).order_by(Favorite.created_at.desc())
    ).all()
    
    # 2. Ask the API for the actual place details (name, type) when the provider still has them.
    #    Every favorite stays in the list: if details can't be loaded, a plain card is shown
    #    so the user can still remove it.
    full_favorites = []
    for fav in saved_favorites:
        place = None
        if fav.provider in PLACE_DETAIL_PROVIDERS:
            try:
                place = api_client.get_place(provider=fav.provider, place_id=fav.place_id)
            except (requests.RequestException, api_client.ProviderLookupUnavailable):
                app.logger.warning("Could not load favorite %s", fav.id)
        if isinstance(place, dict) and place.get("name"):
            full_favorites.append({
                "name": place["name"],
                "type": place.get("type"),
                "provider": fav.provider,
                "id": fav.place_id,
                "favorite_id": fav.id,
            })
        else:
            full_favorites.append({
                "name": f"Saved place ({fav.provider} · {fav.place_id})",
                "type": None,
                "provider": fav.provider,
                "id": fav.place_id,
                "favorite_id": fav.id,
            })

    return render_template(
        "favorites.html", 
        favorites=full_favorites, 
        detail_providers=PLACE_DETAIL_PROVIDERS,
    )


@app.route("/favorites/add", methods=["POST"])
@login_required
def favorites_add():
    provider = request.form.get("provider", "").strip().lower()
    place_id = request.form.get("place_id", "").strip()

    if provider not in app.config["ALLOWED_PROVIDERS"] or not place_id:
        abort(400, description="Invalid place reference.")

    try:
        reference = api_client.validate_favorite_reference(provider, place_id)
    except api_client.ProviderLookupUnavailable:
        abort(503, description="Saving favorites is temporarily unavailable.")

    if reference is None:
        abort(400, description="Invalid place reference.")

    canonical_provider, canonical_place_id = reference
    insert = {
        "postgresql": postgresql_insert,
        "sqlite": sqlite_insert,
    }[db.engine.dialect.name]

    statement = insert(Favorite.__table__).values(
        user_id=get_current_user().id,
        provider=canonical_provider,
        place_id=canonical_place_id,
    ).on_conflict_do_nothing(
        index_elements=["user_id", "provider", "place_id"],
    )

    db.session.execute(statement)
    db.session.commit()
    return redirect(url_for("favorites"))


@app.route("/favorites/<int:favorite_id>/remove", methods=["POST"])
@login_required
def favorites_remove(favorite_id):
    favorite = owned_or_404(Favorite, favorite_id)
    db.session.delete(favorite)
    db.session.commit()
    return redirect(url_for("favorites"))


if __name__ == "__main__":
    app.run(debug=True)
