import { getCommonsImage } from "./commons.js";

export async function getPlacePhoto(name, context, width, unsplashAvailable) {
    const url = await getCommonsImage(name, context, width, "5");
    if (url) return { url, creditText: "Photo: Wikimedia Commons" };
    if (!unsplashAvailable) return null;
    return getUnsplashImage(`${name} ${context}`.trim());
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
