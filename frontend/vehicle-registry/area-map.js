import {backendRequest} from './api.js';

function useArea(areaId) {
  const registration = new URL('registration.html', import.meta.url);
  registration.searchParams.set('area_id', areaId);
  location.assign(registration);
}

function createAreaMap() {
  const endpoint = '/api/vehicle-registry/temporary/area-map';
  const form = document.getElementById('registration-area-pin');
  const save = form.querySelector('button');
  const status = document.getElementById('registration-map-status');
  const leaflet = window.L;
  const pins = new Map();
  let map, draft, areaLayer;

  function selectDraft(point) {
    if (!draft) {
      draft = leaflet.marker(point, {draggable: true, title: 'จุดร่างพื้นที่',
        icon: leaflet.divIcon({className: 'registration-area-draft', iconSize: [18, 18]})}).addTo(map);
      draft.on('dragend', () => selectDraft(draft.getLatLng()));
    }
    draft.setLatLng(point);
    save.disabled = false;
    status.textContent = 'จุดพื้นที่ ' + point.lat.toFixed(6) + ', ' + point.lng.toFixed(6);
  }

  function showArea(area) {
    pins.set(area.area_id, area);
    const controls = document.createElement('div');
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = 'ใช้พื้นที่ ' + area.area_name;
    button.addEventListener('click', () => useArea(area.area_id));
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.className = 'secondary';
    edit.textContent = 'แก้ตำแหน่ง';
    edit.addEventListener('click', () => {
      form.elements.area_id.value = area.area_id;
      form.elements.area_id.dispatchEvent(new Event('change'));
      map.closePopup();
    });
    controls.append(button, edit);
    leaflet.circleMarker([area.latitude, area.longitude], {
      radius: 8, color: '#52ac72', fillOpacity: .8, bubblingMouseEvents: false,
    })
      .bindPopup(controls).addTo(areaLayer);
  }

  form.elements.area_id.addEventListener('change', () => {
    const areaId = form.elements.area_id.value;
    form.elements.name.disabled = Boolean(areaId);
    form.elements.name.closest('label').hidden = Boolean(areaId);
    const existing = pins.get(areaId);
    if (existing) selectDraft(leaflet.latLng(existing.latitude, existing.longitude));
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!draft) return;
    const point = draft.getLatLng();
    save.disabled = true;
    try {
      const areaId = form.elements.area_id.value;
      const reference = areaId ? {area_id: areaId} : {name: form.elements.name.value};
      const created = await backendRequest(endpoint, null, new AbortController().signal, false,
        {...reference, latitude: point.lat, longitude: point.lng});
      draft.remove();
      draft = null;
      form.reset();
      useArea(created.area_id);
    } catch (error) {
      status.textContent = error.message;
    } finally {
      save.disabled = !draft;
    }
  });

  async function show() {
    if (!leaflet) {
      status.textContent = 'เปิดแผนที่ไม่ได้';
      return;
    }
    map = leaflet.map('registration-map').setView([13.7563, 100.5018], 11);
    leaflet.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19, attribution: '&copy; OpenStreetMap contributors',
    }).addTo(map);
    areaLayer = leaflet.layerGroup().addTo(map);
    map.on('click', event => selectDraft(event.latlng.wrap()));
    const signal = new AbortController().signal;
    const [cameras, areas, catalog] = await Promise.allSettled([
      backendRequest('/api/camera-registry/configured', null, signal),
      backendRequest(endpoint, null, signal),
      backendRequest('/api/vehicle-registry/temporary', {limit: 1}, signal),
    ]);
    const points = [];
    if (cameras.status === 'fulfilled') {
      for (const camera of cameras.value) {
        if (!Number.isFinite(camera.latitude) || !Number.isFinite(camera.longitude)) continue;
        const point = [camera.latitude, camera.longitude];
        const label = document.createElement('span');
        label.textContent = camera.name;
        leaflet.circleMarker(point, {radius: 6, color: '#65b9ed', fillOpacity: .8})
          .bindTooltip(label).addTo(map);
        points.push(point);
      }
    }
    if (areas.status === 'fulfilled') {
      for (const area of areas.value) {
        showArea(area);
        points.push([area.latitude, area.longitude]);
      }
    }
    if (catalog.status === 'fulfilled') {
      form.elements.area_id.append(...catalog.value.areas.map(area => new Option(area.area_name, area.area_id)));
    }
    if (points.length) map.fitBounds(points, {padding: [24, 24], maxZoom: 16});
    const failures = [cameras, areas, catalog].filter(result => result.status === 'rejected');
    if (failures.length) status.textContent = failures.map(result => result.reason.message).join(' · ');
  }

  return {show};
}

void createAreaMap().show();
