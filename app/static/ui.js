/* Progressive enhancement only. No inline handlers; served as a static file so
   the strict Content-Security-Policy stays intact. */
(() => {
  const savedTheme = localStorage.getItem('piper-theme') || 'light';
  document.documentElement.setAttribute('data-bs-theme', savedTheme);
})();

document.addEventListener('DOMContentLoaded', () => {
  // Light / Dark theme toggle.
  const themeBtn = document.getElementById('theme-toggle');
  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      const current = document.documentElement.getAttribute('data-bs-theme') || 'light';
      const next = current === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-bs-theme', next);
      localStorage.setItem('piper-theme', next);
    });
  }

  // Mobile sidebar drawer.
  const sidebar = document.getElementById('app-sidebar');
  const backdrop = document.getElementById('sidebar-backdrop');
  const openBtn = document.getElementById('sidebar-open');
  const closeBtn = document.getElementById('sidebar-close');
  const setSidebarOpen = (open) => {
    if (!sidebar) return;
    sidebar.classList.toggle('open', open);
    if (backdrop) backdrop.classList.toggle('show', open);
    document.body.classList.toggle('overflow-hidden', open);
  };
  if (openBtn) openBtn.addEventListener('click', () => setSidebarOpen(true));
  if (closeBtn) closeBtn.addEventListener('click', () => setSidebarOpen(false));
  if (backdrop) backdrop.addEventListener('click', () => setSidebarOpen(false));
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && sidebar && sidebar.classList.contains('open')) {
      setSidebarOpen(false);
    }
  });

  // Live character counter for the TTS textarea.
  document.querySelectorAll('[data-character-counter]').forEach((field) => {
    const output = document.querySelector('[data-counter-output]');
    if (!output) return;
    const limit = parseInt(field.getAttribute('maxlength') || '0', 10);
    const update = () => {
      const count = (field.value || '').length;
      output.textContent = limit
        ? `${count.toLocaleString()} / ${limit.toLocaleString()} characters`
        : `${count.toLocaleString()} characters`;
    };
    field.addEventListener('input', update);
    update();
  });

  // One-click copy for the one-time API token.
  document.querySelectorAll('[data-copy]').forEach((button) => {
    button.addEventListener('click', async () => {
      const target = document.getElementById(button.dataset.copy);
      if (!target) return;
      const text = target.textContent.trim();
      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(text);
        } else {
          const helper = document.createElement('textarea');
          helper.value = text;
          helper.setAttribute('readonly', '');
          helper.className = 'copy-helper';
          document.body.appendChild(helper);
          helper.select();
          document.execCommand('copy');
          helper.remove();
        }
        const original = button.innerHTML;
        button.textContent = 'Copied';
        window.setTimeout(() => { button.innerHTML = original; }, 1600);
      } catch (error) {
        button.textContent = 'Copy failed';
      }
    });
  });

  // Dismiss the profile menu on outside click or Escape.
  const userMenu = document.querySelector('.user-menu');
  if (userMenu) {
    document.addEventListener('click', (event) => {
      if (userMenu.open && !userMenu.contains(event.target)) {
        userMenu.open = false;
      }
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && userMenu.open) {
        userMenu.open = false;
        userMenu.querySelector('summary')?.focus();
      }
    });
  }

  // Swap source and target languages on the translation form.
  document.querySelectorAll('[data-translate-swap]').forEach((button) => {
    button.addEventListener('click', () => {
      const source = document.getElementById('translate-source');
      const target = document.getElementById('translate-target');
      if (!source || !target) return;
      const previous = source.value;
      source.value = target.value;
      target.value = previous;
    });
  });

  // Gently dismiss flash messages so the UI doesn't stay cluttered.
  document.querySelectorAll('.alert-stack .alert').forEach((alert) => {
    window.setTimeout(() => {
      alert.classList.add('is-leaving');
      window.setTimeout(() => alert.remove(), 350);
    }, 7000);
  });

  // Real-time job status updates over WebSocket (wss:// on HTTPS) with polling fallback.
  const wsContainer = document.querySelector('[data-ws-job-id]');
  if (wsContainer) {
    const jobId = wsContainer.dataset.wsJobId;
    const statusUrl = wsContainer.dataset.statusUrl;
    const statusTag = document.getElementById('job-status-tag');
    const statusText = document.getElementById('job-status-text');
    const hint = wsContainer.querySelector('[data-ws-hint]');
    let finished = false;
    let pollTimer = null;

    const applyStatus = (payload) => {
      if (!payload || !payload.status) return;
      if (statusText) statusText.textContent = payload.status;
      if (statusTag) {
        statusTag.className = payload.status === 'completed'
          ? 'tag is-success'
          : payload.status === 'failed'
            ? 'tag is-danger'
            : 'tag is-warning';
      }
      if (hint && payload.status === 'processing') {
        hint.textContent = 'Processing job\u2026 live updates connected.';
      }
      if (payload.status === 'completed' || payload.status === 'failed') {
        finished = true;
        if (pollTimer) window.clearTimeout(pollTimer);
        window.location.reload();
      }
    };

    const startPolling = () => {
      if (finished || !statusUrl) return;
      if (hint) hint.textContent = 'Processing\u2026 checking for updates.';
      const poll = async () => {
        if (finished) return;
        try {
          const resp = await fetch(statusUrl, {
            headers: { 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin',
          });
          if (resp.ok) {
            const payload = await resp.json();
            applyStatus(payload);
            if (finished) return;
          }
        } catch (_err) {
          // Retry on next tick.
        }
        pollTimer = window.setTimeout(poll, 2000);
      };
      pollTimer = window.setTimeout(poll, 1500);
    };

    if ('WebSocket' in window && jobId) {
      const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${wsProto}//${window.location.host}/ws/jobs/${encodeURIComponent(jobId)}`;
      try {
        const ws = new WebSocket(wsUrl);
        ws.addEventListener('message', (event) => {
          try {
            applyStatus(JSON.parse(event.data));
          } catch (_err) {
            // Ignore malformed frames.
          }
        });
        ws.addEventListener('close', () => {
          if (!finished) startPolling();
        });
        ws.addEventListener('error', () => {
          ws.close();
        });
      } catch (_err) {
        startPolling();
      }
    } else {
      startPolling();
    }
  }
});
