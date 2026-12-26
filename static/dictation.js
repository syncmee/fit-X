/* One active recognizer per page. Releasing stops capture but permits a
   final transcript. Dismissing a dialog discards all pending callbacks. */
(() => {
  const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
  let cancelActive;
  window.bindDictation = (button, input, onError) => {
    if (!Speech) return () => {};
    button.classList.remove('hidden');
    let session, timer, pointer;
    const label = button.querySelector('[data-voice-label]');
    function state(active) {
      const text = active ? 'Listening...' : 'Hold to speak';
      button.title = text;
      button.setAttribute('aria-label', text);
      button.setAttribute('aria-pressed', String(active));
      if (label) label.textContent = text;
    }
    function cancel() {
      const previous = session;
      session = pointer = null;
      clearTimeout(timer);
      if (cancelActive === cancel) cancelActive = null;
      state(false);
      try { previous?.abort(); } catch {}
    }
    function release() {
      if (!session || pointer === null) return;
      pointer = null;
      state(false);
      clearTimeout(timer);
      timer = setTimeout(cancel, 4000);
      try { session.stop(); } catch { cancel(); }
    }
    function start(source) {
      if (input.disabled || button.disabled || document.hidden) return;
      cancelActive?.();
      pointer = source;
      cancelActive = cancel;
      function failed() {
        cancel();
        onError(new Error('Voice unavailable. Type your message instead.'));
      }
      try {
        const recognition = session = new Speech();
        recognition.lang = navigator.language;
        recognition.continuous = false;
        recognition.onresult = e => {
          if (session !== recognition) return;
          const combined = [input.value.trim(), e.results[0][0].transcript.trim()].filter(Boolean).join(' ');
          input.value = input.maxLength > 0 ? combined.slice(0, input.maxLength) : combined;
          input.dispatchEvent(new Event('input', { bubbles: true }));
          cancel();
        };
        recognition.onerror = () => { if (session === recognition) failed(); };
        recognition.onend = () => { if (session === recognition) cancel(); };
        recognition.onstart = () => {
          // The browser can finish a permission prompt after release.
          if (pointer === null || session !== recognition) {
            try { recognition.abort(); } catch {}
          }
        };
        state(true);
        timer = setTimeout(release, 20000);
        recognition.start();
      } catch { failed(); }
    }
    state(false);
    button.oncontextmenu = e => e.preventDefault();
    button.onpointerdown = e => {
      if (!e.isPrimary || e.button !== 0) return;
      e.preventDefault();
      button.setPointerCapture(e.pointerId);
      start(e.pointerId);
    };
    button.onpointerup = e => { if (pointer === e.pointerId) release(); };
    button.onlostpointercapture = button.onpointercancel = e => { if (pointer === e.pointerId) cancel(); };
    button.onkeydown = e => {
      if (![' ', 'Enter'].includes(e.key)) return;
      e.preventDefault();
      if (!e.repeat) start('keyboard');
    };
    button.onkeyup = e => {
      if (pointer === 'keyboard' && [' ', 'Enter'].includes(e.key)) release();
    };
    button.onblur = () => { if (pointer === 'keyboard') cancel(); };
    // Assistive technology may activate a button without a key/pointer pair.
    button.onclick = e => {
      if (e.detail === 0 && !e.pointerType) pointer === 'assistive' ? release() : start('assistive');
    };
    return cancel;
  };
  window.addEventListener('pagehide', () => cancelActive?.());
  window.addEventListener('blur', () => cancelActive?.());
  document.addEventListener('visibilitychange', () => { if (document.hidden) cancelActive?.(); });
})();
