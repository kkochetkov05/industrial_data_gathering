async function getJSON(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(response.statusText);
  return response.json();
}

function loadMapContext(map, initialBounds, report, reportBackground) {
  map.createPane('map-context').style.zIndex = 350;
  const labelsPane = map.createPane('map-labels');
  labelsPane.style.zIndex = 625;
  labelsPane.setAttribute('aria-hidden', 'true');
  L.control.attribution({prefix: '<a href="https://leafletjs.com/">Leaflet</a>'})
    .addTo(map)
    .addAttribution('Данные © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>');

  const boundary = getJSON('/static/region.geojson').then(geometry => {
    const layer = L.geoJSON(geometry, {
      interactive: false, style: {color: '#a8adb4', weight: 1, fillColor: '#f0f0f0', fillOpacity: 0.6},
    }).addTo(map).bringToBack();
    if (initialBounds) map.fitBounds(initialBounds, {animate: false});
    else map.fitBounds(layer.getBounds(), {padding: [8, 8], animate: false});
  }).catch(() => {
    report('Граница области недоступна.');
  });

  const placeLabels = L.layerGroup().addTo(map);
  const placeZoom = {city: 0, town: 7, village: 9.5};

  function renderPlaces(places) {
    placeLabels.clearLayers();
    const zoom = map.getZoom();
    const size = map.getSize();
    const occupied = [];
    for (const {geometry, properties: {kind, name, population}} of places) {
      if (zoom < placeZoom[kind] && !(kind === 'town' && population >= 25000)) continue;
      const [lon, lat] = geometry.coordinates;
      const point = [lat, lon];
      if (!map.getBounds().contains(point)) continue;
      const {x, y} = map.latLngToContainerPoint(point);
      // shortcut: conservative label width for this font, use measured widths if more scripts are added.
      const width = name.length * (kind === 'city' ? 8 : 7) + 10;
      const left = x + width > size.x - 4;
      const box = {left: left ? x - width : x, right: left ? x : x + width, top: y - 10, bottom: y + 10};
      if (box.left < 4 || box.top < 4 || box.bottom > size.y - 20 || (box.left < 48 && box.top < 75)) continue;
      if (occupied.some(other => box.left < other.right && other.left < box.right &&
          box.top < other.bottom && other.top < box.bottom)) continue;
      occupied.push(box);
      const label = document.createElement('span');
      label.textContent = name;
      L.marker(point, {
        pane: 'map-labels', interactive: false, keyboard: false,
        icon: L.divIcon({html: label, className: `map-place map-place-${kind}${left ? ' map-place-left' : ''}`,
          iconSize: [0, 0], iconAnchor: [0, 0]}),
      }).addTo(placeLabels);
    }
  }

  Promise.all([boundary, getJSON('/static/basemap.geojson')]).then(([, data]) => {
    const places = data.features.filter(feature => feature.geometry.type === 'Point');
    L.geoJSON(data, {
      pane: 'map-context', interactive: false,
      filter: feature => feature.geometry.type !== 'Point',
      style: feature => feature.properties.kind === 'river'
        ? {color: '#809faf', weight: 1.4, opacity: 0.8}
        : {color: '#b3aea7', weight: 1, opacity: 0.7},
    }).addTo(map);
    renderPlaces(places);
    map.on('moveend', () => renderPlaces(places));
  }).catch(() => reportBackground('Подложка карты недоступна.'));
  return boundary;
}
