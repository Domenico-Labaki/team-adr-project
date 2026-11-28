// Runs on the destinations page. It shows photos for the featured cards and
// lets the user browse countries and their cities.

import { apiConfig } from "./modules/config.js";

const COUNTRIESNOW_API = apiConfig.countriesNowUrl;
const WIKIMEDIA_API = apiConfig.wikimediaUrl;
const UNSPLASH_API = apiConfig.unsplashUrl;
const UNSPLASH_KEY = apiConfig.unsplashKey;

const featuredGrid = document.getElementById("featured-grid");
const countryFilter = document.getElementById("country-filter");
const countryList = document.getElementById("country-list");
const cityHeading = document.getElementById("city-heading");
const cityList = document.getElementById("city-list");
const showMoreButton = document.getElementById("show-more");
const statusBox = document.getElementById("browse-status");

const CITIES_PER_BATCH = 24;

let countries = [];        // every country with its cities, loaded once
let selectedCountry = "";  // name of the country the user clicked
let shownCities = 0;       // how many cities of that country are on screen


// Starts the page: featured photos first, then the country list.
async function BuildPage() {
    if (!countryList || !countryFilter || !showMoreButton || !statusBox || !cityHeading || !cityList) {
        return;
    }
    showMoreButton.hidden = true;
    try {
        loadFeaturedPhotos().catch(error => {
            console.error("Could not load featured photos:", error);
        });
        await loadCountries();
        showCountries(countries);
        countryFilter.addEventListener("input", filterCountries);
        showMoreButton.addEventListener("click", showCities);
    } catch (error) {
        console.error("Error building destinations page:", error);
    }
}

// Shows a short message (loading, error, ...) in the status area.
function setMessage(text) {
    statusBox.textContent = text;
    statusBox.hidden = !text;
}


// ---------- Featured cards ----------

// Adds a photo to every featured card.
async function loadFeaturedPhotos() {
    if (!featuredGrid) {
        return;
    }
    const cards = featuredGrid.querySelectorAll(".featured-card");
    for (const card of cards) {
        const city = card.dataset.city;
        const country = card.dataset.country;
        const imageArea = card.querySelector(".featured-image");
        const creditLine = card.querySelector(".featured-credit");
        if (!city || !country || !imageArea || !creditLine) {
            continue;
        }
        try {
            const photo = await getCityImage(city, country);
            if (!photo) {
                continue;
            }
            const image = document.createElement("img");
            image.src = photo.url;
            image.alt = `Photo of ${city}, ${country}`;
            image.loading = "lazy";
            // Add the image to the card.
            imageArea.appendChild(image);
            // Create a clickable photo credit.
            if (photo.creditUrl) {
                const creditLink = document.createElement("a");
                creditLink.href = photo.creditUrl;
                creditLink.textContent = photo.creditText;
                creditLink.target = "_blank";
                creditLink.rel = "noopener noreferrer";
                creditLine.replaceChildren(creditLink);
            } else {
                    creditLine.textContent = photo.creditText;
                }
        } catch (error) {
            console.error(`Could not load photo for ${city}, ${country}:`, error);
        }
    }
}

// Finds a photo for one city: Wikimedia first, Unsplash second.
async function getCityImage(city, country) {
    const wikimediaImage = await getWikimediaImage(city, country);
    if (wikimediaImage) {
        return wikimediaImage;
    }
    const unsplashImage = await getUnsplashImage(city, country);
    if (unsplashImage) {
        return unsplashImage;
    }
    return null;
}

async function getWikimediaImage(city, country) {
    const searchParameters = new URLSearchParams();
    searchParameters.set("action", "query");
    searchParameters.set("generator", "search");
    searchParameters.set("gsrsearch", `${city} ${country} landmark attraction`.trim());
    searchParameters.set("gsrlimit", "3");
    searchParameters.set("prop", "pageimages");
    searchParameters.set("pithumbsize", "600");
    searchParameters.set("format", "json");
    searchParameters.set("origin", "*");
    try {
        const response = await fetch(`${WIKIMEDIA_API}?${searchParameters}`);
        if (!response.ok) {
            return null;
        }
        const data = await response.json();
        if (!data.query || !data.query.pages) {
            return null;
        }
        for (const pageId in data.query.pages) {
            const page = data.query.pages[pageId];
            if (page.thumbnail && page.thumbnail.source) {
                return {
                    url: page.thumbnail.source,
                    creditText: "Photo: Wikipedia / Wikimedia Commons",
                    creditUrl: ""
                };
            }
        }
    } catch (error) {
        console.warn(`Could not load a Wikimedia photo for ${city}.`, error);
    }
    return null;
}

// Finds a city photo on Unsplash.
async function getUnsplashImage(city, country) {
    if (!UNSPLASH_KEY) {
        return null;
    }
    try {
        const url = new URL(UNSPLASH_API);
        // Add the search parameters.
        url.searchParams.set("query", `${city} ${country}`);
        url.searchParams.set("per_page", "1");
        url.searchParams.set("orientation", "landscape");
        const response = await fetch(url, {
            headers: {
                "Authorization": `Client-ID ${UNSPLASH_KEY}`,
                "Accept-Version": "v1"
            }
        });
        if (!response.ok) {
            throw new Error("Unsplash request failed.");
        }
        const result = await response.json();
        if (!result.results || result.results.length === 0) {
            return null;
        }
        const photo = result.results[0];
        const imageUrl = photo.urls?.regular;
        const photographer = photo.user?.name;
        const profileUrl = photo.user?.links?.html;
        if (!imageUrl || !photographer || !profileUrl) {
            return null;
        }
        const creditUrl = new URL(profileUrl);
        creditUrl.searchParams.set("utm_source", "brom_el_ard");
        creditUrl.searchParams.set("utm_medium", "referral");
        return {
            url: imageUrl,
            creditText: `Photo by ${photographer} on Unsplash`,
            creditUrl: creditUrl.toString()
        };
    } catch (error) {
        console.error("Error fetching Unsplash image:", error);
        return null;
    }  
}

// ---------- Countries ----------

// Downloads the countries (with their cities) from CountriesNow.
async function loadCountries() {
    setMessage("Loading countries...");
    try {
        const response = await fetch(COUNTRIESNOW_API);
        if (!response.ok) {
            throw new Error("Countries API request failed.");
        }
        const result = await response.json();
        if (result.error || !Array.isArray(result.data)) {
            throw new Error("Countries API returned an invalid response.");
        }
        const loaded = [];
        for (const item of result.data) {
            if (typeof item.country !== "string") continue;
            const name = item.country.trim();
            if (name === "") continue;
            // Clean the cities and remove duplicates, ignoring upper/lower case.
            const cityNames = Array.isArray(item.cities) ? item.cities : [];
            const seen = new Set();
            const cities = [];
            for (const city of cityNames) {
                if (typeof city !== "string") continue;
                const cleanCity = city.trim();
                const key = cleanCity.toLowerCase();
                if (cleanCity === "" || seen.has(key)) continue;
                seen.add(key);
                cities.push(cleanCity);
            }
            loaded.push({ name: name, cities: cities });
        }
        // Sort the countries A to Z. The cities are sorted later, when a country is clicked.
        loaded.sort((a, b) => a.name.localeCompare(b.name, "en"));
        countries = loaded;
        setMessage("");
    } catch (error) {
        console.error("Error loading countries:", error);
        setMessage("Unable to load countries. Please try again later.");
        throw error; 
    }
}

// Builds the list of countries on the left.
function showCountries(list) {
    countryList.textContent = "";
    if (list.length === 0) {
        countryList.textContent = "No matches";
        return;
    }
    list.forEach(country => {
        const button = document.createElement("button");
        button.textContent = country.name;
        button.classList.add("country-item"); // for styling
        if (country.name === selectedCountry) {
            button.classList.add("selected");
            button.setAttribute("aria-current", "true");
        }
        button.addEventListener("click", () => {
            chooseCountry(country.name);
        });
        countryList.appendChild(button);
    });
}

// Hides the countries that don't match what the user typed.
function filterCountries() {
    const searchText = countryFilter.value.trim().toLowerCase();
    const filteredCountries = countries.filter(country =>
        country.name.toLowerCase().includes(searchText)
    );
    showCountries(filteredCountries);
}

// ---------- Cities ----------

// Called when the user clicks a country.
function chooseCountry(name) {
    selectedCountry = name;
    shownCities = 0;
    cityHeading.textContent = `Cities in ${name}`;
    const countryButtons = countryList.querySelectorAll(".country-item");
    countryButtons.forEach(button => {
        // Remove the selected state from all buttons.
        button.classList.remove("selected");
        button.removeAttribute("aria-current");
        // Mark the newly selected country.
        if (button.textContent === name) {
            button.classList.add("selected");
            button.setAttribute("aria-current", "true");
        }
    });
    cityList.textContent = "";
    showCities();
}

// Adds the next batch of cities as links to the search page.
function showCities() {
    const country = countries.find(item => item.name === selectedCountry);
    if (!country) {
        return;
    }
    const cities = country.cities;
    if (cities.length === 0) {
        cityList.textContent = "No cities listed for this country.";
        showMoreButton.hidden = true;
        return;
    }
    const nextCities = cities.slice(
        shownCities,
        shownCities + CITIES_PER_BATCH
    );
    nextCities.forEach(city => {
        const link = document.createElement("a");
        link.textContent = city;
        link.classList.add("city-chip");
        const params = new URLSearchParams({
            country: selectedCountry,
            city: city
        });
        link.href = `/search?${params.toString()}`;
        cityList.appendChild(link);
    });
    shownCities += nextCities.length;
    showMoreButton.hidden = shownCities >= cities.length;
}

BuildPage();


// ---------- Later (not now) ----------
// TODO: remember the countries in sessionStorage so we don't download them on
//   every visit, and cache photo results too (Unsplash allows few requests per hour).
// TODO: move makePlaceholder() and the Wikimedia search into modules/ so the
//   results page and this page share one copy.
// TODO: debounce the filter box so it doesn't redraw on every keystroke.
// TODO: test with the network off (friendly message) and in the browser to confirm
//   CountriesNow isn't blocked by CORS (Postman can't tell you that).