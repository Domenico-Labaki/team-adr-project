// Lets visitors browse countries and their cities.

import { apiConfig } from "./modules/config.js";

const COUNTRIESNOW_API = apiConfig.countriesNowUrl;
const countryFilter = document.getElementById("country-filter");
const countryList = document.getElementById("country-list");
const cityHeading = document.getElementById("city-heading");
const cityFilter = document.getElementById("city-filter");
const cityList = document.getElementById("city-list");
const showMoreButton = document.getElementById("show-more");
const statusBox = document.getElementById("browse-status");

const CITIES_PER_BATCH = 24;

let countries = [];        // every country with its cities, loaded once
let selectedCountry = "";  // name of the country the user clicked
let shownCities = 0;       // how many cities of that country are on screen


// Loads and displays the country list.
async function BuildPage() {
    if (!countryList || !countryFilter || !showMoreButton || !statusBox || !cityHeading || !cityFilter || !cityList) {
        return;
    }
    showMoreButton.hidden = true;
    try {
        await loadCountries();
        showCountries(countries);
        countryFilter.addEventListener("input", filterCountries);
        cityFilter.addEventListener("input", resetCities);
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
    if (selectedCountry !== name) cityFilter.value = "";
    selectedCountry = name;
    cityHeading.textContent = `Cities in ${name}`;
    cityFilter.disabled = false;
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
    resetCities();
}

function resetCities() {
    shownCities = 0;
    cityList.replaceChildren();
    showCities();
}

function normalizeCity(value) {
    return value.trim().normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
}

// Adds the next batch of cities as links to the search page.
function showCities() {
    const country = countries.find(item => item.name === selectedCountry);
    if (!country) {
        return;
    }
    const query = normalizeCity(cityFilter.value);
    const cities = query
        ? country.cities.filter(city => normalizeCity(city).includes(query))
        : country.cities;
    if (cities.length === 0) {
        const message = document.createElement("li");
        message.className = "hint";
        message.textContent = query ? "No matching cities." : "No cities listed for this country.";
        cityList.replaceChildren(message);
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
