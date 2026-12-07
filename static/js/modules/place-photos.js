import { getCommonsImage } from "./commons.js";

export async function getPlacePhoto(name, context, width, { unsplashAvailable, wikimediaUrl }) {
    const url = await getCommonsImage(name, context, width, "5");
    if (url) return { url, creditText: "Photo: Wikimedia Commons" };

    const query = `${name} ${context}`.trim();
    if (unsplashAvailable) {
        const photo = await getUnsplashImage(query);
        if (photo) return photo;
    }
    return getWikimediaPagePhoto(query, width, wikimediaUrl);
}

async function getWikimediaPagePhoto(query, width, apiUrl) {
    const params = new URLSearchParams({
        action: "query",
        generator: "search",
        gsrsearch: query,
        gsrlimit: "3",
        prop: "pageimages",
        pithumbsize: width,
        format: "json",
        origin: "*",
    });

    try {
        const response = await fetch(`${apiUrl}?${params}`);
        if (!response.ok) return null;
        const data = await response.json();
        const pages = Object.values(data.query?.pages || {}).sort((a, b) => a.index - b.index);
        const page = pages.find(result => result.thumbnail?.source);
        if (page) return { url: page.thumbnail.source, creditText: "Related photo via Wikimedia" };
    } catch (error) {
        console.warn("Could not load a Wikimedia page photo.", error);
    }
    return null;
}

export async function getUnsplashImage(query) {
    try {
        const response = await fetch(`/api/unsplash?query=${encodeURIComponent(query)}`);
        if (!response.ok) return null;
        const { url, credit, creditUrl } = await response.json();
        if (!url) return null;
        return { url, credit, creditUrl };
    } catch (error) {
        console.warn("Could not load an Unsplash photo.", error);
        return null;
    }
}

export function setUnsplashCredit(element, { credit, creditUrl }) {
    if (!credit || !creditUrl) return;

    let profile;
    try {
        profile = new URL(creditUrl);
    } catch {
        return;
    }
    if (profile.origin !== "https://unsplash.com") return;
    const unsplash = new URL("https://unsplash.com/");
    for (const url of [profile, unsplash]) {
        url.searchParams.set("utm_source", "destination_app");
        url.searchParams.set("utm_medium", "referral");
    }

    const photographerLink = document.createElement("a");
    photographerLink.href = profile.href;
    photographerLink.textContent = credit;

    const unsplashLink = document.createElement("a");
    unsplashLink.href = unsplash.href;
    unsplashLink.textContent = "Unsplash";

    for (const link of [photographerLink, unsplashLink]) {
        link.target = "_blank";
        link.rel = "noopener";
    }

    element.replaceChildren("Photo by ", photographerLink, " on ", unsplashLink);
}
