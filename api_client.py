"""Place provider requests for nearby search, place details and favorites."""
import os
import re
from datetime import date

import requests

OVERPASS_API_URL = os.environ.get(
    "OVERPASS_API_URL", "https://overpass-api.de/api/interpreter"
)
NUITEE_API_KEY = os.environ.get("NUITEE_API_KEY", "")
NUITEE_API_URL = os.environ.get(
    "NUITEE_API_URL", "https://api.liteapi.travel/v3.0"
).rstrip("/")

# Provider names. They must match ALLOWED_PROVIDERS in app.py and the favorites table.
OVERPASS = "overpass"
NUITEE = "nuitee"

# Place IDs are checked against these patterns before any request is made.
# OSM IDs use a dash ("node-123") because a slash would break the /place/<provider>/<id> URL.
OSM_ID_PATTERN = re.compile(r"(node|way|relation)-([1-9][0-9]{0,15})")
NUITEE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,40}")
CURRENCY_PATTERN = re.compile(r"[A-Z]{3}")

# Nuitee requires a guest nationality for rates. A fixed default keeps prices consistent.
NUITEE_GUEST_NATIONALITY = "US"
MAX_STAY_NIGHTS = 30

# Every provider returns places in this same shape, so templates never need to
# know which provider a place came from.
PLACE_DEFAULTS = {
    "provider": "",
    "id": "",
    "name": "",
    "type": "",
    "description": "",
    "details": "",
    "address": "",
    "hours": "",
    "phone": "",
    "website": "",
    "photo": "",
    "photo_credit": "",
    "rating": None,
    "stars": None,
    "price": None,       # {"amount", "currency", "check_in", "check_out"} or None
    "url": "",
    "source": "",        # credit shown on the page
    "lat": None,
    "lon": None,
}


class ProviderLookupUnavailable(Exception):
    """The place provider could not be queried."""


def _make_place(**fields):
    """Return a place with every key present, so callers never hit a missing key."""
    place = dict(PLACE_DEFAULTS)
    place.update(fields)
    return place


def _safe_url(value):
    """Return the URL only if it is a plain http(s) link (blocks javascript: links)."""
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    return ""


def _strip_tags(text):
    """Remove HTML tags from provider text and collapse extra whitespace."""
    if not isinstance(text, str):
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


# ---------- shared place lookup (used by the route and by favorites) ----------
def get_place(provider, place_id, check_in=None, check_out=None, adults=2, currency="USD"):
    """Return one place in the shared shape, or None if it does not exist.

    Raises requests.RequestException or ProviderLookupUnavailable when the
    provider cannot be reached, so callers can tell "missing" from "down".
    """
    if provider == OVERPASS:
        return _get_overpass_place(place_id)
    if provider == NUITEE:
        return _get_nuitee_place(place_id, check_in, check_out, adults, currency)
    return None


def validate_favorite_reference(provider, place_id):
    """Return a canonical reference or None for an invalid or missing place."""
    try:
        place = get_place(provider, place_id)
    except (requests.RequestException, ProviderLookupUnavailable):
        raise ProviderLookupUnavailable from None
    if place is None:
        return None
    return place["provider"], place["id"]


# ---------- Overpass (OpenStreetMap) ----------
def _run_overpass(query):
    """Send one Overpass query and return its list of elements."""
    response = requests.post(
        OVERPASS_API_URL,
        data={"data": query},
        timeout=20,
    )
    response.raise_for_status()

    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("elements"), list):
        raise requests.RequestException("Overpass returned an unexpected response.")
    if data.get("remark"):
        raise requests.RequestException("Overpass could not complete the query.")
    return data["elements"]


def _osm_element_to_place(element):
    """Turn one Overpass element into the shared place shape, or None if unusable."""
    if not isinstance(element, dict):
        return None
    element_type = element.get("type")
    element_id = element.get("id")
    if (
        element_type not in ("node", "way", "relation")
        or type(element_id) is not int
        or element_id <= 0
    ):
        return None
    tags = element.get("tags", {})
    if not isinstance(tags, dict):
        return None
    name = tags.get("name")
    if not name:
        return None

    place_type = "Place to visit"
    if tags.get("amenity") in ("restaurant", "cafe", "bar"):
        place_type = tags["amenity"].replace("_", " ").title()
    elif tags.get("tourism"):
        place_type = tags["tourism"].replace("_", " ").title()
    elif tags.get("historic"):
        place_type = "Historic place"
    elif tags.get("leisure"):
        place_type = tags["leisure"].replace("_", " ").title()

    address = ""
    if tags.get("addr:street"):
        address = tags["addr:street"]
        if tags.get("addr:housenumber"):
            address = tags["addr:housenumber"] + " " + address

    details = []
    if tags.get("cuisine"):
        details.append("Cuisine: " + tags["cuisine"].replace(";", ", "))
    if tags.get("opening_hours"):
        details.append("Hours: " + tags["opening_hours"])
    if address:
        details.append(address)

    center = element.get("center", {})
    return _make_place(
        provider=OVERPASS,
        id=f"{element_type}-{element_id}",
        name=name,
        type=place_type,
        description=tags.get("description", ""),
        details=" · ".join(details),
        address=address,
        hours=tags.get("opening_hours", ""),
        phone=tags.get("phone") or tags.get("contact:phone") or "",
        website=_safe_url(tags.get("website") or tags.get("contact:website")),
        url=f"https://www.openstreetmap.org/{element_type}/{element_id}",
        source="OpenStreetMap contributors",
        lat=element.get("lat", center.get("lat")),
        lon=element.get("lon", center.get("lon")),
    )


def search_places(latitude, longitude):
    """Find named attractions, food, and lodging within 1.2 km using up to 12 elements."""
    query = f"""
    [out:json][timeout:15];
    (
      nwr(around:1200,{latitude},{longitude})["tourism"~"attraction|museum|viewpoint|gallery|zoo|theme_park"];
      nwr(around:1200,{latitude},{longitude})["historic"];
      nwr(around:1200,{latitude},{longitude})["leisure"~"park|garden"];
      nwr(around:1200,{latitude},{longitude})["amenity"~"restaurant|cafe|bar"];
      nwr(around:1200,{latitude},{longitude})["tourism"~"hotel|guest_house|hostel"];
    );
    out center 12;
    """
    places = []
    for element in _run_overpass(query):
        place = _osm_element_to_place(element)
        if place is not None:
            places.append(place)
    return places


def _get_overpass_place(place_id):
    match = OSM_ID_PATTERN.fullmatch(place_id or "")
    if not match:
        return None
    kind, number = match.groups()  # both are validated, so safe to put in the query
    elements = _run_overpass(f"[out:json][timeout:15]; {kind}(id:{number}); out center tags;")
    if not elements:
        return None
    return _osm_element_to_place(elements[0])


# ---------- Nuitee (hotels) ----------
def _nuitee_request(method, path, **options):
    """Call Nuitee with the server-side key. Returns parsed JSON, or None on a 404."""
    if not NUITEE_API_KEY:
        raise ProviderLookupUnavailable
    response = requests.request(
        method,
        f"{NUITEE_API_URL}{path}",
        headers={"X-API-Key": NUITEE_API_KEY, "Accept": "application/json"},
        timeout=10,
        **options,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    try:
        return response.json()
    except ValueError:
        raise requests.RequestException("Nuitee returned an unreadable response.") from None


def _valid_stay(check_in, check_out):
    """Return (check_in, check_out) as ISO strings if the stay is valid, else (None, None)."""
    try:
        start = date.fromisoformat(check_in)
        end = date.fromisoformat(check_out)
    except (TypeError, ValueError):
        return None, None
    nights = (end - start).days
    if start < date.today() or not 1 <= nights <= MAX_STAY_NIGHTS:
        return None, None
    return start.isoformat(), end.isoformat()


def _get_nuitee_price(hotel_id, check_in, check_out, adults, currency):
    """Return the cheapest offer for the stay, or None. A price failure never breaks the page."""
    try:
        result = _nuitee_request("POST", "/hotels/rates", json={
            "hotelIds": [hotel_id],
            "occupancies": [{"adults": adults}],
            "currency": currency,
            "guestNationality": NUITEE_GUEST_NATIONALITY,
            "checkin": check_in,
            "checkout": check_out,
        })
    except (requests.RequestException, ProviderLookupUnavailable):
        return None

    entries = result.get("data") if isinstance(result, dict) else None
    if not isinstance(entries, list):
        return None

    offers = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for room_type in entry.get("roomTypes") or []:
            rate = room_type.get("offerRetailRate") if isinstance(room_type, dict) else None
            if isinstance(rate, dict) and isinstance(rate.get("amount"), (int, float)):
                offers.append((rate["amount"], rate.get("currency") or currency))
    if not offers:
        return None

    amount, found_currency = min(offers)
    return {
        "amount": amount,
        "currency": found_currency,
        "check_in": check_in,
        "check_out": check_out,
    }


def _get_nuitee_place(hotel_id, check_in, check_out, adults, currency):
    if not NUITEE_ID_PATTERN.fullmatch(hotel_id or ""):
        return None

    result = _nuitee_request("GET", "/data/hotel", params={"hotelId": hotel_id})
    hotel = result.get("data") if isinstance(result, dict) else None
    if not isinstance(hotel, dict) or not hotel.get("name"):
        return None

    # TODO: confirm these field names against your own Postman response for /data/hotel.
    location = hotel.get("location") if isinstance(hotel.get("location"), dict) else {}
    photo = hotel.get("main_photo") or hotel.get("thumbnail") or ""
    images = hotel.get("hotelImages")
    if not photo and isinstance(images, list) and images and isinstance(images[0], dict):
        photo = images[0].get("urlHd") or images[0].get("url") or ""

    address = ", ".join(
        part for part in (hotel.get("address"), hotel.get("city")) if isinstance(part, str) and part
    )

    # Look up a price only when the stay is valid and the visitor chose dates.
    price = None
    start, end = _valid_stay(check_in, check_out)
    if start:
        adults = adults if isinstance(adults, int) and 1 <= adults <= 4 else 2
        currency = currency if CURRENCY_PATTERN.fullmatch(currency or "") else "USD"
        price = _get_nuitee_price(hotel_id, start, end, adults, currency)

    return _make_place(
        provider=NUITEE,
        id=hotel_id,
        name=hotel["name"],
        type="Hotel",
        description=_strip_tags(hotel.get("hotelDescription")),
        address=address,
        photo=_safe_url(photo),
        photo_credit="Photo via Nuitee",
        rating=hotel.get("rating"),
        stars=hotel.get("starRating") or hotel.get("stars"),
        price=price,
        source="Nuitee",
        lat=location.get("latitude", hotel.get("latitude")),
        lon=location.get("longitude", hotel.get("longitude")),
    )