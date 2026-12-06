"""Server-side validation for application forms."""
import json
import re
from datetime import date

EMAIL = re.compile(r"^[\w.+-]+@[\w-]+\.[\w.-]+$")

# Use the account schema's email limit and the same password limit on both forms.
MAX_EMAIL_LENGTH = 254
MAX_PASSWORD_LENGTH = 128


def validate_signup(form):
    errors = {}
    email = form.get("email", "").strip().lower()
    password = form.get("password", "")
    confirm = form.get("confirm", "")
    if email == "":
        errors["email"] = "Email is required."
    # Enforce the email column's length before checking its format.
    elif len(email) > MAX_EMAIL_LENGTH:
        errors["email"] = f"Email must be at most {MAX_EMAIL_LENGTH} characters."
    elif not EMAIL.match(email):
        errors["email"] = "Enter a valid email address."
    if password == "":
        errors["password"] = "Password is required."
    elif len(password) < 6:
        errors["password"] = "Password must be at least 6 characters."
    # Bound both password fields before account creation.
    elif len(password) > MAX_PASSWORD_LENGTH:
        errors["password"] = f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    if confirm == "":
        errors["confirm"] = "Please confirm your password."
    elif len(confirm) > MAX_PASSWORD_LENGTH:
        errors["confirm"] = f"Confirmation must be at most {MAX_PASSWORD_LENGTH} characters."
    elif confirm != password:
        errors["confirm"] = "Passwords do not match."
    return errors, email


def validate_login(form):
    errors = {}
    email = form.get("email", "").strip().lower()
    password = form.get("password", "")
    if email == "":
        errors["email"] = "Email is required."
    # Apply the signup field limits before looking up or verifying login credentials.
    elif len(email) > MAX_EMAIL_LENGTH:
        errors["email"] = f"Email must be at most {MAX_EMAIL_LENGTH} characters."
    if password == "":
        errors["password"] = "Password is required."
    elif len(password) > MAX_PASSWORD_LENGTH:
        errors["password"] = f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    return errors, email


ADVISOR_INTERESTS = {
    "attractions": "Attractions",
    "food": "Food",
    "lodging": "Lodging",
}
ADVISOR_MAX_DAYS = 5
ADVISOR_MAX_STOPS_PER_DAY = 4
ADVISOR_MAX_CITIES = ADVISOR_MAX_DAYS * ADVISOR_MAX_STOPS_PER_DAY
ADVISOR_MESSAGE_LIMIT = 1000


def validate_destination_request(form):
    data = {
        "city": form.get("city", "").strip(),
        "country_code": form.get("country_code", "").strip().upper(),
        "region": form.get("region", "").strip(),
    }
    errors = {}

    if not data["city"] or len(data["city"]) > 120:
        errors["city"] = "Enter a city name of up to 120 characters."
    if not re.fullmatch(r"[A-Z]{2}", data["country_code"]):
        errors["country_code"] = "Enter a two-letter country code, such as LB."
    if len(data["region"]) > 120:
        errors["region"] = "Enter a region of up to 120 characters."

    return errors, data


def validate_advisor_request(form):
    errors, data = validate_destination_request(form)
    data["day_count"] = form.get("day_count", "").strip()
    data["interests"] = tuple(dict.fromkeys(form.getlist("interests")))

    if data["day_count"] not in {str(day) for day in range(1, ADVISOR_MAX_DAYS + 1)}:
        errors["day_count"] = f"Choose between 1 and {ADVISOR_MAX_DAYS} days."
    if set(data["interests"]) - ADVISOR_INTERESTS.keys():
        errors["interests"] = "Choose interests from the list."

    return errors, data


def validate_advisor_filters(form):
    data = {
        "traveler_message": form.get("traveler_message", "").strip(),
        "countries": list(dict.fromkeys(form.getlist("countries"))),
        "cities": [],
        "day_count": form.get("day_count", "").strip(),
        "interests": list(dict.fromkeys(form.getlist("interests"))),
        "history": [],
    }
    errors = {}
    if len(data["traveler_message"]) > ADVISOR_MESSAGE_LIMIT:
        errors["traveler_message"] = "Keep your message to 1,000 characters."
        data["traveler_message"] = data["traveler_message"][:ADVISOR_MESSAGE_LIMIT]
    if data["day_count"] and data["day_count"] not in {str(day) for day in range(1, ADVISOR_MAX_DAYS + 1)}:
        errors["day_count"] = f"Choose between 1 and {ADVISOR_MAX_DAYS} days."
    if set(data["interests"]) - ADVISOR_INTERESTS.keys():
        errors["interests"] = "Choose interests from the list."
    if len(data["countries"]) > ADVISOR_MAX_CITIES or any(
        not re.fullmatch("[A-Z]{2}", code) for code in data["countries"]
    ):
        errors["countries"] = "Choose countries from the list that fit within your trip."

    try:
        cities = [json.loads(value) for value in form.getlist("cities")]
        if len(cities) > ADVISOR_MAX_CITIES or any(
            not isinstance(pair, list) or len(pair) != 2
            or not all(isinstance(value, str) for value in pair)
            or pair[0] not in data["countries"] or not 1 <= len(pair[1].strip()) <= 120
            for pair in cities
        ):
            raise ValueError
        data["cities"] = list(dict.fromkeys((code, name.strip()) for code, name in cities))
    except ValueError:
        errors["cities"] = "Choose cities from the selected countries."

    history = form.get("traveler_history", "")
    if data["traveler_message"] and history and len(history) <= 1400:
        try:
            parsed = json.loads(history)
            if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
                data["history"] = parsed[-4:]
        except ValueError:
            pass
    return errors, data


def validate_advisor_suggestion(payload, day_count, candidates):
    days = payload.get("days") if isinstance(payload, dict) else None
    if not isinstance(days, list) or len(days) != day_count:
        raise ValueError("Incorrect number of days.")

    seen = set()
    preview = []
    for day_number, day in enumerate(days, start=1):
        if (
            not isinstance(day, dict)
            or type(day.get("day")) is not int
            or day["day"] != day_number
        ):
            raise ValueError("Invalid day ordering.")

        stops = day.get("stops")
        if not isinstance(stops, list) or not 1 <= len(stops) <= ADVISOR_MAX_STOPS_PER_DAY:
            raise ValueError("Invalid stop count.")

        ordered_stops = []
        for position, stop in enumerate(stops, start=1):
            ref = stop.get("candidate_ref") if isinstance(stop, dict) else None
            if not isinstance(ref, str) or ref not in candidates or ref in seen:
                raise ValueError("Unknown or repeated candidate reference.")

            seen.add(ref)
            place = candidates[ref]
            ordered_stops.append({
                "provider": place["provider"],
                "place_id": place["id"],
                "name": place["name"],
                "category": place["type"],
                "day": day_number,
                "position": position,
            })

        preview.append({"day": day_number, "stops": ordered_stops})

    return preview


def validate_itinerary_edit(form):
    title = form.get("title", "").strip()
    notes = form.get("notes", "").strip()
    start = form.get("start_date", "").strip()
    end = form.get("end_date", "").strip()
    start_date = end_date = None
    errors = {}

    if not title or len(title) > 120:
        errors["title"] = "Enter a title of up to 120 characters."
    if len(notes) > 4000:
        errors["notes"] = "Keep notes to 4,000 characters or fewer."
    if "status" in form:
        errors["status"] = "Use the separate action to change the itinerary status."

    if start or end:
        try:
            start_date = date.fromisoformat(start)
            end_date = date.fromisoformat(end)
        except ValueError:
            errors["dates"] = "Enter two valid dates or leave both blank."
        else:
            if end_date < start_date:
                errors["dates"] = "The end date must be on or after the start date."

    return errors, {
        "title": title,
        "notes": notes or None,
        "start_date": start_date,
        "end_date": end_date,
    }


def validate_itinerary_stop_order(form, owned_stop_ids, day_limit):
    stop_ids = form.getlist("stop_id")
    days = form.getlist("day")
    positions = form.getlist("position")

    if (
        len(stop_ids) != len(owned_stop_ids)
        or set(stop_ids) != owned_stop_ids
        or len(days) != len(stop_ids)
        or len(positions) != len(stop_ids)
    ):
        raise ValueError("Submit each stop in this itinerary exactly once.")

    order = {}
    positions_by_day = {}

    for stop_id, day_text, position_text in zip(stop_ids, days, positions):
        if not all(
            re.fullmatch(r"[1-9][0-9]{0,9}", value)
            for value in (day_text, position_text)
        ):
            raise ValueError("Days and positions must be positive whole numbers.")

        day, position = int(day_text), int(position_text)
        if day > day_limit or position > len(stop_ids):
            raise ValueError("A stop falls outside the itinerary's days or positions.")

        order[stop_id] = (day, position)
        positions_by_day.setdefault(day, []).append(position)

    for slots in positions_by_day.values():
        if sorted(slots) != list(range(1, len(slots) + 1)):
            raise ValueError("Positions on each day must start at 1 and have no gaps or duplicates.")

    return order
