import { getCommonsImage } from "./modules/commons.js";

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

// Finds a photo for one city: Commons first, Unsplash second.
async function getCityImage(city, country) {
    const thumbnail = await getCommonsImage(city, country, "600");
    if (thumbnail) {
        return { url: thumbnail, creditText: "Photo: Wikimedia Commons", creditUrl: "" };
    }
    return getUnsplashImage(city, country);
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
