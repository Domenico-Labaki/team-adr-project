const form = document.getElementById("destination-form");
const status = document.getElementById("destination-status");
const explore = form.querySelector('button[type="submit"]');

const fields = Object.fromEntries(["country", "city"].map(name => [
    name,
    {
        name,
        input: document.getElementById(name),
        list: document.getElementById(`${name}-suggestions`),
        undo: document.getElementById(`${name}-undo`),
        options: [],
        active: -1,
        original: null,
        suppressed: false,
        timer: null,
        request: null,
        revision: 0,
    },
]));

let formRevision = 0;
let submitting = false;
let allowSubmit = false;
let explorePointer = false;

function hideOptions(field) {
    field.options = [];
    field.active = -1;
    field.list.hidden = true;
    field.list.replaceChildren();
    field.input.setAttribute("aria-expanded", "false");
    field.input.removeAttribute("aria-activedescendant");
}

function invalidate(field) {
    field.revision++;
    clearTimeout(field.timer);
    field.request?.controller.abort();
    field.request = null;
    hideOptions(field);
}

function clearCorrection(field) {
    field.original = null;
    field.input.classList.remove("is-corrected");
    field.undo.hidden = true;
}

function resetCityScope() {
    const city = fields.city;
    invalidate(city);
    if (city.original !== null) {
        city.input.value = city.original;
        clearCorrection(city);
    }
}

function selectOption(field, value) {
    field.input.value = value;
    field.suppressed = false;
    clearCorrection(field);
    invalidate(field);
    formRevision++;
    if (field.name === "country") resetCityScope();
    status.textContent = "";
    field.input.focus();
}

function showOptions(field, suggestions) {
    hideOptions(field);
    if (!suggestions.length) return;

    field.options = suggestions;
    const items = suggestions.map((value, index) => {
        const item = document.createElement("li");
        item.id = `${field.name}-option-${index}`;
        item.textContent = value;
        item.setAttribute("role", "option");
        item.setAttribute("aria-selected", "false");
        // Keep the input focused until the option's click handler runs.
        item.addEventListener("pointerdown", event => event.preventDefault());
        item.addEventListener("click", () => selectOption(field, value));
        return item;
    });

    field.list.replaceChildren(...items);
    field.list.hidden = false;
    field.input.setAttribute("aria-expanded", "true");
}

function moveOption(field, direction) {
    const count = field.options.length;
    field.active = field.active === -1
        ? (direction > 0 ? 0 : count - 1)
        : (field.active + direction + count) % count;

    for (const [index, item] of Array.from(field.list.children).entries()) {
        item.setAttribute("aria-selected", String(index === field.active));
    }
    const activeItem = field.list.children[field.active];
    field.input.setAttribute("aria-activedescendant", activeItem.id);
    activeItem.scrollIntoView({ block: "nearest" });
}

async function lookup(field) {
    const q = field.input.value.trim();
    const country = field.name === "city" ? fields.country.input.value.trim() : "";
    if (q.length < 2 || q.length > 120 || country.length > 120) return null;
    if (field.name === "city" && !country) return null;

    const params = new URLSearchParams({ field: field.name, q, country });
    const key = params.toString();
    if (field.request?.key === key) return field.request.promise;
    field.request?.controller.abort();

    const revision = field.revision;
    const controller = new AbortController();
    const request = { key, controller };
    const timeout = setTimeout(() => controller.abort(), 5500);
    field.request = request;

    request.promise = (async () => {
        try {
            const response = await fetch(`${form.dataset.suggestionsUrl}?${params}`, {
                signal: controller.signal,
                cache: "no-store",
            });
            if (!response.ok) return null;
            const payload = await response.json();
            if (field.revision !== revision || controller.signal.aborted) return null;
            if (field.input.value.trim() !== q) return null;
            if (field.name === "city" && fields.country.input.value.trim() !== country) {
                return null;
            }
            return {
                revision,
                suggestions: Array.isArray(payload.suggestions)
                    ? payload.suggestions.filter(value => typeof value === "string")
                    : [],
                correction: typeof payload.correction === "string"
                    ? payload.correction
                    : null,
            };
        } catch {
            return null;
        } finally {
            clearTimeout(timeout);
            if (field.request === request) field.request = null;
        }
    })();

    return request.promise;
}

function scheduleSuggestions(field) {
    clearTimeout(field.timer);
    field.timer = setTimeout(async () => {
        const result = await lookup(field);
        if (
            result?.revision === field.revision &&
            document.activeElement === field.input &&
            !submitting
        ) showOptions(field, result.suggestions);
    }, 250);
}

async function correct(field, canApply) {
    if (field.suppressed || field.input.value.trim().length < 4) return false;
    const result = await lookup(field);
    if (
        !result?.correction ||
        result.revision !== field.revision ||
        field.suppressed ||
        !canApply()
    ) return false;

    const original = field.input.value;
    field.input.value = result.correction;
    invalidate(field);
    field.original = original;
    field.undo.hidden = false;
    field.input.classList.add("is-corrected");
    if (field.name === "country") resetCityScope();
    status.textContent = `Corrected ${original} to ${result.correction}. Undo is available.`;
    return true;
}

for (const field of Object.values(fields)) {
    field.input.setAttribute("role", "combobox");
    field.input.setAttribute("aria-autocomplete", "list");
    field.input.setAttribute("aria-controls", field.list.id);
    field.input.setAttribute("aria-expanded", "false");
    field.input.setAttribute("autocomplete", "off");

    field.input.addEventListener("input", event => {
        formRevision++;
        field.suppressed = false;
        clearCorrection(field);
        invalidate(field);
        if (field.name === "country") resetCityScope();
        status.textContent = "";
        if (!event.isComposing) scheduleSuggestions(field);
    });

    field.input.addEventListener("compositionend", () => scheduleSuggestions(field));

    field.input.addEventListener("keydown", event => {
        if (event.isComposing) return;
        if (event.key === "Escape") {
            invalidate(field);
            return;
        }
        if (!field.options.length) return;
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            moveOption(field, event.key === "ArrowDown" ? 1 : -1);
        } else if (event.key === "Enter" && field.active !== -1) {
            event.preventDefault();
            selectOption(field, field.options[field.active]);
        }
    });

    field.input.addEventListener("blur", () => {
        clearTimeout(field.timer);
        hideOptions(field);
        if (explorePointer || submitting) return;

        void correct(field, () =>
            !submitting && !explorePointer && document.activeElement !== field.input
        );
    });

    field.undo.addEventListener("click", () => {
        const original = field.original;
        if (original === null) return;
        field.input.value = original;
        field.suppressed = true;
        clearCorrection(field);
        invalidate(field);
        formRevision++;
        if (field.name === "country") resetCityScope();
        status.textContent = `Restored ${original}.`;
        field.input.focus();
    });
}

// Explore can blur a field before submit fires. Let submit own that correction.
explore.addEventListener("pointerdown", () => { explorePointer = true; });
window.addEventListener("pointerup", () => {
    setTimeout(() => { explorePointer = false; }, 0);
});
window.addEventListener("pointercancel", () => { explorePointer = false; });

form.addEventListener("submit", async event => {
    if (allowSubmit) return;
    event.preventDefault();
    if (submitting) return;

    submitting = true;
    const revision = formRevision;
    const unchanged = () => revision === formRevision;

    for (const field of Object.values(fields)) {
        clearTimeout(field.timer);
        hideOptions(field);
    }

    try {
        const correctedCountry = await correct(fields.country, unchanged);
        if (!unchanged()) return;
        const correctedCity = await correct(fields.city, unchanged);
        if (!unchanged() || correctedCountry || correctedCity) return;

        allowSubmit = true;
        form.requestSubmit(event.submitter || explore);
    } finally {
        allowSubmit = false;
        submitting = false;
    }
});
