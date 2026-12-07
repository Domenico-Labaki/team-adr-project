const COMMONS_API = "https://commons.wikimedia.org/w/api.php";

export async function getCommonsImage(name, context, width, limit = "3") {
    const searchParameters = new URLSearchParams();
    searchParameters.set("action", "query");
    searchParameters.set("generator", "search");
    searchParameters.set("gsrsearch", `${name} ${context} filetype:bitmap`);
    searchParameters.set("gsrnamespace", "6");
    searchParameters.set("gsrlimit", limit);
    searchParameters.set("prop", "imageinfo");
    searchParameters.set("iiprop", "url");
    searchParameters.set("iiurlwidth", width);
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
            if (thumbnail && page.title?.toLowerCase().includes(name.toLowerCase())) {
                return thumbnail;
            }
        }
    } catch (error) {
        console.warn(`Could not load a photo for ${name} from Wikimedia Commons.`, error);
    }
    return "";
}
