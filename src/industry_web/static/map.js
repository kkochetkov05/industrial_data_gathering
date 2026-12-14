const mapElement = document.querySelector('#map');
const status = document.querySelector('#map-status');
const onlyVisible = document.querySelector('#visible-area');
const queryParams = new URLSearchParams(mapElement.dataset.query);
const initial = mapElement.dataset.bounds.split(',').map(Number);
const map = L.map(mapElement, {zoomSnap: 0.25, attributionControl: false, preferCanvas: true})
  .setView([51.9, 55.4], 6);
function showStatus(message) {
  status.hidden = !message;
  status.textContent = message;
}

const highlight = L.layerGroup().addTo(map);
map.on('popupclose', () => highlight.clearLayers());

async function openObject(version, run, point) {
  const query = '?run=' + encodeURIComponent(run);
  const link = document.createElement('a');
  link.href = '/record/' + version + query;
  link.textContent = 'Открыть карточку';
  const message = document.createElement('div');
  message.setAttribute('role', 'status');
  message.textContent = 'Загрузка геометрии…';
  const content = document.createElement('div');
  content.append(link, message);
  const popup = L.popup().setLatLng(point).setContent(content).openOn(map);
  try {
    const record = await getJSON('/api/map/' + version + query);
    if (!map.hasLayer(popup)) return;
    const source = record.source === 'SRC-OSM' ? 'OSM' : record.source === 'SRC-002' ? 'Метка ProductCenter' : record.source;
    link.textContent = source + ' · ' + record.name;
    message.remove();
    popup.update();
    const style = {color: '#9f2d20', weight: 2, fillOpacity: 0.22, interactive: false};
    L.geoJSON(record.geometry, {
      style,
      interactive: false,
      pointToLayer: (_, latlng) => L.circleMarker(latlng, {...style, radius: 7}),
    }).addTo(highlight);
  } catch {
    message.textContent = 'Геометрия недоступна.';
  }
}

const initialBounds = initial.length === 4 ? [[initial[1], initial[0]], [initial[3], initial[2]]] : null;
const boundary = loadMapContext(map, initialBounds, showStatus, console.warn);

const markers = L.layerGroup().addTo(map);
const shapes = L.layerGroup().addTo(map);
let frame = 0;
let extentRequest;

function renderMarkers(points) {
  markers.clearLayers();
  const buckets = new Map();
  const close = map.getZoom() >= 12;
  const overview = map.getZoom() < 9;
  const cellSize = overview ? 48 : 34;
  const markerSize = overview ? 24 : 30;
  for (const item of points) {
    const point = [item[3], item[2]];
    if (!map.getBounds().pad(0.1).contains(point)) continue;
    const pixels = map.project(point);
    const key = close ? String(item[0]) : Math.floor(pixels.x / cellSize) + ':' + Math.floor(pixels.y / cellSize);
    if (!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(item);
  }
  for (const [bucket, items] of buckets) {
    const [version, run, longitude, latitude] = items[0];
    const point = [latitude, longitude];
    if (items.length > 1) {
      const center = items.reduce(([lat, lng], item) => [lat + item[3], lng + item[2]], [0, 0])
        .map(value => value / items.length);
      const [x, y] = bucket.split(':').map(Number);
      const anchor = map.unproject([(x + 0.5) * cellSize, (y + 0.5) * cellSize]);
      L.marker(anchor, {
        icon: L.divIcon({html: String(items.length), className: overview ? 'map-group map-group-overview' : 'map-group',
          iconSize: [markerSize, markerSize]}),
        alt: items.length + ' объектов. Приблизить', title: items.length + ' объектов',
      }).on('click', () => map.setView(center, Math.min(12, map.getZoom() + 2))).addTo(markers);
    } else {
      L.circleMarker(point, {
        color: '#ca0610', radius: close ? 5 : 4, weight: 1, fillOpacity: 0.65, bubblingMouseEvents: false,
      }).on('click', () => openObject(version, run, point)).addTo(markers);
    }
  }
}

async function updateExtent(points, updateTable = true) {
  const request = ++frame;
  const extent = map.getBounds().toBBoxString();
  renderMarkers(points);
  shapes.clearLayers();
  const params = new URLSearchParams(queryParams);
  params.set('bounds', extent);
  if (map.getZoom() >= 12) {
    getJSON('/api/map/shapes?' + params).then(items => {
      if (request !== frame) return;
      for (const {version, run, geometry} of items) {
        L.geoJSON(geometry, {style: {color: '#a63b34', weight: 1, fillOpacity: 0.16}})
          .on('click', event => openObject(version, run, event.latlng)).addTo(shapes);
      }
    }).catch(() => { if (request === frame) showStatus('Контуры недоступны.'); });
  }
  if (!updateTable) return;
  if (!onlyVisible.checked) params.delete('bounds');
  const url = '/?' + params;
  extentRequest?.abort();
  extentRequest = new AbortController();
  try {
    const response = await fetch(url, {signal: extentRequest.signal});
    if (!response.ok) throw new Error();
    const documentPart = new DOMParser().parseFromString(await response.text(), 'text/html');
    for (const id of ['overview-stats', 'overview-records', 'overview-metrics']) {
      const replacement = documentPart.getElementById(id);
      if (replacement) document.getElementById(id).replaceWith(replacement);
    }
    const form = document.querySelector('#overview-filters form');
    form.elements.namedItem('bounds')?.remove();
    if (onlyVisible.checked) {
      const field = document.createElement('input');
      field.type = 'hidden';
      field.name = 'bounds';
      field.value = extent;
      form.append(field);
    }
    history.replaceState(null, '', url);
    showStatus(document.getElementById('mapped').textContent === '0' ? 'В видимой области нет записей с геометрией.' : '');
  } catch (error) {
    if (error.name !== 'AbortError') showStatus('Не удалось обновить выборку в видимой области.');
  }
}

Promise.all([boundary, getJSON('/api/map?' + queryParams)]).then(([, points]) => {
  updateExtent(points, false);
  map.on('moveend', () => updateExtent(points, onlyVisible.checked));
  onlyVisible.addEventListener('change', () => updateExtent(points));
}).catch(() => showStatus('Метки карты недоступны. Карточки можно открыть из таблицы.'));
