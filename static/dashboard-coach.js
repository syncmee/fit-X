// Quick logs and free-form chat share the coach's existing validation and history.
const quickDialog = document.getElementById('quickLog');
const quickInput = document.getElementById('quickInput');
const quickDrafts = new Map();
const quickKinds = {
  weight: {
    title: 'Log weight', label: 'Weight (kg)', example: 'Enter your weight',
    hint: 'This adds a check-in for today.',
    message: value => 'Log my weight as ' + value + ' kg today'
  },
  workout: {
    title: 'Log workout', label: 'Activity and duration', example: '30 minute run',
    hint: 'For a scheduled session, use Mark done in Train.',
    message: value => 'I completed ' + value
  },
  schedule: {
    title: 'Schedule workout', label: 'Activity, date, time and duration',
    example: 'Yoga tomorrow at 7 am for 45 min',
    hint: 'Check the time in the coach’s reply.',
    message: value => 'Schedule ' + value
  }
};

function quickLog(kind) {
  cancelVoice();
  if (kind === 'meal') return openMealModal();
  const spec = quickKinds[kind];
  quickDialog.dataset.kind = kind;
  byId('quickTitle').textContent = spec.title;
  byId('quickLabel').textContent = spec.label;
  byId('quickHelp').textContent = spec.hint;
  byId('quickError').textContent = '';
  quickInput.type = kind === 'weight' ? 'number' : 'text';
  quickInput.inputMode = kind === 'weight' ? 'decimal' : 'text';
  quickInput.min = '30';
  quickInput.max = '350';
  quickInput.step = '0.1';
  quickInput.placeholder = spec.example;
  quickInput.value = quickDrafts.get(kind) || '';
  quickDialog.showModal();
  if (matchMedia('(pointer: fine)').matches) quickInput.focus({preventScroll: true});
}
quickDialog.addEventListener('close', () => quickDrafts.set(quickDialog.dataset.kind, quickInput.value));
quickDialog.addEventListener('click', e => { if (e.target === quickDialog) quickDialog.close(); });
byId('quickForm').addEventListener('submit', event => {
  event.preventDefault();
  const kind = quickDialog.dataset.kind;
  const value = quickInput.value.trim();
  if (!value || !navigator.onLine) {
    byId('quickError').textContent = value ? 'Reconnect to save. Your draft is still here.' : 'Enter your activity first.';
    return;
  }
  const message = quickKinds[kind].message(value);
  if (!sendCoach(message)) {
    byId('quickError').textContent = 'That request is already in progress.';
    return;
  }
  quickInput.value = '';
  quickDialog.close();
});

function sendEnvironment(env) {
  sendCoach({gym:'gym', home:'home', home_gym:'home with equipment'}[env]);
}

const pendingMessages = new Set();
let coachQueue = Promise.resolve();
const coachInput = byId('coachInput');
const coachChat = byId('coachForm');
const chatLog = byId('chatBody');

function bubble(text, outgoing) {
  const row = document.createElement('div');
  row.className = outgoing ? 'outgoing' : 'incoming';
  const who = document.createElement('div');
  who.className = 'subtle';
  who.textContent = outgoing ? 'You' : 'fiT-X';
  const content = document.createElement('div');
  content.textContent = text;
  row.append(who, content);
  chatLog.append(row);
  return content;
}

function sendCoach(message) {
  if (!navigator.onLine) {
    voiceStatus.textContent = 'Reconnect to send. Your draft is still here.';
    return false;
  }
  if (pendingMessages.has(message)) return false;
  pendingMessages.add(message);
  voiceStatus.textContent = '';
  const payload = new FormData(coachChat);
  payload.set('message', message);
  payload.set('idempotency_key', crypto.randomUUID?.() ||
    Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2,'0')).join(''));
  bubble(message, true);
  const reply = bubble('Thinking…', false);
  reply.setAttribute('aria-busy','true');
  scrollChatToBottom();
  const visible = () => byId('chatWindow').classList.contains('active');
  const dismiss = visible() ? null : showToast('Sent to fiT-X');
  // Preserve conversation order, even if another message arrives while the coach is busy.
  coachQueue = coachQueue.then(async () => {
    try {
      const data = await fetchJSON(coachChat.action, {method:'POST', body:payload});
      reply.textContent = data.reply;
      if (!visible()) showToast(data.reply.length > 150 ? data.reply.slice(0, 145) + '… Open Coach for more.' : data.reply);
      refreshDashboardData();
    } catch (error) {
      reply.textContent = error.message;
      reply.classList.add('reply-error');
      const restore = document.createElement('button');
      restore.className = 'text-action';
      restore.textContent = 'Restore message';
      restore.onclick = () => {
        if (coachInput.value.trim()) {
          voiceStatus.textContent = 'Finish your current draft first.';
          return;
        }
        coachInput.value = message;
        coachInput.focus();
      };
      reply.append(restore);
      if (!visible()) showToast('Check your log and open Coach to review the request.', true);
    } finally {
      dismiss?.();
      pendingMessages.delete(message);
      reply.removeAttribute('aria-busy');
      if (reply.isConnected && reply.parentNode === chatLog.lastElementChild) scrollChatToBottom();
    }
  });
  return true;
}
coachChat.addEventListener('submit', event => {
  event.preventDefault();
  const message = coachInput.value.trim();
  if (!message) return;
  if (sendCoach(message)) {
    cancelVoice();
    coachInput.value = '';
    if (matchMedia('(pointer: coarse)').matches) coachInput.blur();
    else coachInput.focus({preventScroll: true});
  }
});
