const planner = document.getElementById("trip-planner");
const config = JSON.parse(document.getElementById("trip-planner-config").textContent);
const get = (name) => planner.querySelector(`[data-${name}]`);
const starting = Boolean(get("country-setup"));
const selected = new Set(config.initialCountries?.filter(Boolean) || Object.keys(config.countries || {}));
const saved = config.cities || [];
const cityLists = new Map();
const requests = new Map();
let countries = config.countries || {};
let country;
let city;
let cityRevision = 0;
let stopRevision = 0;

const normalize = (value) => value.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase();
const alphabetical = ([, first], [, second]) => first.localeCompare(second);

function action(label, run, pressed) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.addEventListener("click", run);
    if (pressed !== undefined) button.setAttribute("aria-pressed", String(pressed));
    return button;
}

function listItem(element) {
    const item = document.createElement("li");
    item.append(element);
    return item;
}

function read(url, ttl = 0) {
    const cached = requests.get(url);
    if (cached && cached.expires > Date.now()) return cached.promise;
    const record = { expires: Infinity };
    record.promise = fetch(url, { headers: { Accept: "application/json" } })
        .then(async (response) => {
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || "Unable to load results. Try again.");
            if (ttl) record.expires = Date.now() + ttl;
            else requests.delete(url);
            return data;
        })
        .catch((error) => {
            requests.delete(url);
            throw error;
        });
    requests.set(url, record);
    return record.promise;
}

function renderSelectedCountries() {
    const choices = [...selected].map((code) => {
        const chip = document.createElement("span");
        chip.className = "trip-country-chip";
        const remove = action("×", () => {
            selected.delete(code);
            const checkbox = get("country-results").querySelector(`[value="${code}"]`);
            if (checkbox) checkbox.checked = false;
            renderSelectedCountries();
            (checkbox || get("country-search")).focus();
        });
        remove.setAttribute("aria-label", `Remove ${countries[code]}`);
        chip.append(document.createTextNode(countries[code]), remove);
        return chip;
    });
    get("selected-countries").replaceChildren(...choices);
    get("country-fields").replaceChildren(...[...selected].map((code) => {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = "country";
        input.value = code;
        return input;
    }));
    get("start-planning").disabled = selected.size === 0;
}

function renderCountries() {
    const query = normalize(get("country-search").value.trim());
    const matches = Object.entries(countries).sort(alphabetical)
        .filter(([, name]) => normalize(name).includes(query));
    get("country-status").textContent = matches.length ? "" : "No matching countries.";
    get("country-results").replaceChildren(...matches.map(([code, name]) => {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = code;
        input.checked = selected.has(code);
        input.addEventListener("change", () => {
            if (input.checked) selected.add(code);
            else selected.delete(code);
            renderSelectedCountries();
        });
        label.append(input, document.createTextNode(name));
        return label;
    }));
}

async function loadCountries() {
    get("retry-countries").hidden = true;
    get("country-status").textContent = "Loading countries…";
    try {
        ({ countries } = await read(config.catalogUrl));
        for (const code of selected) {
            if (!(code in countries)) selected.delete(code);
        }
        renderCountries();
        renderSelectedCountries();
    } catch {
        get("country-status").textContent = "Countries couldn’t be loaded.";
        get("retry-countries").hidden = false;
    }
}

async function loadCities() {
    const codes = [...selected].filter((code) => !cityLists.has(code)).sort();
    if (!codes.length) return;
    const params = new URLSearchParams();
    codes.forEach((code) => params.append("country", code));
    get("retry-cities").hidden = true;
    try {
        const data = await read(`${config.catalogUrl}?${params}`);
        for (const [code, cities] of Object.entries(data.cities)) cityLists.set(code, cities);
        if (get("city-choices").hidden) renderCities();
    } catch {
        if (!cityLists.has(country)) {
            get("city-status").textContent = "City lists couldn’t be loaded.";
            get("retry-cities").hidden = false;
        }
    }
}

function renderCities() {
    const names = cityLists.get(country);
    if (!names) {
        get("city-status").textContent = "Loading cities…";
        get("city-results").replaceChildren();
        return;
    }
    const query = normalize(get("city-search").value.trim());
    const matches = names.filter((name) => normalize(name).includes(query));
    get("city-status").textContent = !matches.length ? "No matching cities."
        : matches.length > 40 ? "Showing the first 40 cities. Search to narrow the list." : "";
    get("city-results").replaceChildren(...matches.slice(0, 40).map((name) =>
        listItem(action(name, () => resolveCity(name)))
    ));
}

function changeCountry(code, preferredCity) {
    country = code;
    cityRevision += 1;
    get("city-search-label").textContent = `Find a city in ${countries[code]}`;
    get("city-search").value = "";
    get("city-choices").hidden = true;
    get("country-tabs").replaceChildren(...[...selected].map((entry) =>
        action(countries[entry], (event) => {
            changeCountry(entry);
            const current = get("country-tabs").querySelector('[aria-pressed="true"]');
            if (event.detail === 0) current?.focus();
        }, code === entry)
    ));
    const matching = saved.filter((entry) => entry.country === country);
    selectCity(matching.find((entry) => entry.id === preferredCity) || matching[0]);
    renderCities();
    loadCities();
}

function submitCity(token) {
    const form = get("city-form");
    form.querySelector('[name="city_token"]').value = token;
    get("city-status").textContent = "Adding city to your trip…";
    form.requestSubmit();
}

async function resolveCity(name) {
    const revision = ++cityRevision;
    get("city-choices").hidden = true;
    get("city-status").textContent = `Finding ${name}…`;
    try {
        const query = new URLSearchParams({ country, city: name });
        const { choices } = await read(`${config.resolveUrl}?${query}`);
        if (revision !== cityRevision) return;
        if (choices.length === 1) {
            submitCity(choices[0].token);
            return;
        }
        get("city-status").textContent = "";
        get("city-matches").replaceChildren(...choices.map((choice) => listItem(action(
            [choice.city, choice.region, choice.country].filter(Boolean).join(", "),
            () => submitCity(choice.token)
        ))));
        get("city-choices").hidden = false;
        get("city-matches").querySelector("button").focus();
    } catch (error) {
        if (revision === cityRevision) get("city-status").textContent = error.message;
    }
}

function selectCity(entry) {
    city = entry;
    const matching = saved.filter((item) => item.country === country);
    get("saved-cities").hidden = !matching.length;
    get("saved-cities").replaceChildren(...matching.map((item) => action(
        [item.name, item.region].filter(Boolean).join(", "),
        () => {
            cityRevision += 1;
            get("city-choices").hidden = true;
            selectCity(item);
            renderCities();
            get("saved-cities").querySelector('[aria-pressed="true"]')?.focus();
        }, item.id === city?.id
    )));
    get("stop-picker").hidden = !city;
    if (city) {
        get("stop-city").textContent = city.name;
        loadStops();
    } else {
        stopRevision += 1;
    }
}

async function loadStops() {
    const revision = ++stopRevision;
    const query = new URLSearchParams({ city_id: city.id, category: get("stop-category").value });
    const results = get("stop-results");
    results.replaceChildren();
    get("stop-options").hidden = true;
    get("add-stop").disabled = true;
    get("retry-stops").hidden = true;
    get("stop-status").textContent = "Loading nearby places…";
    try {
        const { places } = await read(`${config.nearbyUrl}?${query}`, 5 * 60 * 1000);
        if (revision !== stopRevision) return;
        results.replaceChildren(...places.map((place) => {
            const label = document.createElement("label");
            const input = document.createElement("input");
            input.type = "radio";
            input.name = "place_token";
            input.value = place.token;
            input.required = true;
            input.addEventListener("change", () => { get("add-stop").disabled = false; });
            label.append(input, document.createTextNode(` ${place.name}`));
            const item = listItem(label);
            if (place.address) {
                const address = document.createElement("span");
                address.className = "stop-category";
                address.textContent = place.address;
                item.append(address);
            }
            return item;
        }));
        get("stop-options").hidden = !places.length;
        get("stop-status").textContent = places.length ? "" : "No nearby places in this category.";
    } catch (error) {
        if (revision !== stopRevision) return;
        get("stop-status").textContent = error.message;
        get("retry-stops").hidden = false;
    }
}

if (starting) {
    get("country-search").addEventListener("input", renderCountries);
    get("retry-countries").addEventListener("click", loadCountries);
    get("country-setup").addEventListener("submit", () => {
        get("start-planning").disabled = true;
        get("country-status").textContent = "Opening your trip…";
    });
    loadCountries();
} else {
    const active = saved.find((entry) => entry.id === config.activeCity);
    get("city-search").addEventListener("input", () => {
        cityRevision += 1;
        get("city-choices").hidden = true;
        renderCities();
    });
    get("retry-cities").addEventListener("click", loadCities);
    get("stop-category").addEventListener("change", loadStops);
    get("retry-stops").addEventListener("click", loadStops);
    changeCountry(active?.country || selected.values().next().value, active?.id);
}
