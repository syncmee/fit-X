// Shared by the dashboard's server-rendered forms, including refreshed sections.
const byId = id => document.getElementById(id);
function connectionStatus() {
  byId('offlineBanner').hidden = navigator.onLine;
}
window.addEventListener('online', connectionStatus);
window.addEventListener('offline', connectionStatus);
connectionStatus();

function showToast(message, error = false, undo = null) {
  const toast = document.createElement('div');
  toast.className = 'flex items-center max-w-lg mx-auto px-3 gap-2 text-sm';
  const text = document.createElement('span');
  text.className = error ? 'flex-1 text-red-300' : 'flex-1 text-green';
  text.textContent = message;
  toast.append(text);
  if (!undo && !error) {
    // Keep controls reachable during rapid logs. Undo and errors stay actionable.
    byId('toastStack').querySelector('.confirmation')?.remove();
    toast.classList.add('confirmation');
  }

  let timer;
  function close() {
    clearTimeout(timer);
    toast.remove();
  }
  function addButton(label, callback) {
    const button = document.createElement('button');
    button.textContent = label;
    button.onclick = () => { close(); callback?.(); };
    toast.append(button);
    return button;
  }
  if (undo) {
    addButton('Undo', undo.cancel);
    addButton('×', undo.commit).setAttribute('aria-label', 'Dismiss and remove now');
  } else {
    addButton('×').setAttribute('aria-label', 'Dismiss');
  }
  byId('toastStack').append(toast);
  timer = setTimeout(() => { close(); undo?.commit(); }, undo || error || message.length > 64 ? 6500 : 3000);
  return close;
}

document.querySelectorAll('[data-toast]').forEach(el => showToast(el.textContent.trim(), el.classList.contains('text-red-200')));

async function fetchJSON(url, options = {}) {
  if (!navigator.onLine) throw new Error('Reconnect to continue. Nothing was sent.');
  let response;
  try {
    response = await fetch(url, {...options, headers: {'X-Requested-With': 'fetch'}, cache: 'no-store'});
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new Error('Connection interrupted. Check your log before trying again.');
  }
  const data = await response.json().catch(() => null);
  if (!response.ok || !data?.ok) {
    throw new Error(data?.error || (response.status === 429 ? 'Too many requests. Try again shortly.' : 'Could not confirm the result. Check your connection and log.'));
  }
  return data;
}

function markBusy(el, busy) {
  if (busy) el.setAttribute('aria-busy', 'true');
  else el.removeAttribute('aria-busy');
  if (el.matches('button')) el.disabled = busy;
  el.querySelectorAll('button').forEach(button => button.disabled = busy);
}

const mealDialog = byId('mealModal');
const preview = byId('mealPreviewForm');
const confirmMeal = byId('mealConfirmForm');
const manual = byId('manualMealForm');
const description = byId('mealText');
const results = byId('foodResults');
const rows = byId('mealItems');
let searchSequence = 0;
const cancelMealVoice = window.bindDictation?.(byId('voiceMeal'), description, mealError);
let previousFocus;
let previewRequest;

function mealScreen(panel) {
  cancelMealVoice?.();
  ++searchSequence;
  byId('mealError').textContent = '';
  const start = byId('mealStart');
  for (const node of [start, confirmMeal, manual]) node.classList.toggle('hidden', node !== panel);
  byId('mealBack').classList.toggle('hidden', panel === start);
  mealDialog.querySelector('.modal-content').scrollTop = 0;
}

function focusMealStep() {
  byId('mealTitle').focus({preventScroll: true});
}

function openMealModal(mealType = byId('mealTypeSelect').dataset.defaultMeal || 'snack') {
  previousFocus = document.activeElement.closest('button, a, [role="button"]');
  byId('mealTypeSelect').value = mealType;
  mealDialog.classList.add('active');
  mealScreen(byId('mealStart'));
  focusMealStep();
  findFood('');
}

function closeMealModal() {
  if (!mealDialog.classList.contains('active')) return;
  if (previewRequest) previewRequest.abort();
  else if (mealDialog.querySelector('form[aria-busy]')) return;
  ++searchSequence;
  cancelMealVoice?.();
  mealDialog.classList.remove('active');
  previousFocus?.focus({preventScroll: true});
}
mealDialog.addEventListener('click', e => { if (e.target === mealDialog) closeMealModal(); });
function backToMeals() {
  mealScreen(byId('mealStart'));
  findFood('');
}
byId('mealBack').onclick = backToMeals;
byId('showManual').onclick = () => { mealScreen(manual); focusMealStep(); };

function mealError(error) {
  byId('mealError').textContent = error.message;
  mealDialog.querySelector('.modal-content').scrollTop = 0;
}

function updateTotal() {
  let kcal = 0;
  for (const row of rows.children) {
    const fields = row.querySelector('fieldset').elements;
    row.querySelector('[data-name]').textContent = fields.namedItem('name').value || 'Unnamed food';
    row.querySelector('[data-portion]').textContent = fields.namedItem('portion').value;
    const calories = fields.namedItem('calories').value;
    row.querySelector('[data-energy]').textContent = calories ? calories + ' kcal' : 'Add kcal';
    kcal += Number(calories);
  }
  const count = rows.children.length;
  byId('mealTotal').textContent = count + (count === 1 ? ' item' : ' items') + ' · ' + kcal + ' kcal';
}
rows.addEventListener('input', updateTotal);
rows.addEventListener('invalid', event => {
  event.target.closest('details').open = true;
}, true);

function reviewMeal(items) {
  if (!items.length) return mealError(new Error('No foods found. Try another description.'));
  rows.replaceChildren();
  for (const item of items) {
    const row = byId('mealRow').content.firstElementChild.cloneNode(true);
    for (const input of row.querySelectorAll('input')) {
      input.value = input.name === 'calories' && !item.calories ? '' : item[input.name];
    }
    row.open = items.length === 1 || !!row.querySelector('input:invalid');
    row.querySelector('button').onclick = () => {
      const next = row.nextElementSibling || row.previousElementSibling;
      row.remove();
      if (next) next.querySelector('summary').focus();
      else { backToMeals(); focusMealStep(); }
      updateTotal();
    };
    rows.append(row);
  }
  mealScreen(confirmMeal);
  updateTotal();
  if (items.some(item => !item.calories)) mealError(new Error('Some foods are unknown. Enter calories before saving.'));
}

async function findFood(query, yesterday = false) {
  const seq = ++searchSequence;
  const search = byId('searchFoods');
  const slot = byId('mealTypeSelect').value;
  const params = new URLSearchParams(yesterday ? {yesterday: slot} : {q: query});
  byId('mealError').textContent = '';
  results.textContent = 'Looking up foods…';
  try {
    const data = await fetchJSON(search.dataset.url + '?' + params);
    if (seq !== searchSequence) return;
    if (yesterday && data.items.length) {
      results.replaceChildren();
      return reviewMeal(data.items);
    }
    results.replaceChildren();
    if (!data.items.length) {
      results.textContent = yesterday ? `Nothing logged for ${slot} yesterday. Choose another meal or try Recent.`
        : query ? 'No matches. Try Preview meal or enter manually.' : 'Your recent meals will appear here.';
    }
    for (const item of data.items) {
      const line = document.createElement('div');
      line.className = 'flex items-center bg-white/5 rounded-lg';
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'flex-1 min-w-0 text-left p-2 text-white break-words';
      button.textContent = item.name + ' · ' + item.portion + ' · ' + item.calories + ' kcal';
      button.onclick = () => reviewMeal([item]);
      line.append(button);
      if (!query) {
        const repeat = document.createElement('button');
        repeat.type = 'button';
        repeat.className = 'text-green font-semibold px-3';
        repeat.textContent = 'Repeat';
        repeat.setAttribute('aria-label', 'Repeat ' + item.name + ' for ' + slot);
        repeat.onclick = () => {
          reviewMeal([item]);
          confirmMeal.requestSubmit();
        };
        line.append(repeat);
      }
      results.append(line);
    }
  } catch (error) {
    if (seq === searchSequence) results.textContent = error.message;
  }
}
byId('yesterdayMeals').onclick = () => findFood('', true);
byId('mealTypeSelect').onchange = () => {
  if (!byId('mealStart').classList.contains('hidden')) findFood('');
};
byId('recentMeals').onclick = () => findFood('');
byId('searchFoods').onclick = () => {
  if (!description.value.trim()) {
    focusMealStep();
    return mealError(new Error('Type a food name in the box above to search.'));
  }
  byId('mealError').textContent = '';
  findFood(description.value.trim());
};

const inFlight = new Set();
document.addEventListener('submit', event => {
  const form = event.target;
  if (!form.matches('main form, #mealModal form')) return;
  event.preventDefault();
  const payload = new FormData(form);
  const food = mealDialog.contains(form);
  // Lock by action even when a second copy of the form exists (e.g. workout hero).
  const key = food ? 'meal' : form.action + ':' + (payload.get('amount_ml') || '');
  if (inFlight.has(key)) return;
  inFlight.add(key);
  markBusy(form, true);
  if (food) {
    cancelMealVoice?.();
    ++searchSequence;
    byId('mealError').textContent = '';
    byId('mealBack').disabled = true;
    byId('mealTypeSelect').disabled = true;
    byId('mealStart').inert = true;
    payload.set('meal_type', byId('mealTypeSelect').value);
    if (form === confirmMeal) {
      const items = Array.from(rows.children, row => Object.fromEntries(
        Array.from(row.querySelectorAll('input'), input => [input.name, input.type === 'number' ? input.valueAsNumber : input.value])
      ));
      payload.set('items', JSON.stringify(items));
    }
  }
  function unlock() {
    inFlight.delete(key);
    markBusy(form, false);
    if (food) {
      byId('mealBack').disabled = false;
      byId('mealTypeSelect').disabled = false;
      byId('mealStart').inert = false;
    }
  }
  async function commit() {
    let saved = false;
    try {
      if (form === preview) previewRequest = new AbortController();
      const data = await fetchJSON(form.action, {method: 'POST', body: payload,
        signal: form === preview ? previewRequest.signal : undefined});
      if (form === preview && previewRequest.signal.aborted) return;
      if (form === preview) return reviewMeal(data.items);
      saved = true;
      const token = form.elements.namedItem('idempotency_key');
      if (token) token.value = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
      showToast(data.message || 'Saved');
      byId('toastStack').lastElementChild.classList.add('saved');
      const refresh = refreshDashboardData();
      if (!food) await refresh;
    } catch (error) {
      if (error.name === 'AbortError' || (form === preview && previewRequest?.signal.aborted)) return;
      if (food) mealError(error);
      else showToast(error.message, true);
    } finally {
      if (form === preview) previewRequest = null;
      unlock();
      if (saved && food) {
        preview.reset();
        manual.reset();
        closeMealModal();
      }
    }
  }
  if (form.hasAttribute('data-undo')) {
    showToast('Removing ' + (form.closest('#meals-grid') ? 'meal' : 'session') + '…', false, {commit, cancel: unlock});
  } else commit();
});

document.querySelectorAll('div[role=button]').forEach(button => button.addEventListener('keydown', event => {
  if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); button.click(); }
}));

if (window.visualViewport) {
  const viewport = window.visualViewport;
  let frame, settle;
  const editing = () => document.activeElement?.matches('input, textarea, select, [contenteditable="true"]');
  const adjust = () => {
    const style = document.body.style;
    // Hide the dock while typing so iOS cannot drag it around with the keyboard.
    const keyboardOpen = editing() && document.documentElement.clientHeight - viewport.height > 80;
    document.body.classList.toggle('kb-open', keyboardOpen);
    // Never retain the keyboard's smaller viewport after blur or browser zoom.
    if (!editing() || Math.abs(viewport.scale - 1) > .01) {
      style.removeProperty('--viewport-top');
      style.removeProperty('--viewport-height');
      return;
    }
    // The keyboard can also close while the input retains focus.
    const availablePan = document.documentElement.clientHeight - viewport.height;
    style.setProperty('--viewport-top', Math.max(0, Math.min(availablePan, viewport.offsetTop)) + 'px');
    style.setProperty('--viewport-height', viewport.height + 'px');
  };
  // iOS can leave the page panned after the keyboard closes, even while the
  // input keeps focus, which leaves the fixed dock sitting too high.
  const restore = () => {
    adjust();
    if (Math.abs(viewport.scale - 1) > .01) return;
    if (document.body.classList.contains('kb-open')) return;
    window.scrollTo(0, 0);
    // iOS 26 can paint fixed elements at their old spot: rebuild the dock.
    const dock = document.getElementById('mobileDock');
    if (!dock) return;
    dock.style.display = 'none';
    void dock.offsetHeight;
    dock.style.display = '';
  };
  const schedule = () => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(adjust);
    clearTimeout(settle);
    settle = setTimeout(restore, 400);
  };
  viewport.addEventListener('resize', schedule);
  viewport.addEventListener('scroll', schedule);
  window.addEventListener('pageshow', schedule);
  document.addEventListener('focusin', schedule);
  // Safari may finish panning after the last viewport event; schedule() rechecks.
  document.addEventListener('focusout', schedule);
  schedule();
}
