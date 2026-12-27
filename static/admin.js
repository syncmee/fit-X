(() => {
  const root = document.body.dataset.adminRoot;
  const inAdmin = url => url.origin === location.origin && url.pathname.startsWith(root);
  const menu = () => document.getElementById('adminMenu');
  const charts = [];
  let chartLibrary;

  async function drawCharts() {
    const plots = document.querySelectorAll('canvas[data-series]');
    if (!plots.length) return;
    chartLibrary ??= new Promise(resolve => {
      const script = document.createElement('script');
      script.src = 'https://cdn.jsdelivr.net/npm/chart.js@4';
      script.onload = () => resolve(window.Chart);
      script.onerror = () => resolve(null);
      document.head.append(script);
    });
    const Chart = await chartLibrary;
    if (!Chart) chartLibrary = null;
    for (const canvas of plots) {
      if (!canvas.isConnected) continue;
      if (!Chart) {
        const message = document.createElement('p');
        message.className = 'chart-message';
        message.textContent = 'Chart unavailable. Check your connection and reload.';
        canvas.replaceWith(message);
        continue;
      }
      const bars = canvas.id === 'analyticsChart';
      const colors = {Workouts: '#fef08a', Joined: '#fef08a', Failed: '#ff8585'};
      const datasets = Object.entries(JSON.parse(canvas.dataset.series)).map(([label, data]) => {
        const color = colors[label] || '#4ade80';
        return {label, data, borderColor: color, backgroundColor: color + (bars ? 'bb' : '20'),
          tension: .3, pointRadius: 0, borderWidth: bars ? 0 : 2, fill: !bars};
      });
      Chart.defaults.color = '#9ca3af';
      Chart.defaults.font.family = 'Inter, sans-serif';
      charts.push(new Chart(canvas, {
        type: bars ? 'bar' : 'line',
        data: {labels: JSON.parse(canvas.dataset.labels), datasets},
        options: {
          animation: false,
          interaction: {mode: 'index', intersect: false},
          plugins: {legend: {display: datasets.length > 1, labels: {boxWidth: 10}}},
          scales: {
            x: {ticks: {maxTicksLimit: 8, maxRotation: bars ? 30 : 0}},
            y: {beginAtZero: true, ticks: {precision: 0}}
          }
        }
      }));
    }
  }

  function syncConnection() {
    document.getElementById('offlineStatus').hidden = navigator.onLine;
    document.querySelectorAll('form button').forEach(button => {
      button.disabled = !navigator.onLine;
    });
  }
  addEventListener('online', syncConnection);
  addEventListener('offline', syncConnection);
  addEventListener('pageshow', syncConnection);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && menu().open) {
      menu().open = false;
      menu().querySelector('summary').focus();
    }
  });
  syncConnection();
  drawCharts();
  if (!window.fetch || !window.AbortController || !history.pushState) return;

  let request;
  async function visit(url, {body, form, back} = {}) {
    // Only cancel reads. Never automatically replay a write.
    if (request?.writing) {
      if (back) location.reload();
      return;
    }
    request?.controller.abort();
    const controller = new AbortController();
    request = {controller, writing: !!body};
    const main = document.querySelector('main');
    const error = document.getElementById('adminError');
    error.hidden = true;
    main.setAttribute('aria-busy', 'true');
    form?.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, {method: body ? 'POST' : 'GET', body,
        signal: controller.signal, mode: 'same-origin', cache: 'no-store'});
      const destination = new URL(response.url);
      if (!inAdmin(destination)) {
        location.assign(destination.href);
        return;
      }
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (controller.signal.aborted) return;
      const next = doc.querySelector('main');
      const aside = doc.querySelector('aside');
      const validation = next?.querySelectorAll('.notice.error:not([hidden])');
      if (body && validation?.length) {
        // Keep the user's current form, including custom announcement HTML.
        error.textContent = Array.from(validation, n => n.textContent).join(' ');
        error.hidden = false;
        error.scrollIntoView({block: 'nearest'});
        return;
      }
      if (!response.ok || !next || !aside) throw new Error('Admin view unavailable');
      if (!back && location.href !== destination.href) history.pushState(null, '', destination.href);
      charts.splice(0).forEach(chart => chart.destroy());
      document.querySelector('aside').replaceWith(aside);
      main.replaceWith(next);
      document.title = doc.title;
      syncConnection();
      drawCharts();
      window.scrollTo(0, 0);
      const title = next.querySelector('h1');
      if (title) {
        title.tabIndex = -1;
        title.focus({preventScroll: true});
      }
    } catch (err) {
      if (controller.signal.aborted) return;
      if (!body && navigator.onLine) {
        if (back) location.reload();
        else location.assign(url);
        return;
      }
      error.textContent = body ? 'Could not confirm the change. Check the record before trying again.'
        : 'Reconnect to load this section.';
      error.hidden = false;
      error.scrollIntoView({block: 'nearest'});
    } finally {
      main.removeAttribute('aria-busy');
      form?.removeAttribute('aria-busy');
      if (request?.controller === controller) request = null;
    }
  }

  document.addEventListener('click', event => {
    if (!menu().contains(event.target)) menu().open = false;
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || link.target || link.hasAttribute('download')) return;
    const url = new URL(link.href);
    if (!inAdmin(url) || url.pathname.endsWith('.csv') || url.hash) return;
    event.preventDefault();
    menu().open = false;
    visit(url);
  });
  document.addEventListener('submit', event => {
    if (event.defaultPrevented || event.submitter?.formTarget || event.submitter?.hasAttribute('formaction')) return;
    const form = event.target;
    const url = new URL(form.getAttribute('action') || location.href, location.href);
    if (form.target || !inAdmin(url)) return;
    event.preventDefault();
    if (!navigator.onLine || form.hasAttribute('aria-busy')) return;
    const data = new FormData(form);
    if (form.method === 'get') url.search = new URLSearchParams(data);
    visit(url, {form, body: form.method === 'post' ? data : undefined});
  });
  addEventListener('popstate', () => visit(new URL(location.href), {back: true}));
})();
