import { apiConfig } from "./modules/config.js";

let map;
let markersLayer;
let routeLayer;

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
function drawMapForDay(day) {
    if (!map) return;
    markersLayer.clearLayers();
    routeLayer.clearLayers();

    // Read the JSON data block from the HTML
    const dataEl = document.getElementById("itinerary-data");
    if (!dataEl) return;
    const data = JSON.parse(dataEl.textContent);

    // Filter stops and routes for the current day
    const dayStops = data.stops.filter(s => s.day == day);
    const route = data.routes[day];

    // 1. Draw Markers
    const latlngs = [];
    dayStops.forEach(stop => {
        const latlng = [stop.lat, stop.lon];
        latlngs.push(latlng);
        const popup = document.createElement("span");
        popup.textContent = stop.name;
        L.marker(latlng).addTo(markersLayer).bindPopup(popup);
    });

    // 2. Draw Route
    if (route && route.geometry) {
        // The geometry comes back as GeoJSON from Geoapify, which Leaflet draws natively
        L.geoJSON(route.geometry, {
            style: { color: '#0E3B5C', weight: 4, opacity: 0.8 }
        }).addTo(routeLayer);

        // Optional: Log the distance/duration to the console
        const km = (route.distance / 1000).toFixed(1);
        const mins = Math.round(route.duration / 60);
        console.log(`Day ${day} Route: ${km}km, ${mins} mins`); 
    } else if (dayStops.length > 1) {
        // Fallback: If routing fails, draw a straight dashed line
        L.polyline(latlngs, { color: 'gray', dashArray: '5, 5' }).addTo(routeLayer);
    }

    // Fit map bounds to show everything
    if (latlngs.length > 0) {
        map.fitBounds(latlngs, { padding: [50, 50] });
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