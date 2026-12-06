const config = JSON.parse(document.getElementById("advisor-config").textContent);
const form = document.getElementById("advisor-form");
const countrySelect = document.getElementById("advisor-country");
const citySelect = document.getElementById("advisor-city");
const countryChips = document.getElementById("advisor-selected-countries");
const cityChips = document.getElementById("advisor-selected-cities");
const filterFields = document.getElementById("advisor-filter-fields");
const filterStatus = document.getElementById("advisor-filter-status");
const retry = document.getElementById("advisor-filter-retry");
const composer = document.getElementById("traveler-message");
const send = document.getElementById("advisor-send");
const submitStatus = document.getElementById("advisor-submit-status");
const historyList = document.getElementById("advisor-history");
const historyField = document.getElementById("advisor-history-field");
const filters = document.getElementById("advisor-filters");
const filterControls = document.getElementById("advisor-filter-controls");

const selectedCountries = new Set(config.countries);
const selectedCities = new Map(config.cities.map(pair => [JSON.stringify(pair), pair]));
const cityLists = new Map();
let countries;
let cityRequest = 0;
let pending = false;

function option(label, value = "") {
    const entry = new Option(label, value);
    return entry;
}

function field(name, value) {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    return input;
}

function chip(label, remove, focusTarget) {
    const item = document.createElement("span");
    item.className = "trip-country-chip";
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "×";
    button.setAttribute("aria-label", `Remove ${label}`);
    button.addEventListener("click", () => {
        remove();
        focusTarget.focus();
    });
    item.append(document.createTextNode(label), button);
    return item;
}

function countryName(code) {
    return countries?.[code] || code;
}

function showFilterStatus(message, canRetry = false) {
    filterStatus.textContent = message;
    filterStatus.hidden = !message;
    retry.hidden = !canRetry;
}

async function readCatalog(url) {
    const response = await fetch(url, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error("Choices are unavailable");
    return response.json();
}

function renderCountries() {
    countrySelect.replaceChildren(option("Choose a country"));
    if (!countries) return;
    const available = Object.entries(countries).filter(([code]) => !selectedCountries.has(code))
        .sort(([, first], [, second]) => first.localeCompare(second));
    countrySelect.append(...available.map(([code, name]) => option(name, code)));
    countrySelect.disabled = !available.length;
}

function renderSelection() {
    countryChips.replaceChildren(...[...selectedCountries].map(code => chip(
        countryName(code), () => {
            selectedCountries.delete(code);
            for (const [key, [country]] of selectedCities) {
                if (country === code) selectedCities.delete(key);
            }
            renderCountries();
            renderSelection();
            loadCities();
        }, countrySelect,
    )));
    cityChips.replaceChildren(...[...selectedCities].map(([key, [code, name]]) => chip(
        `${name}, ${countryName(code)}`, () => {
            selectedCities.delete(key);
            renderSelection();
            renderCities();
        }, citySelect,
    )));
    filterFields.replaceChildren(
        ...[...selectedCountries].map(code => field("countries", code)),
        ...[...selectedCities.keys()].map(key => field("cities", key)),
    );
}

function renderCities() {
    const groups = [];
    for (const code of selectedCountries) {
        const group = document.createElement("optgroup");
        group.label = countryName(code);
        for (const name of cityLists.get(code) || []) {
            const key = JSON.stringify([code, name]);
            if (!selectedCities.has(key)) group.append(option(name, key));
        }
        if (group.children.length) groups.push(group);
    }
    citySelect.replaceChildren(option(!selectedCountries.size ? "Choose a country first"
        : groups.length ? "Choose a city" : "No more cities to choose"), ...groups);
    citySelect.disabled = !groups.length;
}

async function loadCities() {
    const revision = ++cityRequest;
    const missing = [...selectedCountries].sort().filter(code => !cityLists.has(code));
    showFilterStatus("");
    if (!missing.length) {
        renderCities();
        return;
    }
    citySelect.replaceChildren(option("Loading cities…"));
    citySelect.disabled = true;
    const query = new URLSearchParams();
    missing.forEach(code => query.append("country", code));
    try {
        const data = await readCatalog(`${config.catalogUrl}?${query}`);
        for (const [code, cities] of Object.entries(data.cities)) cityLists.set(code, cities);
        if (revision === cityRequest) renderCities();
    } catch {
        if (revision !== cityRequest) return;
        renderCities();
        showFilterStatus("Some city choices couldn’t be loaded.", true);
    }
}

async function loadCountries() {
    showFilterStatus("Loading countries…");
    try {
        ({ countries } = await readCatalog(config.catalogUrl));
        renderCountries();
        renderSelection();
        loadCities();
    } catch {
        showFilterStatus("Country choices couldn’t be loaded.", true);
    }
}

function savedMessages() {
    try {
        const messages = JSON.parse(sessionStorage.getItem(config.historyKey) || "[]");
        return Array.isArray(messages) ? messages.filter(message =>
            typeof message === "string" && message.length > 0 && message.length <= config.messageLimit
        ).slice(-20) : [];
    } catch {
        return [];
    }
}

const messages = savedMessages();

function travelerMessage(message) {
    const item = document.createElement("p");
    item.className = "advisor-traveler-message";
    item.dir = "auto";
    item.textContent = message;
    return item;
}

function scrollToLatest() {
    historyList.scrollTop = historyList.scrollHeight;
}

function restoreMessages() {
    const initialMessage = historyList.querySelector("[data-traveler-message]");
    if (messages.length) {
        initialMessage?.remove();
        historyList.prepend(...messages.map(travelerMessage));
    } else if (initialMessage) {
        messages.push(initialMessage.textContent);
    }
    scrollToLatest();
}

function applyReturnedFilters(page) {
    const returned = JSON.parse(page.getElementById("advisor-config").textContent);
    selectedCountries.clear();
    returned.countries.forEach(code => selectedCountries.add(code));
    selectedCities.clear();
    returned.cities.forEach(pair => selectedCities.set(JSON.stringify(pair), pair));
    const returnedForm = page.getElementById("advisor-form");
    form.elements.day_count.value = returnedForm.elements.day_count.value;
    const checked = new Set([...returnedForm.querySelectorAll('[name="interests"]:checked')].map(input => input.value));
    form.querySelectorAll('[name="interests"]').forEach(input => { input.checked = checked.has(input.value); });
    document.getElementById("advisor-manual-link").href = page.getElementById("advisor-manual-link").getAttribute("href");
    renderCountries();
    renderSelection();
    loadCities();
}

countrySelect.addEventListener("change", () => {
    if (!countrySelect.value) return;
    selectedCountries.add(countrySelect.value);
    renderCountries();
    renderSelection();
    loadCities();
});

citySelect.addEventListener("change", () => {
    if (!citySelect.value) return;
    selectedCities.set(citySelect.value, JSON.parse(citySelect.value));
    renderSelection();
    renderCities();
});

retry.addEventListener("click", () => countries ? loadCities() : loadCountries());

composer.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    if (!pending) form.requestSubmit(send);
});

form.addEventListener("submit", async event => {
    event.preventDefault();
    if (pending) return;
    const message = composer.value.trim();
    if (message) {
        const context = [];
        for (const previous of messages.slice(-4).reverse()) {
            const next = [previous, ...context];
            if (JSON.stringify(next).length > 1400) break;
            context.unshift(previous);
        }
        historyField.value = JSON.stringify(context);
        messages.push(message);
        try {
            sessionStorage.setItem(config.historyKey, JSON.stringify(messages.slice(-20)));
        } catch {
            // The latest message is still rendered by the server when storage is unavailable.
        }
        historyList.append(travelerMessage(message));
    } else {
        historyField.value = "";
    }
    const fields = new URLSearchParams(new FormData(form));
    composer.value = "";
    pending = true;
    send.disabled = true;
    filterControls.disabled = true;
    submitStatus.textContent = "Planning your itinerary…";
    scrollToLatest();

    try {
        const response = await fetch(form.action, {
            method: "POST", body: fields, headers: { Accept: "text/html" },
        });
        if (response.redirected) {
            window.location.assign(response.url);
            return;
        }
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const result = page.querySelector("[data-advisor-result]");
        if (!result || result.hidden) throw new Error("No itinerary result returned");
        applyReturnedFilters(page);
        historyList.append(result);
        if (!response.ok && composer.value === "") {
            composer.value = page.getElementById("traveler-message").value;
        }
    } catch {
        if (composer.value === "") composer.value = message;
        const error = document.createElement("p");
        error.className = "notice";
        error.setAttribute("role", "alert");
        error.textContent = "The advisor couldn’t load a result. Try sending again.";
        historyList.append(error);
    } finally {
        pending = false;
        send.disabled = false;
        filterControls.disabled = false;
        submitStatus.textContent = "";
        scrollToLatest();
    }
});

const narrowScreen = window.matchMedia("(max-width: 640px)");
if (narrowScreen.matches) filters.open = false;
narrowScreen.addEventListener("change", event => { filters.open = !event.matches; });
if (window.visualViewport) {
    const viewport = window.visualViewport;
    const fitViewport = () => {
        if (viewport.scale === 1) {
            document.body.style.setProperty("--advisor-viewport-height", `${viewport.height}px`);
        }
    };
    viewport.addEventListener("resize", fitViewport);
    fitViewport();
}

restoreMessages();
renderSelection();
loadCountries();
