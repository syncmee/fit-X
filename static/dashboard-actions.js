// Shared by the dashboard's server-rendered forms, including refreshed sections.
const byId = id => document.getElementById(id);

function showToast(message, error = false, undo = null) {
  const toast = document.createElement('div');
  toast.className = 'flex items-center max-w-lg mx-auto px-3 gap-2 text-sm';
  const text = document.createElement('span');
  text.className = error ? 'flex-1 text-red-300' : 'flex-1 text-green';
  text.textContent = message;
  toast.append(text);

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
  timer = setTimeout(() => { close(); undo?.commit(); }, undo || error ? 6500 : 3000);
}

document.querySelectorAll('[data-toast]').forEach(el => showToast(el.textContent.trim(), el.classList.contains('text-red-200')));

async function fetchJSON(url, options = {}) {
  const response = await fetch(url, {...options, headers: {'X-Requested-With': 'fetch'}, cache: 'no-store'});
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
let speech;
let previousFocus;

function mealScreen(panel) {
  ++searchSequence;
  byId('mealError').textContent = '';
  const start = byId('mealStart');
  for (const node of [start, confirmMeal, manual]) node.classList.toggle('hidden', node !== panel);
  byId('mealBack').classList.toggle('hidden', panel === start);
  mealDialog.querySelector('.modal-content').scrollTop = 0;
}

function openMealModal(mealType = 'snack') {
  previousFocus = document.activeElement;
  byId('mealTypeSelect').value = mealType;
  mealDialog.classList.add('active');
  mealScreen(byId('mealStart'));
  description.focus({preventScroll: true});
  findFood('');
}

function closeMealModal() {
  if (mealDialog.querySelector('form[aria-busy]')) return;
  ++searchSequence;
  speech?.abort();
  mealDialog.classList.remove('active');
  previousFocus?.focus({preventScroll: true});
}
mealDialog.addEventListener('click', e => { if (e.target === mealDialog) closeMealModal(); });
byId('mealBack').onclick = () => mealScreen(byId('mealStart'));
byId('showManual').onclick = () => { mealScreen(manual); byId('mealNameInput').focus(); };

function mealError(error) {
  byId('mealError').textContent = error.message;
  mealDialog.querySelector('.modal-content').scrollTop = 0;
}

function updateTotal() {
  const kcal = [...rows.querySelectorAll('[name=calories]')].reduce((sum, input) => sum + Number(input.value), 0);
  byId('mealTotal').textContent = 'Total · ' + kcal + ' kcal';
}
rows.addEventListener('input', updateTotal);

function reviewMeal(items) {
  if (!items.length) return mealError(new Error('No foods found. Try another description.'));
  rows.replaceChildren();
  for (const item of items) {
    const row = byId('mealRow').content.firstElementChild.cloneNode(true);
    for (const input of row.querySelectorAll('input')) {
      input.value = input.name === 'calories' && !item.calories ? '' : item[input.name];
    }
    row.querySelector('button').onclick = () => {
      row.remove();
      if (!rows.children.length) mealScreen(byId('mealStart'));
      updateTotal();
    };
    rows.append(row);
  }
  mealScreen(confirmMeal);
  updateTotal();
  if (items.some(item => !item.calories)) mealError(new Error('Some foods are unknown. Enter calories before saving.'));
}

async function findFood(query) {
  const seq = ++searchSequence;
  const search = byId('searchFoods');
  results.textContent = 'Looking up foods…';
  markBusy(search, true);
  markBusy(byId('recentMeals'), true);
  try {
    const data = await fetchJSON(search.dataset.url + '?q=' + encodeURIComponent(query));
    if (seq !== searchSequence) return;
    results.textContent = query ? 'Search results' : 'Recent meals';
    if (!data.items.length) results.textContent = query ? 'No matches. Try Preview meal or enter manually.' : 'Your recent meals will appear here.';
    for (const item of data.items) {
      const button = document.createElement('button');
      button.className = 'block w-full text-left p-2 text-white bg-white/5 rounded-lg break-words';
      button.textContent = item.name + ' · ' + item.portion + ' · ' + item.calories + ' kcal';
      button.onclick = () => reviewMeal([item]);
      results.append(button);
    }
  } catch (error) {
    if (seq === searchSequence) results.textContent = error.message;
  } finally {
    markBusy(search, false);
    markBusy(byId('recentMeals'), false);
  }
}
byId('recentMeals').onclick = () => findFood('');
byId('searchFoods').onclick = () => {
  if (!description.value.trim()) {
    description.focus();
    return mealError(new Error('Type a food name in the box above to search.'));
  }
  byId('mealError').textContent = '';
  findFood(description.value.trim());
};

const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
if (Speech) {
  const voice = byId('voiceMeal');
  voice.classList.remove('hidden');
  voice.onclick = () => {
    try {
      speech = new Speech();
      speech.lang = navigator.language;
      speech.onresult = e => { description.value = e.results[0][0].transcript; };
      speech.onerror = () => mealError(new Error('Voice unavailable. Type the meal instead.'));
      speech.onend = () => { voice.textContent = 'Speak'; markBusy(voice, false); };
      speech.start();
      voice.textContent = 'Listening…';
      markBusy(voice, true);
    } catch {
      mealError(new Error('Voice unavailable. Type the meal instead.'));
    }
  };
}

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
      const data = await fetchJSON(form.action, {method: 'POST', body: payload});
      if (form === preview) return reviewMeal(data.items);
      saved = true;
      const token = form.elements.namedItem('idempotency_key');
      if (token) token.value = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
      showToast(data.message || 'Saved');
      await refreshDashboardData();
    } catch (error) {
      if (food) mealError(error);
      else showToast(error.message, true);
    } finally {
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
  const adjust = () => {
    document.body.style.setProperty('--viewport-top', viewport.offsetTop + 'px');
    document.body.style.setProperty('--viewport-height', viewport.height + 'px');
  };
  viewport.addEventListener('resize', adjust);
  viewport.addEventListener('scroll', adjust);
  adjust();
}
