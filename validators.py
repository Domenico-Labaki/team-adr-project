"""Server-side validation for sign-up and log-in."""
import re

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


def validate_advisor_request(form):
    data = {
        "city": form.get("city", "").strip(),
        "country_code": form.get("country_code", "").strip().upper(),
        "region": form.get("region", "").strip(),
        "day_count": form.get("day_count", "").strip(),
        "interests": tuple(dict.fromkeys(form.getlist("interests"))),
    }
    errors = {}

    if not data["city"] or len(data["city"]) > 120:
        errors["city"] = "Enter a city name of up to 120 characters."
    if not re.fullmatch(r"[A-Z]{2}", data["country_code"]):
        errors["country_code"] = "Enter a two-letter country code, such as LB."
    if len(data["region"]) > 120:
        errors["region"] = "Enter a region of up to 120 characters."
    if data["day_count"] not in {str(day) for day in range(1, ADVISOR_MAX_DAYS + 1)}:
        errors["day_count"] = f"Choose between 1 and {ADVISOR_MAX_DAYS} days."
    if set(data["interests"]) - ADVISOR_INTERESTS.keys():
        errors["interests"] = "Choose interests from the list."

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
