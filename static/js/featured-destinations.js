import { apiConfig } from "./modules/config.js";

const WIKIMEDIA_API = apiConfig.wikimediaUrl;
const featuredGrid = document.getElementById("featured-grid");

function initFeaturedNavigation() {
    const navigation = document.querySelector(".featured-navigation");
    if (!featuredGrid || !navigation) return;

    const cards = [...featuredGrid.children];
    const previous = navigation.querySelector('[data-featured-step="-1"]');
    const next = navigation.querySelector('[data-featured-step="1"]');
    const startOf = (card) => card.offsetLeft - cards[0].offsetLeft;
    const activeIndex = () => Math.round(featuredGrid.scrollLeft / startOf(cards[1]));

    function updateNavigation() {
        const index = activeIndex();
        previous.disabled = index <= 0;
        next.disabled = index >= cards.length - 1;
    }

    navigation.addEventListener("click", (event) => {
        const button = event.target.closest("[data-featured-step]");
        if (!button) return;
        const card = cards[activeIndex() + Number(button.dataset.featuredStep)];
        if (!card) return;
        const behavior = window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth";
        featuredGrid.scrollTo({ left: startOf(card), behavior });
    });
    featuredGrid.addEventListener("scroll", updateNavigation, { passive: true });
    window.addEventListener("resize", updateNavigation);
    updateNavigation();
    navigation.hidden = false;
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
            image.alt = "";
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
    return getUnsplashImage(city, country);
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

// Use the same server-side Unsplash endpoint as the place and results pages.
async function getUnsplashImage(city, country) {
    const params = new URLSearchParams({ query: `${city} ${country}` });
    const response = await fetch(`/api/unsplash?${params}`);
    if (!response.ok) return null;

    const photo = await response.json();
    if (!photo.url || !photo.credit || !photo.creditUrl) return null;

    const creditUrl = new URL(photo.creditUrl);
    creditUrl.searchParams.set("utm_source", "brom_el_ard");
    creditUrl.searchParams.set("utm_medium", "referral");
    return {
        url: photo.url,
        creditText: `Photo by ${photo.credit} on Unsplash`,
        creditUrl: creditUrl.toString(),
    };
}

initFeaturedNavigation();
loadFeaturedPhotos();
