"""Place provider requests for nearby search, place details and favorites."""
import os
import re
import json
import logging
import unicodedata
import time
from collections import OrderedDict
from datetime import date
from threading import Lock
from time import monotonic

import requests

# --- OVERPASS CONFIG (Merged) ---
# Your fallback list combined with their endpoint
OVERPASS_API_URLS = [
    os.environ.get("OVERPASS_API_URL", "https://overpass-api.de/api/interpreter"),
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter"
]

NUITEE_API_KEY = os.environ.get("NUITEE_API_KEY", "")
NUITEE_API_URL = os.environ.get("NUITEE_API_URL", "https://api.liteapi.travel/v3.0").rstrip("/")

# Provider names
OVERPASS = "overpass"
NUITEE = "nuitee"

# ID Patterns
# Allow any number, so IDs starting with 0 or very long IDs work
OSM_ID_PATTERN = re.compile(r"(node|way|relation)-(\d+)")
NUITEE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,40}")
CURRENCY_PATTERN = re.compile(r"[A-Z]{3}")

NUITEE_GUEST_NATIONALITY = "US"
MAX_STAY_NIGHTS = 30

PLACE_DEFAULTS = {
    "provider": "", "id": "", "name": "", "type": "", "description": "",
    "details": "", "address": "", "hours": "", "phone": "", "website": "",
    "photo": "", "photo_credit": "", "rating": None, "stars": None,
    "price": None, "url": "", "source": "", "lat": None, "lon": None,
}

# --- DESTINATION CATALOG CONFIG (From your branch) ---
COUNTRIES_NOW_URL = "https://countriesnow.space/api/v0.1/countries"
CATALOG_TTL = 24 * 60 * 60
CATALOG_MAX_AGE = 7 * CATALOG_TTL
CATALOG_RETRY_DELAY = 60

_catalog_lock = Lock()
_catalog = None
_catalog_loaded_at = 0.0
_catalog_retry_at = 0.0
_cache_logger = logging.getLogger("brom_el_ard.requests")

class DestinationCatalogUnavailable(Exception):
    """No usable destination catalog is available."""

class ProviderLookupUnavailable(Exception):
    """The place provider could not be queried."""

def _log_cache(cache, event, started=None):
    record = {"cache": cache, "event": event}
    if started is not None:
        record["provider_ms"] = round((monotonic() - started) * 1000)
    _cache_logger.info(json.dumps(record))

def _normalize_name(value):
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    folded = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(folded.split())

def _fetch_destination_catalog():
    response = requests.get(COUNTRIES_NOW_URL, timeout=(2, 3))
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("error") or not isinstance(payload.get("data"), list):
        raise ValueError("Unexpected destination catalog response.")

    countries, cities_by_country, country_codes = {}, {}, {}
    for row in payload["data"]:
        if not isinstance(row, dict): continue
        display_name = row.get("country")
        cities = row.get("cities")
        if not isinstance(display_name, str) or not isinstance(cities, list): continue
        country_key = _normalize_name(display_name)
        if not country_key: continue
        countries.setdefault(country_key, display_name.strip())
        city_index = cities_by_country.setdefault(country_key, {})
        for city in cities:
            if isinstance(city, str) and (city_key := _normalize_name(city)):
                city_index.setdefault(city_key, city.strip())
        iso2 = row.get("iso2")
        if isinstance(iso2, str) and len(iso2.strip()) == 2:
            country_codes[iso2.strip().casefold()] = country_key

    if not countries or not any(cities_by_country.values()):
        raise ValueError("The destination catalog is empty.")
    return countries, cities_by_country, country_codes

def _get_destination_catalog():
    global _catalog, _catalog_loaded_at, _catalog_retry_at
    with _catalog_lock:
        now = monotonic()
        if _catalog is not None and now - _catalog_loaded_at < CATALOG_TTL:
            _log_cache("destination_catalog", "hit")
            return _catalog
        if now >= _catalog_retry_at:
            _log_cache("destination_catalog", "miss")
            started = now
            try:
                updated = _fetch_destination_catalog()
            except (requests.RequestException, ValueError):
                _catalog_retry_at = monotonic() + CATALOG_RETRY_DELAY
                _log_cache("destination_catalog", "refresh_failed", started)
            else:
                _catalog = updated
                _catalog_loaded_at = monotonic()
                _catalog_retry_at = 0.0
                _log_cache("destination_catalog", "refreshed", started)
                return _catalog
        if _catalog is not None and monotonic() - _catalog_loaded_at < CATALOG_MAX_AGE:
            _log_cache("destination_catalog", "stale_hit")
            return _catalog
    raise DestinationCatalogUnavailable

def _one_edit_away(left, right):
    if left == right or abs(len(left) - len(right)) > 1: return False
    if len(left) == len(right):
        mismatches = [i for i, (a, b) in enumerate(zip(left, right)) if a != b]
        if len(mismatches) == 1: return True
        if len(mismatches) != 2: return False
        first, second = mismatches
        return second == first + 1 and left[first] == right[second] and left[second] == right[first]
    shorter, longer = sorted((left, right), key=len)
    first = next((i for i, (a, b) in enumerate(zip(shorter, longer)) if a != b), len(shorter))
    return shorter[first:] == longer[first + 1:]

def destination_suggestions(field, query, country=""):
    query = _normalize_name(query)
    country_key = _normalize_name(country)
    if len(query) < 2 or (field == "city" and not country_key): return [], None
    countries, cities_by_country, country_codes = _get_destination_catalog()
    if field == "city":
        names = cities_by_country.get(country_codes.get(country_key, country_key), {})
    else:
        names = countries
        if query in country_codes and query not in countries: return [countries[country_codes[query]]], None
    prefixes, nearby, exact = [], [], names.get(query)
    for key, display in names.items():
        if key == query: continue
        if key.startswith(query): prefixes.append((key, display))
        if len(query) >= 4 and _one_edit_away(query, key): nearby.append((key, display))
    prefix_keys = {key for key, _ in prefixes}
    matches = ([exact] if exact else []) + [display for _, display in sorted(prefixes)] + [display for key, display in sorted(nearby) if key not in prefix_keys]
    correction = nearby[0][1] if exact is None and len(nearby) == 1 else None
    return matches[:5], correction

# --- SHARED PLACE LOGIC ---
def _make_place(**fields):
    place = dict(PLACE_DEFAULTS)
    place.update(fields)
    return place

def _safe_url(value):
    if isinstance(value, str) and value.startswith(("http://", "https://")): return value
    return ""

def _strip_tags(text):
    if not isinstance(text, str): return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()

def get_place(provider, place_id, check_in=None, check_out=None, adults=2, currency="USD"):
    if provider == OVERPASS: return _get_overpass_place(place_id)
    if provider == NUITEE: return _get_nuitee_place(place_id, check_in, check_out, adults, currency)
    return None

def validate_favorite_reference(provider, place_id):
    try:
        place = get_place(provider, place_id)
    except (requests.RequestException, ProviderLookupUnavailable):
        raise ProviderLookupUnavailable from None
    if place is None: return None
    return place["provider"], place["id"]

# --- OVERPASS (Merged: Adrian's helper + your retry logic) ---
def _run_overpass(query):
    """Send one Overpass query (with your retry fallback) and return its elements."""
    last_exception = None
    for url in OVERPASS_API_URLS:
        for attempt in range(3):
            try:
                print(f"Trying {url} (Attempt {attempt + 1})...")
                response = requests.post(
                    url,
                    data={"data": query},
                    timeout=10,
                    headers={"User-Agent": "BromElArd/1.0 (travel discovery app)"},
                )
                if response.status_code in (502, 503):
                    print(f"Server {url} is busy. Waiting 3 seconds...")
                    time.sleep(3)
                    continue
                
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict) or not isinstance(data.get("elements"), list):
                    raise requests.RequestException("Overpass returned an unexpected response.")
                if data.get("remark"):
                    raise requests.RequestException("Overpass could not complete the query.")
                return data["elements"]
            except (requests.RequestException, ValueError) as e:
                print(f"Error with {url}: {e}")
                if attempt == 2:
                    print(f"Giving up on {url}, moving to next server.")
                    break
                time.sleep(2)
    raise requests.RequestException("All Overpass API servers failed after multiple retries.")

def _osm_element_to_place(element):
    if not isinstance(element, dict): return None
    element_type = element.get("type")
    element_id = element.get("id")
    if element_type not in ("node", "way", "relation") or type(element_id) is not int or element_id <= 0: return None
    tags = element.get("tags", {})
    if not isinstance(tags, dict): return None
    name = tags.get("name")
    if not name: return None

    place_type = "Place to visit"
    if tags.get("amenity") in ("restaurant", "cafe", "bar"): place_type = tags["amenity"].replace("_", " ").title()
    elif tags.get("tourism"): place_type = tags["tourism"].replace("_", " ").title()
    elif tags.get("historic"): place_type = "Historic place"
    elif tags.get("leisure"): place_type = tags["leisure"].replace("_", " ").title()

    address = ""
    if tags.get("addr:street"):
        address = tags["addr:street"]
        if tags.get("addr:housenumber"): address = tags["addr:housenumber"] + " " + address

    details = []
    if tags.get("cuisine"): details.append("Cuisine: " + tags["cuisine"].replace(";", ", "))
    if tags.get("opening_hours"): details.append("Hours: " + tags["opening_hours"])
    if address: details.append(address)

    center = element.get("center", {})
    return _make_place(
        provider=OVERPASS, id=f"{element_type}-{element_id}", name=name, type=place_type,
        description=tags.get("description", ""), details=" · ".join(details), address=address,
        hours=tags.get("opening_hours", ""), phone=tags.get("phone") or tags.get("contact:phone") or "",
        website=_safe_url(tags.get("website") or tags.get("contact:website")),
        url=f"https://www.openstreetmap.org/{element_type}/{element_id}",
        source="OpenStreetMap contributors", lat=element.get("lat", center.get("lat")), lon=element.get("lon", center.get("lon"))
    )

NEARBY_RADIUS = 1200
NEARBY_SCOPE = "attractions-food-lodging"
NEARBY_TTL = 10 * 60
NEARBY_MAX_ENTRIES = 256

_nearby_lock = Lock()
_nearby_cache = OrderedDict()

def search_places(latitude, longitude):
    key = (latitude, longitude, NEARBY_RADIUS, NEARBY_SCOPE)
    with _nearby_lock:
        cached = _nearby_cache.get(key)
        if cached is not None:
            expires_at, places = cached
            if monotonic() < expires_at:
                _nearby_cache.move_to_end(key)
                _log_cache("nearby_places", "hit")
                return places
            del _nearby_cache[key]

    _log_cache("nearby_places", "miss")
    started = monotonic()
    try:
        places = _fetch_nearby_places(latitude, longitude, NEARBY_RADIUS)
    except Exception:
        _log_cache("nearby_places", "fetch_failed", started)
        raise

    with _nearby_lock:
        _nearby_cache[key] = (monotonic() + NEARBY_TTL, places)
        _nearby_cache.move_to_end(key)
        if len(_nearby_cache) > NEARBY_MAX_ENTRIES:
            _nearby_cache.popitem(last=False)

    _log_cache("nearby_places", "fetched", started)
    return places

def _fetch_nearby_places(latitude, longitude, radius):
    """Find nearby places using Geoapify (fast and reliable)."""
    geoapify_key = os.environ.get("GEOAPIFY_API_KEY", "")
    if not geoapify_key:
        raise requests.RequestException("Geoapify API key is not configured.")

    url = "https://api.geoapify.com/v2/places"
    
    params = {
        "categories": "tourism.attraction,tourism.sights,catering.restaurant,catering.cafe,accommodation.hotel",
        "filter": f"circle:{longitude},{latitude},{radius}",
        "limit": 12,
        "apiKey": geoapify_key,
    }

    try:
        response = requests.get(url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as e:
        print(f"Geoapify request failed: {e}")
        raise

    places = []
    for feature in data.get("features", []):
        properties = feature.get("properties", {})
        name = properties.get("name")
        if not name:
            continue

        # Extract the OSM ID so it works with ALLOWED_PROVIDERS=overpass
        raw = properties.get("datasource", {}).get("raw", {})
        osm_type = raw.get("osm_type")  # Geoapify sends "n", "w", or "r"
        osm_id = raw.get("osm_id")      # e.g. 123456

        if not osm_type or not osm_id:
            continue # Skip if we can't link to the details page

        # Translate Geoapify's short type to the full word Overpass expects
        type_map = {"n": "node", "w": "way", "r": "relation"}
        full_osm_type = type_map.get(osm_type, osm_type)

        place_id = f"{full_osm_type}-{osm_id}"
        provider = "overpass" 

        # Determine place type
        categories = properties.get("categories", [])
        place_type = "Place to visit"
        if any("restaurant" in c for c in categories): place_type = "Restaurant"
        elif any("cafe" in c for c in categories): place_type = "Cafe"
        elif any("hotel" in c for c in categories): place_type = "Hotel"
        elif any("museum" in c for c in categories): place_type = "Museum"
        elif any("attraction" in c or "sights" in c for c in categories): place_type = "Attraction"

        details = []
        if properties.get("address_line2"):
            details.append(properties["address_line2"])

        coords = feature.get("geometry", {}).get("coordinates", [])
        lon = coords[0] if len(coords) > 0 else None
        lat = coords[1] if len(coords) > 1 else None

        places.append(_make_place(
            provider=provider,
            id=place_id,
            name=name,
            type=place_type,
            details=" · ".join(details),
            url=f"https://www.openstreetmap.org/{osm_type}/{osm_id}",
            source="Geoapify",
            lat=lat,
            lon=lon,
        ))

    return places

def _get_overpass_place(place_id):
    # Allow any valid OSM ID format like node-123, way-123, relation-123
    match = re.match(r"(node|way|relation)-(\d+)", place_id or "")
    if not match: 
        return None
    
    kind, number = match.groups()
    
    # Query Overpass using the specific element ID
    query = f"[out:json][timeout:15]; {kind}(id:{number}); out center tags;"
    
    try:
        elements = _run_overpass(query)
    except requests.RequestException as e:
        # If Overpass fails or times out, we raise the error so the app shows a 503
        raise e
        
    if not elements: 
        return None
        
    return _osm_element_to_place(elements[0])

# --- NUITEE (From Adrian's branch) ---
def _nuitee_request(method, path, **options):
    if not NUITEE_API_KEY: raise ProviderLookupUnavailable
    response = requests.request(
        method, f"{NUITEE_API_URL}{path}",
        headers={"X-API-Key": NUITEE_API_KEY, "Accept": "application/json"},
        timeout=10, **options,
    )
    if response.status_code == 404: return None
    response.raise_for_status()
    try: return response.json()
    except ValueError: raise requests.RequestException("Nuitee returned an unreadable response.") from None

def _valid_stay(check_in, check_out):
    try:
        start = date.fromisoformat(check_in)
        end = date.fromisoformat(check_out)
    except (TypeError, ValueError): return None, None
    nights = (end - start).days
    if start < date.today() or not 1 <= nights <= MAX_STAY_NIGHTS: return None, None
    return start.isoformat(), end.isoformat()

def _get_nuitee_price(hotel_id, check_in, check_out, adults, currency):
    try:
        result = _nuitee_request("POST", "/hotels/rates", json={
            "hotelIds": [hotel_id], "occupancies": [{"adults": adults}],
            "currency": currency, "guestNationality": NUITEE_GUEST_NATIONALITY,
            "checkin": check_in, "checkout": check_out,
        })
    except (requests.RequestException, ProviderLookupUnavailable): return None
    entries = result.get("data") if isinstance(result, dict) else None
    if not isinstance(entries, list): return None
    offers = []
    for entry in entries:
        if not isinstance(entry, dict): continue
        for room_type in entry.get("roomTypes") or []:
            rate = room_type.get("offerRetailRate") if isinstance(room_type, dict) else None
            if isinstance(rate, dict) and isinstance(rate.get("amount"), (int, float)):
                offers.append((rate["amount"], rate.get("currency") or currency))
    if not offers: return None
    amount, found_currency = min(offers)
    return {"amount": amount, "currency": found_currency, "check_in": check_in, "check_out": check_out}

def _get_nuitee_place(hotel_id, check_in, check_out, adults, currency):
    if not NUITEE_ID_PATTERN.fullmatch(hotel_id or ""): return None
    result = _nuitee_request("GET", "/data/hotel", params={"hotelId": hotel_id})
    hotel = result.get("data") if isinstance(result, dict) else None
    if not isinstance(hotel, dict) or not hotel.get("name"): return None
    location = hotel.get("location") if isinstance(hotel.get("location"), dict) else {}
    photo = hotel.get("main_photo") or hotel.get("thumbnail") or ""
    images = hotel.get("hotelImages")
    if not photo and isinstance(images, list) and images and isinstance(images[0], dict):
        photo = images[0].get("urlHd") or images[0].get("url") or ""
    address = ", ".join(part for part in (hotel.get("address"), hotel.get("city")) if isinstance(part, str) and part)
    
    price = None
    start, end = _valid_stay(check_in, check_out)
    if start:
        adults = adults if isinstance(adults, int) and 1 <= adults <= 4 else 2
        currency = currency if CURRENCY_PATTERN.fullmatch(currency or "") else "USD"
        price = _get_nuitee_price(hotel_id, start, end, adults, currency)

    return _make_place(
        provider=NUITEE, id=hotel_id, name=hotel["name"], type="Hotel",
        description=_strip_tags(hotel.get("hotelDescription")), address=address,
        photo=_safe_url(photo), photo_credit="Photo via Nuitee", rating=hotel.get("rating"),
        stars=hotel.get("starRating") or hotel.get("stars"), price=price, source="Nuitee",
        lat=location.get("latitude", hotel.get("latitude")), lon=location.get("longitude", hotel.get("longitude"))
    )