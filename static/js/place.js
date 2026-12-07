// Runs on the place details page (place.html). The server already printed the
// place's facts, so this file only adds the map, a photo when the server had none,
// and the check-in / check-out form for hotels.

import { apiConfig } from "./modules/config.js";

const UNSPLASH_API = apiConfig.unsplashUrl;
const UNSPLASH_KEY = apiConfig.unsplashKey;
const WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php";
const GEOAPIFY_KEY = apiConfig.geoapifyKey;
const GEOAPIFY_TILE_URL = apiConfig.geoapifyTileUrl;

// Elements from place.html (ids to agree with teammate 1).
const mapBox = document.getElementById("map");              // has data-lat, data-lon, data-name
const photoBox = document.getElementById("place-photo");    // has data-name, data-context (optional)
const photoCredit = document.getElementById("photo-credit");
const stayForm = document.getElementById("stay-form");      // hotels only, may not exist
const checkInInput = document.getElementById("check-in");
const checkOutInput = document.getElementById("check-out");

const MAX_STAY_NIGHTS = 30;


// ---------- Page setup ----------

// Starts the page: map first, then the photo, then the stay form.
function BuildPage() {
    // Stop if none of this page's elements exist.
    if (!mapBox && !photoBox && !stayForm) {
        return;
    }

    // Each step is independent, so one failure never blocks the others.
    try {
        const data = readPlaceData();
        if (data) {
            showPlaceMap(data.lat, data.lon, data.name);
        }
    } catch (error) {
        console.error("Could not draw the map:", error);
    }
    loadPlacePhoto().catch(error => {
        console.error("Could not load the place photo:", error);
    });
    try {
        setupStayForm();
    } catch (error) {
        console.error("Could not set up the stay form:", error);
    }
}


// Reads the place's coordinates and name from the data attributes in the HTML.
function readPlaceData() {
    if (!mapBox) {
        return null;
    }
    const latValue = mapBox.dataset.lat;
    const lonValue = mapBox.dataset.lon;
    const name = (mapBox.dataset.name || "").trim();
    if (!latValue || !lonValue) {
        return null;
    }
    const lat = Number(latValue);
    const lon = Number(lonValue);
    if (!Number.isFinite(lat) || lat < -90 || lat > 90) {
        return null;
    }
    if (!Number.isFinite(lon) || lon < -180 || lon > 180) {
        return null;
    }
    return { lat, lon, name };
}

// ---------- Map ----------

// Draws the map centered on the place, with one marker and a popup with its name.
function showPlaceMap(lat, lon, name) {
    if (!mapBox) {
        return;
    }
    // Check that Leaflet is available.
    if (typeof L === "undefined") {
        mapBox.textContent = "The map is not available right now.";
        return;
    }
    // Check that the Geoapify key and tile URL are both configured.
    if (!GEOAPIFY_KEY || !GEOAPIFY_TILE_URL) {
        mapBox.textContent = "The map is not available right now.";
        return;
    }
    const map = L.map(mapBox).setView([lat, lon], 15);
    L.tileLayer(`${GEOAPIFY_TILE_URL}?apiKey=${GEOAPIFY_KEY}`, {
        maxZoom: 20,
        attribution:
            'Powered by <a href="https://www.geoapify.com/" target="_blank" rel="noopener noreferrer">Geoapify</a> | &copy; OpenStreetMap contributors'
    }).addTo(map);
    // Build the popup from a DOM element so the place name is never read as HTML.
    const popupText = document.createElement("strong");
    popupText.textContent = name || "Selected place";
    L.marker([lat, lon])
        .addTo(map)
        .bindPopup(popupText)
        .openPopup();
}


// ---------- Photo ----------

// Looks for a photo only when the server didn't supply one.
async function loadPlacePhoto() {
    if (!photoBox) return;
    if (photoBox.querySelector("img")) return;

    const name = (photoBox.dataset.name || "").trim();
    const context = (photoBox.dataset.context || "").trim();
    if (!name) return;

    // 1. Try Wikimedia first
    let photo = await getWikimediaImage(name, context);

    // 2. If Wikimedia failed, try Unsplash!
    if (!photo) {
        photo = await getUnsplashImage(`${name} ${context}`.trim());
    }

    // 3. Show the photo if we got one
    if (photo) {
        renderPlacePhoto(photo, name);
    }
}

async function getUnsplashImage(query) {
    if (!UNSPLASH_KEY) return null;
    try {
        const response = await fetch(`/api/unsplash?query=${encodeURIComponent(query)}`);
        if (!response.ok) return null;
        const data = await response.json();
        if (!data.url) return null;
        return {
            url: data.url,
            creditText: data.credit ? `Photo by ${data.credit} on Unsplash` : ""
        };
    } catch (error) {
        console.warn("Could not load an Unsplash photo.", error);
        return null;
    }
}


// Finds a Commons photo for the place. Only accepts a result whose file title
// contains the place's name (case-insensitive); anything else is a wrong photo,
// and a wrong photo is worse than no photo.
async function getWikimediaImage(name, context) {
    const searchText = `${name} ${context}`.trim();
    const searchParameters = new URLSearchParams();
    searchParameters.set("action", "query");
    searchParameters.set("generator", "search");
    searchParameters.set("gsrsearch", searchText);
    searchParameters.set("gsrnamespace", "6");
    searchParameters.set("gsrlimit", "5");
    searchParameters.set("prop", "imageinfo");
    searchParameters.set("iiprop", "url");
    searchParameters.set("iiurlwidth", "600");
    searchParameters.set("format", "json");
    searchParameters.set("origin", "*");

    try {
        const response = await fetch(`${WIKIMEDIA_API}?${searchParameters}`);
        if (!response.ok) {
            return null;
        }
        const data = await response.json();
        const pages = data.query && data.query.pages;
        if (!pages) {
            return null;
        }

        // Wikimedia's result order is not relevance order. Sort by the "index"
        // field, which is the search rank, before picking the best match.
        const ranked = Object.values(pages)
            .filter(page => typeof page.index === "number")
            .sort((a, b) => a.index - b.index);

        const wantedName = name.toLowerCase();
        for (const page of ranked) {
            const title = typeof page.title === "string" ? page.title : "";
            if (!title.toLowerCase().includes(wantedName)) {
                continue;
            }
            const thumbnail = page.imageinfo?.[0]?.thumburl;
            if (thumbnail) {
                return {
                    url: thumbnail,
                    creditText: "Photo: Wikimedia Commons"
                };
            }
        }
    } catch (error) {
        console.warn(`Could not load a photo for ${name}.`, error);
    }
    return null;
}


// Puts the photo in the page with its credit.
function renderPlacePhoto(photo, name) {
    if (!photoBox || !photo) {
        return;
    }

    // Save the original placeholder in case the image fails to load.
    const placeholder = Array.from(
        photoBox.childNodes,
        node => node.cloneNode(true)
    );

    const previousCredit = photoCredit ? photoCredit.textContent : "";

    const image = document.createElement("img");
    image.src = photo.url;
    image.alt = `Photo of ${name}`;
    image.loading = "lazy";
    image.className = "place-photo-img";

    image.onerror = function () {
        // The image URL failed: restore the original placeholder.
        photoBox.replaceChildren(...placeholder);
        if (photoCredit) {
            photoCredit.textContent = previousCredit;
        }
    };
    photoBox.replaceChildren(image);
    if (photoCredit) {
        photoCredit.textContent = photo.creditText || "";
    }
}


// ---------- Hotel stay form ----------

// Today's date as YYYY-MM-DD from local parts (never toISOString — it uses UTC).
function todayISO() {
    const now = new Date();
    const year = now.getFullYear();
    const month = String(now.getMonth() + 1).padStart(2, "0");
    const day = String(now.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
}


// Adds `days` to a YYYY-MM-DD string and returns the new YYYY-MM-DD (local).
function addDays(isoDate, days) {
    const parts = isoDate.split("-").map(Number);
    const date = new Date(parts[0], parts[1] - 1, parts[2]);
    date.setDate(date.getDate() + days);
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
}


// Helps the visitor pick valid dates. The server checks them again, so this is only
// a convenience.
function setupStayForm() {
    if (!stayForm || !checkInInput || !checkOutInput) {
        return;
    }
    const today = todayISO();
    // Check-in cannot be earlier than today.
    checkInInput.min = today;

    // The live region must exist in the HTML from the start so screen readers
    // announce it. We don't create it here — if teammate 1 hasn't added it yet,
    // validation messages still work visually, just without announcement.
    const messageBox = stayForm.querySelector(".stay-form-message");

    function showMessage(text) {
        if (messageBox) {
            messageBox.textContent = text;
        }
    }

    // Updates the allowed check-out dates whenever check-in changes.
    function updateCheckoutLimits() {
        const checkIn = checkInInput.value;
        if (!checkIn) {
            checkOutInput.removeAttribute("min");
            checkOutInput.removeAttribute("max");
            return;
        }
        const nextDay = addDays(checkIn, 1);
        const latest = addDays(checkIn, MAX_STAY_NIGHTS);
        checkOutInput.min = nextDay;
        checkOutInput.max = latest;
        const checkOut = checkOutInput.value;
        if (checkOut && (checkOut < nextDay || checkOut > latest)) {
            checkOutInput.value = "";
        }
    }

    checkInInput.addEventListener("change", updateCheckoutLimits);
    if (checkInInput.value) {
        updateCheckoutLimits();
    }

    stayForm.addEventListener("submit", event => {
        const checkIn = checkInInput.value;
        const checkOut = checkOutInput.value;
        showMessage("");
        if (!checkIn || !checkOut) {
            event.preventDefault();
            showMessage("Please choose both a check-in and a check-out date.");
            return;
        }
        if (checkIn < todayISO()) {
            event.preventDefault();
            showMessage("Check-in cannot be earlier than today.");
            return;
        }
        if (checkOut <= checkIn) {
            event.preventDefault();
            showMessage("Check-out must be after check-in.");
            return;
        }
        const nights = Math.round(
            (new Date(checkOut) - new Date(checkIn)) /
            (1000 * 60 * 60 * 24)
        );
        if (nights > MAX_STAY_NIGHTS) {
            event.preventDefault();
            showMessage(`Stays are limited to ${MAX_STAY_NIGHTS} nights.`);
        }
    });
}

// Run the page setup.
BuildPage();