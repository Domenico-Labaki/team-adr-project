import { apiConfig } from "./modules/config.js";

let map;
let markersLayer;
let routeLayer;
let mapRevision = 0;
const loadedDays = new Map();

// --- 1. INITIALIZE THE MAP ---
document.addEventListener("DOMContentLoaded", () => {
    const mapBox = document.getElementById("itinerary-map");
    if (!mapBox || !window.L) return;

    // Unhide the map (Ryan's HTML has it hidden by default)
    mapBox.hidden = false;

    const lat = parseFloat(mapBox.dataset.lat) || 48.85;
    const lon = parseFloat(mapBox.dataset.lon) || 2.35;

    // Create the map
    map = L.map(mapBox).setView([lat, lon], 13);
    
    // Add the Geoapify tiles
    L.tileLayer(`${apiConfig.geoapifyTileUrl}?apiKey=${apiConfig.geoapifyKey}`, {
        attribution: 'Powered by Geoapify | © OpenStreetMap'
    }).addTo(map);

    markersLayer = L.layerGroup().addTo(map);
    routeLayer = L.layerGroup().addTo(map);

    // JS is running: show the day switcher (hidden in the HTML so it never appears without JS)
    const switcher = document.getElementById("day-switcher");
    if (switcher) switcher.hidden = false;

    // Setup day buttons
    document.querySelectorAll('.day-btn').forEach(btn => {
        btn.addEventListener('click', function() {
            showDay(this.dataset.day);
        });
    });

    // Draw the first day automatically
    const firstDayCard = document.querySelector('.day-card');
    if (firstDayCard) {
        // Manually trigger the first day button to highlight it
        const firstBtn = document.querySelector('.day-btn');
        if (firstBtn) firstBtn.classList.add('active');
        
        showDay(firstDayCard.dataset.day);
    }

    // Fix map sizing in case it was hidden on load
    setTimeout(() => map.invalidateSize(), 200);
});

// --- 2. DAY SWITCHER ---
window.showDay = function(day) {
    // Highlight the active button
    document.querySelectorAll('.day-btn').forEach(btn => btn.classList.remove('active'));
    const activeBtn = Array.from(document.querySelectorAll('.day-btn')).find(b => b.dataset.day == day);
    if (activeBtn) activeBtn.classList.add('active');
    document.querySelectorAll('.day-btn').forEach(btn => btn.setAttribute('aria-pressed', btn === activeBtn ? 'true' : 'false'));

    // Hide all day cards, show the selected one
    document.querySelectorAll('.day-card').forEach(card => {
        card.hidden = card.dataset.day != day;
    });

    // Draw the map for this day
    drawMapForDay(day);
};

// --- 3. DRAWING THE MAP ---
async function drawMapForDay(day) {
    if (!map) return;
    const revision = ++mapRevision;
    markersLayer.clearLayers();
    routeLayer.clearLayers();
    const mapBox = document.getElementById("itinerary-map");
    const status = document.getElementById("itinerary-map-status");
    status.textContent = "Loading stops and walking routes…";

    let pending = loadedDays.get(day);
    if (!pending) {
        const url = mapBox.dataset.dayMapUrl.replace(/\/0\/map$/, `/${day}/map`);
        pending = fetch(url).then((response) => {
            if (!response.ok) throw new Error("Map unavailable");
            return response.json();
        }).catch((error) => {
            loadedDays.delete(day);
            throw error;
        });
        loadedDays.set(day, pending);
    }

    try {
        const { segments } = await pending;
        if (revision !== mapRevision) return;
        const points = [];
        for (const { stops, route } of segments) {
            const segmentPoints = stops.map((stop) => {
                const popup = document.createElement("span");
                popup.textContent = stop.name;
                document.querySelectorAll(`[data-stop-name="${stop.stop_id}"]`).forEach((name) => {
                    name.textContent = stop.name;
                });
                const position = [stop.lat, stop.lon];
                L.marker(position).addTo(markersLayer).bindPopup(popup);
                return position;
            });
            points.push(...segmentPoints);
            if (route?.geometry) {
                L.geoJSON(route.geometry, {
                    style: { color: "#0E3B5C", weight: 4, opacity: 0.8 },
                }).addTo(routeLayer);
            } else if (segmentPoints.length > 1) {
                L.polyline(segmentPoints, { color: "gray", dashArray: "5, 5" }).addTo(routeLayer);
            }
        }
        if (points.length) map.fitBounds(points, { padding: [50, 50], maxZoom: 17 });
        status.textContent = points.length ? "" : "Map locations are unavailable for these stops.";
    } catch {
        if (revision === mapRevision) status.textContent = "The map is unavailable. Select this day to retry.";
    }
}

// --- 4. REORDERING CONTROLS ---
window.moveStop = function(button, direction) {
    const row = button.closest('.stop-order-row');
    const day = row.dataset.day;
    // Only swap with a neighbouring stop of the same day (never with the <legend> or another day)
    const sameDay = (el) => el && el.classList.contains('stop-order-row') && el.dataset.day === day;

    if (direction === 'up' && sameDay(row.previousElementSibling)) {
        row.parentNode.insertBefore(row, row.previousElementSibling);
    } else if (direction === 'down' && sameDay(row.nextElementSibling)) {
        row.parentNode.insertBefore(row.nextElementSibling, row);
    }

    updatePositions(row.parentNode, day);
    button.focus();
};

function updatePositions(container, day) {
    // Renumber this day's stops 1, 2, 3... in their new order (the form sends these values)
    let pos = 1;
    container.querySelectorAll('.stop-order-row').forEach(r => {
        if (r.dataset.day === day) {
            r.querySelector('.position-input').value = pos++;
        }
    });
}
