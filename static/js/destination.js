// Runs on the results page. It reads city and country from the URL,
// gets the forecast and photo, and displays them with the map.

import { apiConfig } from "./modules/config.js";
import { showMap } from "./modules/map.js";

const forecastBox = document.getElementById("forecast-data");

const GEOCODING_API = apiConfig.geocodingUrl;
const FORECAST_API = apiConfig.forecastUrl;
const WIKIMEDIA_API = apiConfig.wikimediaUrl;
const COMMONS_API = "https://commons.wikimedia.org/w/api.php";

const countryCodes = {
    us: "US",
    usa: "US",
    "united states": "US",
    "united states of america": "US",
    uk: "GB",
    "united kingdom": "GB",
    uae: "AE",
    "united arab emirates": "AE"
};

// Converts a weather code into a matching emoji.
function getWeatherEmoji(weatherCode) {
    if (weatherCode === 0) return "☀️";
    if (weatherCode >= 1 && weatherCode <= 3) return "⛅";
    if (weatherCode >= 51 && weatherCode <= 67) return "🌧️";
    if (weatherCode >= 71 && weatherCode <= 77) return "❄️";
    if (weatherCode >= 95 && weatherCode <= 99) return "⛈️";
    return "🌡️";
}

// Converts a weather code into a short description.
function getWeatherDescription(weatherCode) {
    if (weatherCode === 0) return "Clear sky";
    if (weatherCode === 1) return "Mainly clear";
    if (weatherCode === 2) return "Partly cloudy";
    if (weatherCode === 3) return "Overcast";
    if (weatherCode >= 51 && weatherCode <= 55) return "Drizzle";
    if (weatherCode >= 61 && weatherCode <= 65) return "Rain";
    if (weatherCode >= 71 && weatherCode <= 75) return "Snow fall";
    if (weatherCode >= 95 && weatherCode <= 99) return "Thunderstorm";
    return "Fair weather";
}

// Loads the destination forecast, map, and nearby places.
async function BuildPage() {
    if (!forecastBox) return;

    const urlParameters = new URLSearchParams(window.location.search);
    const city = (urlParameters.get("city") || "").trim();
    const country = (urlParameters.get("country") || "").trim();
    if (city === "") return;

    forecastBox.textContent = `Loading weather for ${city}...`;

    try {
        const forecast = await getCityForecast(city, country);
        showMap(forecast.location.lat, forecast.location.lon, forecast);
        loadPlaces(
            forecast.location.lat,
            forecast.location.lon,
            forecast.location.city,
            forecast.location.country
        );
        const image = await getCityImage(forecast.location.city, forecast.location.country);
        displayWeather(forecast, image);
    } catch (error) {
        console.error(error);
        let isCountryMismatch = false;
        if (country !== "" && error.message.includes(`in "${country}"`)) {
            isCountryMismatch = true;
        }
        displayError(error.message, isCountryMismatch);
    }
}

// Finds the destination coordinates and retrieves its forecast.
async function getCityForecast(city, country) {
    const lowerCountry = country.toLowerCase();
    let countryCode = countryCodes[lowerCountry] || "";

    if (countryCode === "" && /^[a-z]{2}$/i.test(country)) {
        countryCode = country.toUpperCase();
    }

    const geocodingParameters = new URLSearchParams();
    geocodingParameters.set("name", country && !countryCode ? `${city}, ${country}` : city);
    geocodingParameters.set("count", "100");
    geocodingParameters.set("language", "en");
    geocodingParameters.set("format", "json");
    if (countryCode) {
        geocodingParameters.set("countryCode", countryCode);
    }

    const geocodingResponse = await fetch(`${GEOCODING_API}?${geocodingParameters}`);
    if (!geocodingResponse.ok) {
        throw new Error("Could not fetch location data.");
    }
    const geocodingData = await geocodingResponse.json();
    const locations = geocodingData.results || [];

    let selectedLocation = null;
    let mostPopulatedLocation = null;

    for (let i = 0; i < locations.length; i++) {
        const location = locations[i];
        let isInCountry = true;

        if (countryCode) {
            isInCountry = location.country_code === countryCode;
        } else if (country !== "") {
            isInCountry = location.country && location.country.toLowerCase() === lowerCountry;
        }

        if (isInCountry) {
            if (!mostPopulatedLocation || (location.population || 0) > (mostPopulatedLocation.population || 0)) {
                mostPopulatedLocation = location;
            }

            if (location.name.toLowerCase() === city.toLowerCase()) {
                selectedLocation = location;
                break;
            }
        }
    }

    if (!selectedLocation) {
        selectedLocation = mostPopulatedLocation;
    }

    if (!selectedLocation) {
        if (country !== "") {
            throw new Error(`We couldn't find "${city}" in "${country}". Please check both entries and try again.`);
        }
        throw new Error(`We couldn't find "${city}". Check the spelling and try again.`);
    }

    updateFeatureButton(selectedLocation);

    const forecastParameters = new URLSearchParams();
    forecastParameters.set("latitude", selectedLocation.latitude);
    forecastParameters.set("longitude", selectedLocation.longitude);
    forecastParameters.set("current", "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m");
    forecastParameters.set("daily", "temperature_2m_max,temperature_2m_min,weather_code");
    forecastParameters.set("forecast_days", "5");
    forecastParameters.set("timezone", "auto");

    const forecastResponse = await fetch(`${FORECAST_API}?${forecastParameters}`);
    if (!forecastResponse.ok) {
        throw new Error("Could not fetch weather forecast.");
    }
    const forecastData = await forecastResponse.json();

    return {
        location: {
            city: selectedLocation.name,
            country: selectedLocation.country || "",
            lat: selectedLocation.latitude,
            lon: selectedLocation.longitude
        },
        currentWeather: forecastData.current,
        dailyForecast: forecastData.daily
    };
}

async function updateFeatureButton(location) {
    const form = document.querySelector("[data-feature-status-url]");
    if (!form || !/^[A-Z]{2}$/.test(location.country_code)) return;

    const button = form.elements.action;
    const params = new URLSearchParams({ city: location.name, country: location.country_code });
    try {
        const response = await fetch(`${form.dataset.featureStatusUrl}?${params}`);
        if (!response.ok) throw new Error("Could not check featured status.");
        const { featured_id: featuredId } = await response.json();
        form.elements.city.value = location.name;
        form.elements.country.value = location.country_code;
        form.elements.destination_id.value = featuredId || "";
        button.value = featuredId ? "unfeature" : "feature";
        button.textContent = featuredId ? "Remove from featured" : "Feature this destination";
        button.classList.toggle("remove", Boolean(featuredId));
        button.classList.toggle("save", !featuredId);
        button.disabled = false;
    } catch {
        button.title = "Could not check featured status. Reload to try again.";
    }
}

// Finds a photo for the destination: Wikimedia first, then Unsplash, then a placeholder.
// Returns an object with the image url and optional photographer credit.
async function getCityImage(city, country) {
    const searchParameters = new URLSearchParams();
    searchParameters.set("action", "query");
    searchParameters.set("generator", "search");
    searchParameters.set("gsrsearch", `${city} ${country} filetype:bitmap`);
    searchParameters.set("gsrnamespace", "6");
    searchParameters.set("gsrlimit", "3");
    searchParameters.set("prop", "imageinfo");
    searchParameters.set("iiprop", "url");
    searchParameters.set("iiurlwidth", "800");
    searchParameters.set("format", "json");
    searchParameters.set("origin", "*");

    try {
        const response = await fetch(`${COMMONS_API}?${searchParameters}`);
        if (!response.ok) {
            throw new Error("Wikimedia request failed.");
        }

        const data = await response.json();
        const pages = Object.values(data.query?.pages || {}).sort((a, b) => a.index - b.index);
        for (const page of pages) {
            const thumbnail = page.imageinfo?.[0]?.thumburl;
            if (thumbnail && page.title.toLowerCase().includes(city.toLowerCase())) {
                return { url: thumbnail, credit: "", creditUrl: "" };
            }
        }
    } catch (error) {
        console.warn("Could not load a city photo from Wikimedia.", error);
    }

    const unsplashImage = await getUnsplashImage(`${city} ${country}`.trim());
    if (unsplashImage) {
        return unsplashImage;
    }

    return { url: makePlaceholder(), credit: "", creditUrl: "" };
}

// Asks our own server for an Unsplash photo (the API key stays on the server).
async function getUnsplashImage(query) {
    try {
        const response = await fetch(`/api/unsplash?query=${encodeURIComponent(query)}`);
        if (!response.ok) {
            return null;
        }

        const data = await response.json();
        if (!data.url) {
            return null;
        }

        return {
            url: data.url,
            credit: data.credit || "",
            creditUrl: data.creditUrl || ""
        };
    } catch (error) {
        console.warn("Could not load an Unsplash photo.", error);
        return null;
    }
}

// Requests nearby places and builds their cards.
async function loadPlaces(latitude, longitude, city, country) {
    const placesBox = document.getElementById("places-list");
    if (!placesBox) return;

    placesBox.textContent = "Loading nearby places...";

    try {
        const response = await fetch(`/api/places?lat=${latitude}&lon=${longitude}`);
        if (!response.ok) {
            throw new Error("Could not get nearby places.");
        }

        const data = await response.json();
        placesBox.textContent = ""; // Clear the loading message

        if (!data.places || data.places.length === 0) {
            placesBox.textContent = "No nearby places were found.";
            return;
        }

        const placeCards = document.createElement("div");
        placeCards.className = "place-cards";
        let visibleCount = 0;

        // Loop through places and fetch the image BEFORE building the card
        for (let i = 0; i < data.places.length; i++) {
            const place = data.places[i];

            // Fetch the image
            const imageUrl = await getPlaceImage(place.name, city, country);

            // If no image was found, skip this place entirely
            if (!imageUrl) {
                continue;
            }

            visibleCount++;

            // Build the card
            const card = document.createElement("article");
            card.className = "place-card";

            // Add the image directly
            const placeImage = document.createElement("img");
            placeImage.className = "place-image";
            placeImage.src = imageUrl;
            placeImage.alt = `Photo of ${place.name}`;
            card.appendChild(placeImage);

            const placeName = document.createElement("h3");
            placeName.textContent = place.name;
            card.appendChild(placeName);

            const placeType = document.createElement("p");
            placeType.className = "place-type";
            placeType.textContent = place.type;
            card.appendChild(placeType);

            if (place.details) {
                const details = document.createElement("p");
                details.textContent = place.details;
                card.appendChild(details);
            }

            const detailsLink = document.createElement("a");
            const detailUrl = new URL(place.detail_url, window.location.origin);
            if (city) {
                detailUrl.searchParams.set("city", city);
            }
            detailsLink.href = detailUrl.href;
            detailsLink.textContent = "View details";
            detailsLink.className = "details-link";
            card.appendChild(detailsLink);

            const mapLink = document.createElement("a");
            mapLink.href = place.url;
            mapLink.target = "_blank";
            mapLink.rel = "noopener";
            mapLink.textContent = "View on OpenStreetMap";
            mapLink.className = "map-link";
            card.appendChild(mapLink);

            placeCards.appendChild(card);
        }

        // Check if any places survived the image filter
        if (visibleCount === 0) {
            placesBox.textContent = "No nearby places with available photos were found.";
            return;
        }

        placesBox.appendChild(placeCards);

    } catch (error) {
        console.error(error);
        placesBox.textContent = "Nearby places could not be loaded right now. Please try again later.";
    }
}

// Finds a Wikimedia photo for a nearby place.
async function getPlaceImage(placeName, city, country) {
    const searchParameters = new URLSearchParams();
    searchParameters.set("action", "query");
    searchParameters.set("generator", "search");
    searchParameters.set("gsrsearch", `${placeName} ${city} ${country}`.trim());
    searchParameters.set("gsrlimit", "3");
    searchParameters.set("prop", "pageimages");
    searchParameters.set("pithumbsize", "500");
    searchParameters.set("format", "json");
    searchParameters.set("origin", "*");

    try {
        const response = await fetch(`${WIKIMEDIA_API}?${searchParameters}`);
        if (!response.ok) {
            throw new Error("Wikimedia photo search failed.");
        }

        const data = await response.json();
        if (data.query && data.query.pages) {
            const pages = data.query.pages;
            for (const pageId in pages) {
                if (pages[pageId].thumbnail && pages[pageId].thumbnail.source) {
                    return pages[pageId].thumbnail.source;
                }
            }
        }
    } catch (error) {
        console.warn(`Could not load a photo for ${placeName}.`, error);
    }

    return "";
}

// Creates a simple placeholder image shown when no suitable photo is available.
function makePlaceholder() {
    const svg = `
        <svg xmlns="http://www.w3.org/2000/svg" width="600" height="300">
            <rect width="100%" height="100%" fill="#e9ecef" />
            <text x="50%" y="54%" text-anchor="middle" fill="#6c757d" font-size="18">Photo unavailable</text>
        </svg>`;
    return `data:image/svg+xml;charset=UTF-8,${encodeURIComponent(svg)}`;
}

// Displays current conditions and the five-day forecast.
function displayWeather(forecast, image) {
    forecastBox.textContent = "";
    forecastBox.style.display = "block";

    const summary = document.createElement("div");
    summary.className = "weather-summary";

    const cityImage = document.createElement("img");
    cityImage.src = image.url;
    cityImage.alt = forecast.location.city;
    cityImage.className = "cityCardImage";
    cityImage.onerror = function () {  // If the image fails to load, replace it with a placeholder. onerror is an event listener. 
        cityImage.onerror = null;
        cityImage.src = makePlaceholder();
    };
    summary.appendChild(cityImage);

    const weatherInfo = document.createElement("div");
    weatherInfo.className = "current-weather-info";

    const cityTitle = document.createElement("h3");
    cityTitle.textContent = forecast.location.country
        ? `${forecast.location.city}, ${forecast.location.country}`
        : forecast.location.city;
    cityTitle.className = "cityDisplay";
    weatherInfo.appendChild(cityTitle);

    const current = forecast.currentWeather;
    const temperatureText = document.createElement("p");
    temperatureText.textContent = `${current.temperature_2m}°C`;
    temperatureText.className = "tempDisplay";
    weatherInfo.appendChild(temperatureText);

    const condition = document.createElement("p");
    condition.className = "weather-condition";
    condition.textContent = `${getWeatherEmoji(current.weather_code)} ${getWeatherDescription(current.weather_code)}`;
    weatherInfo.appendChild(condition);

    const weatherDetails = document.createElement("div");
    weatherDetails.className = "weather-details";
    const humidityText = document.createElement("p");
    const humidityLabel = document.createElement("span");
    humidityLabel.textContent = "Humidity";
    const humidityValue = document.createElement("strong");
    humidityValue.textContent = `${current.relative_humidity_2m}%`;
    humidityText.appendChild(humidityLabel);
    humidityText.appendChild(humidityValue);
    weatherDetails.appendChild(humidityText);

    const windText = document.createElement("p");
    const windLabel = document.createElement("span");
    windLabel.textContent = "Wind";
    const windValue = document.createElement("strong");
    windValue.textContent = `${current.wind_speed_10m} km/h`;
    windText.appendChild(windLabel);
    windText.appendChild(windValue);
    weatherDetails.appendChild(windText);

    weatherInfo.appendChild(weatherDetails);

    // Unsplash requires crediting the photographer and Unsplash
    if (image.credit && image.creditUrl) {
        const photoCredit = document.createElement("p");
        photoCredit.className = "photo-credit";

        const photographerUrl = new URL(image.creditUrl);
        photographerUrl.searchParams.set("utm_source", "destination_app");
        photographerUrl.searchParams.set("utm_medium", "referral");

        const photographerLink = document.createElement("a");
        photographerLink.href = photographerUrl.href;
        photographerLink.target = "_blank";
        photographerLink.rel = "noopener";
        photographerLink.textContent = image.credit;

        const unsplashLink = document.createElement("a");
        unsplashLink.href = "https://unsplash.com/?utm_source=destination_app&utm_medium=referral";
        unsplashLink.target = "_blank";
        unsplashLink.rel = "noopener";
        unsplashLink.textContent = "Unsplash";

        photoCredit.appendChild(document.createTextNode("Photo by "));
        // createTextNode lets you create a piece of text (like "Photo by ") without using any HTML tags. It's the safest way to insert text because it automatically escapes HTML, preventing hackers from injecting malicious scripts (XSS attacks).
        photoCredit.appendChild(photographerLink);
        photoCredit.appendChild(document.createTextNode(" on "));
        photoCredit.appendChild(unsplashLink);
        weatherInfo.appendChild(photoCredit);
    }

    summary.appendChild(weatherInfo);
    forecastBox.appendChild(summary);

    const dailyTitle = document.createElement("h3");
    dailyTitle.textContent = "Next five days";
    dailyTitle.className = "daily-forecast-title";
    forecastBox.appendChild(dailyTitle);

    const dailyList = document.createElement("div");
    dailyList.className = "daily-forecast";

    for (let i = 0; i < forecast.dailyForecast.time.length; i++) {
        const card = document.createElement("article");
        card.className = "daily-forecast-card";

        const date = forecast.dailyForecast.time[i];
        const day = document.createElement("strong");
        day.textContent = new Intl.DateTimeFormat(undefined, {
            weekday: "short", month: "short", day: "numeric", timeZone: "UTC"
        }).format(new Date(`${date}T12:00:00Z`));

        const condition = document.createElement("span");
        condition.textContent = getWeatherEmoji(forecast.dailyForecast.weather_code[i]);

        const temperature = document.createElement("span");
        const low = Math.round(forecast.dailyForecast.temperature_2m_min[i]);
        const high = Math.round(forecast.dailyForecast.temperature_2m_max[i]);
        temperature.textContent = `${low}° / ${high}°C`;

        card.appendChild(day);
        card.appendChild(condition);
        card.appendChild(temperature);
        dailyList.appendChild(card);
    }

    forecastBox.appendChild(dailyList);
}

// Shows the error and a link back to the destination form.
function displayError(message, countryMismatch) {
    forecastBox.textContent = "";
    forecastBox.style.display = "block";

    const errorText = document.createElement("p");
    errorText.textContent = message || "Could not load this destination. Please try again.";
    errorText.className = "error";
    errorText.setAttribute("role", "alert");
    forecastBox.appendChild(errorText);

    const mapBox = document.getElementById("map");
    if (mapBox) {
        if (countryMismatch) {
            mapBox.textContent = "The map is hidden because the city does not match the selected country.";
        } else {
            mapBox.textContent = "The map could not be loaded for this destination.";
        }
    }

    const homeLink = document.createElement("a");
    homeLink.href = "/";
    homeLink.textContent = "Return to the destination form";
    forecastBox.appendChild(homeLink);
}

BuildPage();
