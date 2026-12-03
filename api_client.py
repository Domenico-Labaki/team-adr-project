"""Place provider requests for nearby search and favorites."""
import json
import logging
import os
import unicodedata
from collections import OrderedDict
from threading import Lock
from time import monotonic
from urllib import response
import time  

import requests

# Use a list of Overpass servers for fallback
OVERPASS_API_URLS = [
    os.environ.get("OVERPASS_API_URL", "https://overpass-api.de/api/interpreter"),
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter"
]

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
    if (
        not isinstance(payload, dict)
        or payload.get("error")
        or not isinstance(payload.get("data"), list)
    ):
        raise ValueError("Unexpected destination catalog response.")

    countries = {}
    cities_by_country = {}
    country_codes = {}

    for row in payload["data"]:
        if not isinstance(row, dict):
            continue
        display_name = row.get("country")
        cities = row.get("cities")
        if not isinstance(display_name, str) or not isinstance(cities, list):
            continue

        country_key = _normalize_name(display_name)
        if not country_key:
            continue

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
    if left == right or abs(len(left) - len(right)) > 1:
        return False

    if len(left) == len(right):
        mismatches = [i for i, (a, b) in enumerate(zip(left, right)) if a != b]
        if len(mismatches) == 1:
            return True
        if len(mismatches) != 2:
            return False
        first, second = mismatches
        return (
            second == first + 1
            and left[first] == right[second]
            and left[second] == right[first]
        )

    shorter, longer = sorted((left, right), key=len)
    first = next(
        (i for i, (a, b) in enumerate(zip(shorter, longer)) if a != b),
        len(shorter),
    )
    return shorter[first:] == longer[first + 1:]


def destination_suggestions(field, query, country=""):
    query = _normalize_name(query)
    country_key = _normalize_name(country)
    if len(query) < 2 or (field == "city" and not country_key):
        return [], None

    countries, cities_by_country, country_codes = _get_destination_catalog()
    if field == "city":
        names = cities_by_country.get(
            country_codes.get(country_key, country_key), {}
        )
    else:
        names = countries
        if query in country_codes and query not in countries:
            return [countries[country_codes[query]]], None

    prefixes = []
    nearby = []
    exact = names.get(query)

    for key, display in names.items():
        if key == query:
            continue
        if key.startswith(query):
            prefixes.append((key, display))
        if len(query) >= 4 and _one_edit_away(query, key):
            nearby.append((key, display))

    prefix_keys = {key for key, _ in prefixes}
    matches = ([exact] if exact else []) + [
        display for _, display in sorted(prefixes)
    ] + [
        display for key, display in sorted(nearby) if key not in prefix_keys
    ]
    correction = nearby[0][1] if exact is None and len(nearby) == 1 else None
    return matches[:5], correction


class ProviderLookupUnavailable(Exception):
    """The place provider could not be queried."""


def validate_favorite_reference(provider, place_id):
    raise ProviderLookupUnavailable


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


# Change the top of api_client.py to use Geoapify
GEOAPIFY_API_KEY = os.environ.get("GEOAPIFY_API_KEY", "")
GEOAPIFY_PLACES_URL = "https://api.geoapify.com/v2/places"

# ... (keep all the catalog and destination_suggestions code exactly as it is) ...


def _fetch_nearby_places(latitude, longitude, radius):
    """Find named attractions, food, and lodging within 1.2 km using Overpass."""
    query = f"""
    [out:json][timeout:25];
    (
      nwr(around:{radius},{latitude},{longitude})["tourism"~"attraction|museum|viewpoint|gallery|zoo|theme_park"];
      nwr(around:{radius},{latitude},{longitude})["historic"];
      nwr(around:{radius},{latitude},{longitude})["leisure"~"park|garden"];
      nwr(around:{radius},{latitude},{longitude})["amenity"~"restaurant|cafe|bar"];
      nwr(around:{radius},{latitude},{longitude})["tourism"~"hotel|guest_house|hostel"];
    );
    out center;
    """

    # Try the main server first, then the coffee instance.
    # We will retry each server a few times before moving on.
    servers = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.private.coffee/api/interpreter"
    ]

    for url in servers:
        for attempt in range(3):  # Try each server up to 3 times
            try:
                print(f"Trying {url} (Attempt {attempt + 1})...")
                response = requests.post(
                    url,
                    data={"data": query},
                    timeout=(5, 30),  # 5s connect, 30s read
                    headers={"User-Agent": "BromElArd/1.0 (travel discovery app)"},
                )
                
                # If the server is busy (502) or times out, we wait and retry
                if response.status_code == 502 or response.status_code == 503:
                    print(f"Server {url} is busy. Waiting 3 seconds...")
                    time.sleep(3)
                    continue  # Try again
                
                response.raise_for_status()
                data = response.json()

                if not isinstance(data, dict) or not isinstance(data.get("elements"), list):
                    raise requests.RequestException("Overpass returned an unexpected response.")
                
                # If we got here, it worked!
                return _parse_overpass_data(data)

            except (requests.RequestException, ValueError) as e:
                print(f"Error with {url}: {e}")
                if attempt == 2:  # If this was the last try for this server
                    print(f"Giving up on {url}, moving to next server.")
                    break  # Break out of the retry loop, go to next server
                time.sleep(2)  # Wait before retrying

    # If we get here, all servers and retries failed
    raise requests.RequestException("All Overpass API servers failed after multiple retries.")

def _parse_overpass_data(data):
    """Helper function to convert Overpass JSON to our place list."""
    places = []
    for element in data["elements"][:12]:
        if not isinstance(element, dict):
            continue
        element_type = element.get("type")
        element_id = element.get("id")
        if (
            element_type not in ("node", "way", "relation")
            or type(element_id) is not int
            or element_id <= 0
        ):
            continue
        place_id = f"{element_type}/{element_id}"
        tags = element.get("tags", {})
        name = tags.get("name")
        if not name:
            continue

        place_type = "Place to visit"
        if tags.get("amenity") in ("restaurant", "cafe", "bar"):
            place_type = tags["amenity"].replace("_", " ").title()
        elif tags.get("tourism"):
            place_type = tags["tourism"].replace("_", " ").title()
        elif tags.get("historic"):
            place_type = "Historic place"
        elif tags.get("leisure"):
            place_type = tags["leisure"].replace("_", " ").title()

        details = []
        if tags.get("cuisine"):
            details.append("Cuisine: " + tags["cuisine"].replace(";", ", "))
        if tags.get("opening_hours"):
            details.append("Hours: " + tags["opening_hours"])
        if tags.get("addr:street"):
            address = tags["addr:street"]
            if tags.get("addr:housenumber"):
                address = tags["addr:housenumber"] + " " + address
            details.append(address)

        center = element.get("center", {})
        latitude_value = element.get("lat", center.get("lat"))
        longitude_value = element.get("lon", center.get("lon"))
        places.append({
            "id": place_id,
            "name": name,
            "type": place_type,
            "details": " · ".join(details),
            "url": f"https://www.openstreetmap.org/{place_id}",
            "lat": latitude_value,
            "lon": longitude_value,
        })
    return places