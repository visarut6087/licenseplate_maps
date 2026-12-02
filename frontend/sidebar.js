(() => {
  'use strict';

  const icons = {
    brand: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M7 12h3m4 0h3M7 9h10m-10 6h10"/>',
    dashboard: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    live: '<rect x="3" y="5" width="18" height="13" rx="2"/><path d="M8 21h8m-9-9h3l2-3 2 6 2-3h2"/>',
    video: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m10 9 5 3-5 3z"/>',
    map: '<path d="M20 10c0 5-8 11-8 11S4 15 4 10a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="2.5"/>',
    registry: '<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 8h6m-6 4h6m-6 4h4"/>',
    integration: '<rect x="9" y="3" width="6" height="5" rx="1"/><rect x="3" y="16" width="6" height="5" rx="1"/><rect x="15" y="16" width="6" height="5" rx="1"/><path d="M12 8v4m-6 4v-4h12v4"/>',
    logs: '<path d="M9 6h12M9 12h12M9 18h12M3 6h1m-1 6h1m-1 6h1"/>',
    alerts: '<path d="M18 9a6 6 0 0 0-12 0c0 6-3 6-3 8h18c0-2-3-2-3-8m-8 11a2 2 0 0 0 4 0"/>',
    reports: '<path d="M3 3v18h18M8 16v-4m5 4V8m5 8V5"/>',
    collapse: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M9 5v14m7-10-3 3 3 3"/>',
    expand: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M9 5v14m4-10 3 3-3 3"/>',
    menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
    close: '<path d="m6 6 12 12M18 6 6 18"/>',
  };
  const sections = [
    ['Overview', [
      ['Dashboard', 'dashboard'],
      ['Live Monitoring', 'live', 'index.html', 'camera-tab'],
      ['MP4 Testing', 'video', 'video.html', 'video-tab'],
      ['Camera Management & Map', 'map', 'cameras.html', 'map-tab'],
      ['Maps Management', 'map', 'maps-management.html', 'maps-management-tab'],
    ]],
    ['Vehicle & Events', [
      ['Vehicle Lookup', 'registry', 'vehicle-registry/index.html', 'vehicle-lookup-tab'],
      ['Vehicle Registration', 'registry', 'vehicle-registry/registration.html', 'vehicle-registration-tab'],
      ['Central Integration', 'integration'],
      ['Detection Logs', 'logs', 'detection-logs.html', 'detection-logs-tab'],
      ['Alerts & Watchlist', 'alerts', 'alerts.html', 'alerts-tab'],
    ]],
    ['Management', [['Reports & Analytics', 'reports', 'reports-analytics.html', 'reports-analytics-tab']]],
  ];
  const icon = (name) => '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" '
    + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + icons[name] + '</svg>';
  const brand = '<span class="sidebar-mark">' + icon('brand') + '</span><span class="sidebar-brand-text">'
    + '<strong>ทะเบียนรถ</strong><small>ระบบตรวจจับและอ่านป้ายทะเบียน</small></span>';
  const shell = document.querySelector('.app-shell');
  const rail = document.querySelector('.sidebar-rail');
  const bar = document.querySelector('.sidebar-mobile-bar');
  const root = new URL('.', document.currentScript.src);
  const route = location.pathname.endsWith('/') ? location.pathname + 'index.html' : location.pathname;
  const menu = document.createElement('aside');
  menu.className = 'app-sidebar';
  menu.id = 'app-sidebar';
  menu.innerHTML = '<div class="sidebar-brand">' + brand + '</div>'
    + '<button type="button" id="sidebar-close" class="sidebar-icon-button" aria-label="ปิดเมนู">' + icon('close') + '</button>'
    + '<nav class="sidebar-nav" aria-label="เมนูหลัก">'
    + sections.map(([heading, items]) => '<div class="sidebar-group"><p class="sidebar-group-title">' + heading + '</p><ul>'
      + items.map(([label, symbol, href, id]) => {
        const content = icon(symbol) + '<span class="sidebar-label">' + label + '</span>';
        const target = href && new URL(href, root).pathname;
        const link = route.slice(root.pathname.length).includes('/') ? target : href;
        return href
          ? '<li><a class="sidebar-item" id="' + id + '" href="' + link + '" title="' + label + '"'
            + (target === route ? ' aria-current="page"' : '') + '>' + content + '</a></li>'
          : '<li><span class="sidebar-item upcoming" aria-disabled="true" title="' + label + ' · Coming Soon">'
            + content + '<small class="sidebar-soon">Coming Soon</small></span></li>';
      }).join('') + '</ul></div>').join('')
    + '</nav><div class="sidebar-footer"><div class="connection" role="status" title="สถานะการเชื่อมต่อ backend">'
    + '<i id="connection-dot" aria-hidden="true"></i><span id="connection">กำลังเชื่อมต่อ API</span></div>'
    + '<button type="button" id="sidebar-collapse" class="sidebar-icon-button" aria-controls="app-sidebar"></button></div>';
  bar.innerHTML = '<div class="sidebar-brand">' + brand + '</div>'
    + '<button type="button" id="sidebar-open" class="sidebar-icon-button" aria-label="เปิดเมนู" aria-haspopup="dialog" '
    + 'aria-controls="navigation-drawer" aria-expanded="false">' + icon('menu') + '</button>';
  const drawer = document.createElement('dialog');
  drawer.id = 'navigation-drawer';
  drawer.setAttribute('aria-label', 'เมนูหลัก');
  document.body.append(drawer);

  const collapse = menu.querySelector('#sidebar-collapse');
  const close = menu.querySelector('#sidebar-close');
  const open = bar.querySelector('#sidebar-open');
  const connection = menu.querySelector('#connection');
  const dot = menu.querySelector('#connection-dot');
  const narrow = window.matchMedia('(max-width: 900px)');
  const prefKey = 'plate_sidebar_collapsed';
  let collapsed = false;
  try { collapsed = localStorage.getItem(prefKey) === 'true'; } catch {}

  function syncPreference() {
    shell.dataset.collapsed = String(collapsed);
    collapse.setAttribute('aria-expanded', String(!collapsed));
    const label = collapsed ? 'ขยายแถบเมนู' : 'ย่อแถบเมนู';
    collapse.setAttribute('aria-label', label);
    collapse.title = label;
    collapse.innerHTML = icon(collapsed ? 'expand' : 'collapse');
  }

  function syncLayout() {
    if (drawer.open) drawer.close();
    (narrow.matches ? drawer : rail).append(menu);
  }

  collapse.addEventListener('click', () => {
    collapsed = !collapsed;
    try { localStorage.setItem(prefKey, String(collapsed)); } catch {}
    syncPreference();
  });
  open.addEventListener('click', () => {
    if (!narrow.matches || drawer.open) return;
    drawer.showModal();
    open.setAttribute('aria-expanded', 'true');
    close.focus();
  });
  close.addEventListener('click', () => drawer.close());
  drawer.addEventListener('close', () => {
    open.setAttribute('aria-expanded', 'false');
    if (narrow.matches) open.focus();
  });
  drawer.addEventListener('click', (event) => {
    if (event.target === drawer) drawer.close();
  });
  drawer.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') event.stopPropagation();
  });
  menu.querySelector('nav').addEventListener('click', (event) => {
    if (drawer.open && event.target.closest('a')) drawer.close();
  });
  narrow.addEventListener('change', syncLayout);
  document.addEventListener('plate:connection', ({ detail: online }) => {
    const message = online ? 'เชื่อมต่อ API แล้ว' : 'เชื่อมต่อ API ไม่สำเร็จ';
    if (connection.textContent !== message) connection.textContent = message;
    connection.parentElement.title = message;
    dot.classList.toggle('online', online);
    dot.classList.toggle('offline', !online);
  });
  syncPreference();
  syncLayout();
})();
