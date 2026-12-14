const mapElement = document.querySelector('.concentration-map');
if (mapElement) {
  const cells = JSON.parse(document.querySelector('#osm-cells').textContent);
  const selected = cells.find(cell => cell.id === mapElement.dataset.selected);
  const steps = Array.from(document.querySelectorAll('.map-legend [data-max]'));
  const message = document.querySelector('#osm-map-status');
  const map = L.map(mapElement, {zoomSnap: 0.25, attributionControl: false, scrollWheelZoom: false})
    .setView([51.9, 55.4], 6);
  function showMessage(text) {
    message.hidden = false;
    message.textContent = text;
  }
  const boundary = loadMapContext(map, selected?.bounds, showMessage, showMessage);
  for (const cell of cells) {
    const active = selected === cell;
    const step = steps.find(item => !item.dataset.max || cell.total <= Number(item.dataset.max));
    const rectangle = L.rectangle(cell.bounds, {
      color: active ? '#301613' : '#9f2d20',
      weight: active ? 2 : 0.5,
      fillColor: step.dataset.color,
      fillOpacity: 0.8,
      className: 'osm-cell',
    }).addTo(map);
    rectangle.bindTooltip(cell.id + ' · ' + cell.total, {sticky: true});
    function selectCell() {
      const url = new URL(location.href);
      url.searchParams.set('cell', cell.id);
      url.searchParams.delete('page');
      url.searchParams.delete('element');
      url.hash = 'drilldown';
      location.assign(url);
    }
    rectangle.on('click', selectCell);
    const path = rectangle.getElement();
    path.setAttribute('tabindex', '0');
    path.setAttribute('role', 'link');
    path.setAttribute('aria-label', `Ячейка ${cell.id}, элементов ${cell.total}`);
    if (active) path.setAttribute('aria-current', 'location');
    path.addEventListener('keydown', event => {
      if (event.key === 'Enter') selectCell();
    });
  }
  if (mapElement.dataset.geometry) {
    Promise.all([boundary, getJSON(mapElement.dataset.geometry)]).then(([, record]) => {
      const style = {color: '#1d1e25', weight: 3, fillColor: '#f6c7bc', fillOpacity: 0.35};
      const shape = L.geoJSON(record.geometry, {
        style, className: 'osm-selected-geometry',
        pointToLayer: (_, point) => L.circleMarker(point, {...style, className: 'osm-selected-geometry', radius: 8}),
      }).addTo(map);
      map.fitBounds(shape.getBounds(), {padding: [22, 22], maxZoom: 16, animate: false});
      mapElement.dataset.geometryShown = record.geometry.type;
      showMessage('Показана исходная геометрия: ' + record.name);
    }).catch(() => showMessage('Не удалось открыть выбранную геометрию.'));
  }
}
