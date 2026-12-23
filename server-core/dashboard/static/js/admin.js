/* PisoNet Admin Dashboard — client-side logic */

// ── Mobile sidebar toggle ─────────────────────────────────────────────────────
(function initSidebar() {
  const btn     = document.getElementById('hamburger-btn');
  const overlay = document.getElementById('sidebar-overlay');
  if (!btn) return;
  function closeSidebar() { document.body.classList.remove('sidebar-open'); }
  btn.addEventListener('click', () => document.body.classList.toggle('sidebar-open'));
  overlay.addEventListener('click', closeSidebar);
})();

// ── Active nav link ───────────────────────────────────────────────────────────
(function markActiveNav() {
  const path = window.location.pathname;
  document.querySelectorAll('.nav-link').forEach(link => {
    if (link.getAttribute('href') === path ||
        (path === '/dashboard' && link.getAttribute('href') === '/dashboard')) {
      link.classList.add('active');
    }
  });
})();

// ── Add Time Modal ────────────────────────────────────────────────────────────
function openAddTime(pcNumber) {
  document.getElementById('modal-pc-label').textContent = `PC ${String(pcNumber).padStart(2, '0')}`;
  document.getElementById('modal-pc-number').value = pcNumber;
  document.getElementById('add-time-modal').classList.remove('hidden');
}

function closeModal() {
  document.getElementById('add-time-modal').classList.add('hidden');
  // Clear preset highlight when closing
  document.querySelectorAll('.preset-btn').forEach(b => b.classList.remove('preset-active'));
}

function selectPreset(btn, value, mode) {
  // Highlight selected preset
  btn.closest('.preset-grid').querySelectorAll('.preset-btn').forEach(b => b.classList.remove('preset-active'));
  btn.classList.add('preset-active');
  // Set the input value
  const input = document.getElementById('add-time-input');
  if (input) input.value = value;
}

// Switches the Add Time modal between Amount (pesos) and Time (minutes)
// presets. Both preset grids are always in the DOM -- this just toggles
// which one is visible and keeps the hidden #preset-mode / custom input
// in sync so the existing submit handler doesn't need to know about it.
function setAddTimeMode(mode) {
  const isPesos = mode === 'pesos';

  const pesoGrid = document.getElementById('preset-grid-pesos');
  const minuteGrid = document.getElementById('preset-grid-minutes');
  if (pesoGrid) pesoGrid.style.display = isPesos ? '' : 'none';
  if (minuteGrid) minuteGrid.style.display = isPesos ? 'none' : '';

  const presetMode = document.getElementById('preset-mode');
  if (presetMode) presetMode.value = mode;

  const input = document.getElementById('add-time-input');
  if (input) {
    input.value = '';
    input.placeholder = isPesos ? 'Pesos (₱)' : 'Minutes';
    input.max = isPesos ? 9999 : 999;
  }

  const divider = document.getElementById('custom-amount-divider');
  if (divider) divider.textContent = isPesos ? 'or enter custom pesos' : 'or enter custom minutes';

  document.querySelectorAll('.mode-switch-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.mode === mode);
  });
  // Clear any preset highlight left over from the other mode
  document.querySelectorAll('.preset-btn').forEach(b => b.classList.remove('preset-active'));
}

// ── Shared auth-aware fetch ───────────────────────────────────────────────────
async function apiPost(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (res.status === 401) {
    window.location.href = '/dashboard/login';
    return null;
  }
  return res;
}

// ── Lock PC ───────────────────────────────────────────────────────────────────
async function lockPc(pcNumber) {
  if (!confirm(`Lock PC ${String(pcNumber).padStart(2, '0')}? This will end the active session.`)) return;
  const res = await apiPost(`/dashboard/api/pc/${pcNumber}/lock`, {});
  if (!res) return;
  if (res.ok) {
    showToast(`PC ${String(pcNumber).padStart(2, '0')} locked`, 'success');
    // Refresh the grid if on overview, or the whole page if on pcs
    if (document.getElementById('pc-grid')) {
      htmx.trigger('#pc-grid', 'refresh');
    } else {
      location.reload();
    }
  } else {
    const err = await res.json();
    showToast(err.detail || 'Failed to lock PC', 'error');
  }
}

document.addEventListener('DOMContentLoaded', () => {
  // ── Add Time form ──────────────────────────────────────────────────────────
  const addTimeForm = document.getElementById('add-time-form');
  if (addTimeForm) {
    addTimeForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const pcNumber = addTimeForm.querySelector('[name="pc_number"]').value;
      const amount   = document.getElementById('add-time-input').value;
      const mode     = document.getElementById('preset-mode')?.value || 'minutes';

      let res, toastMsg;
      if (mode === 'pesos') {
        res = await apiPost('/dashboard/api/pc/add-time-pesos', {
          pc_number: parseInt(pcNumber),
          pesos: parseInt(amount),
        });
        toastMsg = `Added ₱${amount} to PC ${String(pcNumber).padStart(2, '0')}`;
      } else {
        res = await apiPost('/dashboard/api/pc/add-time', {
          pc_number: parseInt(pcNumber),
          minutes: parseInt(amount),
        });
        toastMsg = `Added ${amount} min to PC ${String(pcNumber).padStart(2, '0')}`;
      }
      if (!res) return;

      if (res.ok) {
        closeModal();
        showToast(toastMsg, 'success');
        const autoPrint = document.body.dataset.autoPrint === '1';
        if (autoPrint) printReceipt((await res.json()).transaction_id);
        if (document.getElementById('pc-grid')) {
          htmx.trigger('#pc-grid', 'refresh');
        } else {
          // an iframe that is still loading the receipt would be lost by a reload
          setTimeout(() => location.reload(), autoPrint ? 2500 : 0);
        }
      } else {
        const err = await res.json();
        showToast(err.detail || 'Failed to add time', 'error');
      }
    });

    document.getElementById('add-time-modal').addEventListener('click', (e) => {
      if (e.target.id === 'add-time-modal') closeModal();
    });
  }
});

// ── Real-time countdown ───────────────────────────────────────────────────────
function formatTimeHMS(sec) {
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return `${h}h ${m}m ${String(s).padStart(2, '0')}s`;
}

(function startTimerCountdown() {
  setInterval(() => {
    if (document.hidden) return;
    document.querySelectorAll('[data-remaining-sec]').forEach(el => {
      let sec = parseInt(el.dataset.remainingSec, 10);
      if (isNaN(sec) || sec <= 0) return;
      sec -= 1;
      el.dataset.remainingSec = sec;
      el.textContent = formatTimeHMS(sec);
    });
  }, 1000);
})();

// ── Toast notifications ───────────────────────────────────────────────────────
function showToast(message, type = 'success') {
  const toast = document.createElement('div');
  toast.className = `toast toast-${type}`;
  toast.textContent = message;
  document.body.appendChild(toast);

  requestAnimationFrame(() => toast.classList.add('toast-visible'));
  setTimeout(() => {
    toast.classList.remove('toast-visible');
    setTimeout(() => toast.remove(), 300);
  }, 3000);
}

// Toast styles injected dynamically (keeps CSS file clean)
const toastStyle = document.createElement('style');
toastStyle.textContent = `
  .toast {
    position: fixed; bottom: 24px; right: 24px;
    padding: 12px 20px; border-radius: 8px; font-size: 14px; font-weight: 600;
    opacity: 0; transform: translateY(10px);
    transition: opacity 0.25s, transform 0.25s;
    z-index: 9999;
  }
  .toast-visible { opacity: 1; transform: translateY(0); }
  .toast-success { background: #22c55e; color: #000; }
  .toast-error   { background: #ef4444; color: #fff; }
`;
document.head.appendChild(toastStyle);

// ── DELETE helper ─────────────────────────────────────────────────────────────
async function apiDelete(url) {
  const res = await fetch(url, { method: 'DELETE' });
  if (res.status === 401) { window.location.href = '/dashboard/login'; return null; }
  return res;
}

// ── Coin slot state ───────────────────────────────────────────────────────────
let _coinGlobal = true;
let _coinPc = {};

async function initCoinSlotStates() {
  try {
    const res = await fetch('/dashboard/api/hardware/coin-slot');
    if (!res.ok) return;
    const data = await res.json();
    _coinGlobal = data.global_enabled;
    _coinPc = data.per_pc || {};
    _applyGlobalCoinBtn(_coinGlobal);
    Object.entries(_coinPc).forEach(([pc, on]) => _applyPcCoinBtn(parseInt(pc), on));
    updateAnnouncementBanner(data.announcement);
  } catch(e) {}
}

function _applyGlobalCoinBtn(on) {
  const btn = document.getElementById('global-coin-btn');
  if (!btn) return;
  btn.textContent = `🪙 Coins: ${on ? 'ON' : 'OFF'}`;
  btn.className = `btn btn-sm coin-toggle-btn ${on ? 'coin-enabled' : 'coin-disabled'}`;
}

function _applyPcCoinBtn(pcNumber, on) {
  // Update every coin button for this PC (desktop table + mobile tile both use data-coin-pc)
  document.querySelectorAll(`[data-coin-pc="${pcNumber}"]`).forEach(btn => {
    btn.textContent = on ? 'ON' : 'OFF';
    btn.className = `btn btn-sm coin-toggle-btn ${on ? 'coin-enabled' : 'coin-disabled'}`;
  });
}

async function toggleGlobalCoinSlot() {
  const newVal = !_coinGlobal;
  if (!confirm(`${newVal ? 'Enable' : 'Disable'} coin slot for all PCs?`)) return;
  const res = await apiPost('/dashboard/api/hardware/coin-slot', { enabled: newVal });
  if (!res) return;
  if (res.ok) {
    _coinGlobal = newVal;
    _applyGlobalCoinBtn(_coinGlobal);
    showToast(`Coin slot ${newVal ? 'enabled' : 'disabled'} globally`, 'success');
  } else {
    showToast('Failed to update coin slot', 'error');
  }
}

async function togglePcCoinSlot(pcNumber) {
  const current = _coinPc[pcNumber] !== false;
  const newVal = !current;
  const res = await apiPost(`/dashboard/api/pc/${pcNumber}/coin-slot`, { enabled: newVal });
  if (!res) return;
  if (res.ok) {
    _coinPc[pcNumber] = newVal;
    _applyPcCoinBtn(pcNumber, newVal);
    showToast(`PC ${String(pcNumber).padStart(2,'0')} coins ${newVal ? 'enabled' : 'disabled'}`, 'success');
  } else {
    showToast('Failed to update coin slot', 'error');
  }
}

// ── Announcement ──────────────────────────────────────────────────────────────
function openAnnouncementModal() {
  const inp = document.getElementById('announcement-text');
  if (inp) inp.value = '';
  const modal = document.getElementById('announcement-modal');
  if (modal) { modal.classList.remove('hidden'); if (inp) setTimeout(() => inp.focus(), 50); }
}
function closeAnnouncementModal() {
  const m = document.getElementById('announcement-modal');
  if (m) m.classList.add('hidden');
}
async function clearAnnouncement() {
  const res = await apiDelete('/dashboard/api/announcement');
  if (res && res.ok) {
    showToast('Announcement cleared', 'success');
    updateAnnouncementBanner(null);
  }
}
function updateAnnouncementBanner(text) {
  const banner = document.getElementById('announcement-banner');
  if (!banner) return;
  if (text) {
    banner.querySelector('span').textContent = `📢 ${text}`;
    banner.style.display = 'flex';
  } else {
    banner.style.display = 'none';
  }
}

// ── Shutdown All ──────────────────────────────────────────────────────────────
// Bulk shutdown of every online PC.  The online count is derived from the
// rendered page so the modal can't lie about how many PCs are about to go
// dark.  Overview uses .pc-card tiles; PC Management tags its rows with
// data-pc-status so we can count without scraping the badge text.
function _countOnlinePcsFromDom() {
  const grid = document.getElementById('pc-grid');
  if (grid) {
    return grid.querySelectorAll('.pc-card.pc-active, .pc-card.pc-locked').length;
  }
  // PC Management renders every PC twice (table row + mobile tile), both tagged
  // data-pc-status — count the table rows only, or each PC would count double.
  let rows = document.querySelectorAll('tr[data-pc-status]');
  if (rows.length === 0) rows = document.querySelectorAll('[data-pc-status]');
  if (rows.length === 0) return 0;
  let online = 0;
  rows.forEach((r) => {
    const status = (r.getAttribute('data-pc-status') || '').toLowerCase();
    if (status && status !== 'offline') online += 1;
  });
  return online;
}
function openShutdownAllModal() {
  const modal = document.getElementById('shutdown-all-modal');
  if (!modal) return;
  const countEl = document.getElementById('shutdown-all-count');
  const bodyEl = document.getElementById('shutdown-all-body');
  const btn = document.getElementById('shutdown-all-confirm');
  const count = _countOnlinePcsFromDom();

  if (countEl) countEl.textContent = String(count);
  if (bodyEl) {
    bodyEl.textContent = count > 0
      ? `This will queue a shutdown command for every café PC that is currently online.`
      : `No café PCs are currently online — nothing to shut down.`;
  }
  if (btn) {
    btn.disabled = count === 0;
    btn.textContent = count > 0 ? `Shutdown ${count} PC${count === 1 ? '' : 's'}` : 'Shutdown PCs';
  }
  modal.classList.remove('hidden');
}
function closeShutdownAllModal() {
  const m = document.getElementById('shutdown-all-modal');
  if (m) m.classList.add('hidden');
}
async function confirmShutdownAll() {
  const btn = document.getElementById('shutdown-all-confirm');
  if (btn) { btn.disabled = true; btn.textContent = 'Sending…'; }
  const res = await apiPost('/dashboard/api/pcs/command-all', { type: 'shutdown', payload: '' });
  if (!res) { closeShutdownAllModal(); return; }
  if (res.ok) {
    const data = await res.json();
    const q = data.queued_count || 0;
    showToast(
      q > 0
        ? `Shutdown queued for ${q} PC${q === 1 ? '' : 's'}`
        : 'No PCs were online to shut down',
      q > 0 ? 'success' : 'error'
    );
  } else {
    const err = await res.json().catch(() => ({}));
    showToast(err.detail || 'Failed to send bulk shutdown', 'error');
  }
  closeShutdownAllModal();
}

// ── Clipboard ─────────────────────────────────────────────────────────────────
// navigator.clipboard only exists on HTTPS or localhost. The dashboard is used
// over plain http://pisonex.local or the server's IP, where it is undefined —
// so every Copy button (new member password, API key, …) silently did nothing.
// Fall back to the legacy copy command, which works on plain http.
// Resolves when copied; rejects (after telling the user) when the browser refuses.
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text).catch(() => _legacyCopy(text));
  }
  return _legacyCopy(text);
}
function _legacyCopy(text) {
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:-1000px;left:0;opacity:0;';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    if (ok) { resolve(); return; }
    showToast('The browser blocked copying — select the text and press Ctrl+C', 'error');
    reject(new Error('copy failed'));
  });
}

// ── Wake-on-LAN ───────────────────────────────────────────────────────────────
// The server broadcasts the "magic packet"; the PC then shows up online by
// itself once Windows and the client have started (usually within a minute).
function _wakeButtonCooldown(btn) {
  if (!btn) return;
  btn.disabled = true;
  setTimeout(() => { btn.disabled = false; }, 5000);
}
async function wakePc(pcNumber, btn) {
  const label = `PC ${String(pcNumber).padStart(2, '0')}`;
  _wakeButtonCooldown(btn);
  const res = await apiPost(`/dashboard/api/pc/${pcNumber}/wake`, {});
  if (!res) return;
  if (res.ok) {
    showToast(`Wake signal sent to ${label} — it should come online within a minute`, 'success');
  } else {
    const err = await res.json().catch(() => ({}));
    showToast(err.detail || `Failed to wake ${label}`, 'error');
  }
}
async function wakeAllPcs(btn) {
  _wakeButtonCooldown(btn);
  const res = await apiPost('/dashboard/api/pcs/wake-all', {});
  if (!res) return;
  if (res.ok) {
    const data = await res.json();
    const sent = data.sent_count || 0;
    const noMac = data.no_mac_count || 0;
    let msg = sent > 0
      ? `Wake signal sent to ${sent} offline PC${sent === 1 ? '' : 's'}`
      : 'No offline PCs to wake';
    if (noMac > 0) msg += ` (${noMac} skipped — never reported a network address)`;
    showToast(msg, sent > 0 ? 'success' : 'error');
  } else {
    const err = await res.json().catch(() => ({}));
    showToast(err.detail || 'Failed to send wake signal', 'error');
  }
}

// ── Message modal ─────────────────────────────────────────────────────────────
let _msgPc = null;
function openMessageModal(pcNumber) {
  _msgPc = pcNumber;
  const lbl = document.getElementById('message-pc-label');
  const txt = document.getElementById('message-text');
  if (lbl) lbl.textContent = `PC ${String(pcNumber).padStart(2,'0')}`;
  if (txt) { txt.value = ''; setTimeout(() => txt.focus(), 50); }
  const m = document.getElementById('message-modal');
  if (m) m.classList.remove('hidden');
}
function closeMessageModal() {
  const m = document.getElementById('message-modal');
  if (m) m.classList.add('hidden');
  _msgPc = null;
}

// ── Open URL modal ────────────────────────────────────────────────────────────
let _urlPc = null;
function openUrlModal(pcNumber) {
  _urlPc = pcNumber;
  closeAllCmdMenus();
  const lbl = document.getElementById('url-pc-label');
  const inp = document.getElementById('url-input');
  if (lbl) lbl.textContent = `PC ${String(pcNumber).padStart(2,'0')}`;
  if (inp) { inp.value = ''; setTimeout(() => inp.focus(), 50); }
  const m = document.getElementById('url-modal');
  if (m) m.classList.remove('hidden');
}
function closeUrlModal() {
  const m = document.getElementById('url-modal');
  if (m) m.classList.add('hidden');
  _urlPc = null;
}

// ── Command dropdown ──────────────────────────────────────────────────────────
function closeAllCmdMenus() {
  document.querySelectorAll('.cmd-menu').forEach(m => m.classList.add('hidden'));
}
function toggleCmdDropdown(pcNumber) {
  const menu = document.getElementById(`cmd-menu-${pcNumber}`);
  if (!menu) return;
  const isOpen = !menu.classList.contains('hidden');
  closeAllCmdMenus();
  if (!isOpen) menu.classList.remove('hidden');
}
document.addEventListener('click', e => {
  if (!e.target.closest('.cmd-dropdown')) closeAllCmdMenus();
});

async function sendCommand(pcNumber, type, payload = '') {
  closeAllCmdMenus();
  const labels = { shutdown: 'Shutdown', restart: 'Restart', lock: 'Lock' };
  const label = labels[type] || type;
  if (!confirm(`Send "${label}" to PC ${String(pcNumber).padStart(2,'0')}?`)) return;
  const res = await apiPost(`/dashboard/api/pc/${pcNumber}/command`, { type, payload });
  if (!res) return;
  if (res.ok) {
    showToast(`${label} sent to PC ${String(pcNumber).padStart(2,'0')}`, 'success');
  } else {
    const err = await res.json();
    showToast(err.detail || 'Failed to send command', 'error');
  }
}

// ── Wire forms (no-ops when elements are absent on the current page) ──────────
document.addEventListener('DOMContentLoaded', () => {
  initCoinSlotStates();

  // Announcement form
  const annForm = document.getElementById('announcement-form');
  if (annForm) {
    annForm.addEventListener('submit', async e => {
      e.preventDefault();
      const text = document.getElementById('announcement-text').value.trim();
      if (!text) return;
      const res = await apiPost('/dashboard/api/announcement', { text });
      if (!res) return;
      if (res.ok) {
        closeAnnouncementModal();
        showToast('Announcement sent to all PCs', 'success');
        updateAnnouncementBanner(text);
      } else {
        const err = await res.json();
        showToast(err.detail || 'Failed to send announcement', 'error');
      }
    });
    document.getElementById('announcement-modal').addEventListener('click', e => {
      if (e.target.id === 'announcement-modal') closeAnnouncementModal();
    });
  }

  // Shutdown All modal — click-outside-to-close
  const shutdownAllModal = document.getElementById('shutdown-all-modal');
  if (shutdownAllModal) {
    shutdownAllModal.addEventListener('click', e => {
      if (e.target.id === 'shutdown-all-modal') closeShutdownAllModal();
    });
  }

  // Message form
  const msgForm = document.getElementById('message-form');
  if (msgForm) {
    msgForm.addEventListener('submit', async e => {
      e.preventDefault();
      const text = document.getElementById('message-text').value.trim();
      if (!text || _msgPc === null) return;
      const res = await apiPost(`/dashboard/api/pc/${_msgPc}/message`, { text });
      if (!res) return;
      if (res.ok) {
        closeMessageModal();
        showToast(`Message sent to PC ${String(_msgPc).padStart(2,'0')}`, 'success');
      } else {
        const err = await res.json();
        showToast(err.detail || 'Failed to send message', 'error');
      }
    });
    document.getElementById('message-modal').addEventListener('click', e => {
      if (e.target.id === 'message-modal') closeMessageModal();
    });
  }

  // Open URL form
  const urlForm = document.getElementById('url-form');
  if (urlForm) {
    urlForm.addEventListener('submit', async e => {
      e.preventDefault();
      const url = document.getElementById('url-input').value.trim();
      if (!url || _urlPc === null) return;
      const res = await apiPost(`/dashboard/api/pc/${_urlPc}/command`, { type: 'open_url', payload: url });
      if (!res) return;
      if (res.ok) {
        closeUrlModal();
        showToast(`Open URL sent to PC ${String(_urlPc).padStart(2,'0')}`, 'success');
      } else {
        const err = await res.json();
        showToast(err.detail || 'Failed to send URL command', 'error');
      }
    });
    document.getElementById('url-modal').addEventListener('click', e => {
      if (e.target.id === 'url-modal') closeUrlModal();
    });
  }
});

// ── Shop control: PC actions, void, receipts, shifts, expenses ────────────────
const pcLabel = (n) => `PC ${String(n).padStart(2, '0')}`;

// POST/DELETE, show the server's message when it says no. Returns the answer or null.
async function shopRequest(method, url, body) {
  const res = method === 'DELETE' ? await apiDelete(url) : await apiPost(url, body || {});
  if (!res) return null;
  const data = await res.json().catch(() => ({}));
  if (res.ok) return data;
  const detail = Array.isArray(data.detail) ? data.detail.map(d => d.msg).join('. ') : data.detail;
  showToast(detail || 'Something went wrong', 'error');
  return null;
}

// Reload after giving the toast time to be read.
function doneAndReload(message) {
  showToast(message, 'success');
  setTimeout(() => location.reload(), 900);
}

let _pca = null;      // the PC whose actions are open

async function openPcActions(btn) {
  const pc = _pca = JSON.parse(btn.dataset.pc);
  const $ = (id) => document.getElementById(id);
  $('pca-title').textContent = pc.name === pcLabel(pc.number) ? pc.name : `${pcLabel(pc.number)} — ${pc.name}`;

  if ($('pca-time')) {
    $('pca-time').style.display = pc.seconds > 0 ? '' : 'none';
    $('pca-no-time').style.display = pc.seconds > 0 ? 'none' : '';
    $('pca-left').textContent = formatTimeHMS(pc.seconds);
    $('pca-pause').textContent = pc.paused ? 'Continue' : 'Pause';
    $('pca-pause-hint').textContent = pc.paused
      ? 'Unlocks the PC and the time runs again.'
      : 'Locks the PC and stops the time until you continue it here.';
  }
  if ($('pca-edit')) {
    $('pca-name').value = pc.name;
    $('pca-mac').value = pc.mac || '';
    $('pca-remove').disabled = pc.online;
    $('pca-remove-hint').style.display = pc.online ? '' : 'none';
  }
  $('pc-actions-modal').classList.remove('hidden');

  if ($('pca-target') && pc.seconds > 0) {
    const res = await fetch('/dashboard/monitor/status');
    const free = (res.ok ? await res.json() : [])
      .filter(p => p.is_online && p.pc_number !== pc.number && p.remaining_total_sec === 0 && !p.member_username);
    $('pca-target').replaceChildren(...free.map(p => new Option(
      p.name === pcLabel(p.pc_number) ? p.name : `${pcLabel(p.pc_number)} — ${p.name}`, p.pc_number)));
    if (!free.length) $('pca-target').add(new Option('No free PC is on', ''));
    $('pca-move').disabled = !free.length;
  }
}

function closePcActions() {
  document.getElementById('pc-actions-modal').classList.add('hidden');
}

async function pausePc() {
  const pc = _pca;
  const data = await shopRequest('POST', `/dashboard/api/pc/${pc.number}/${pc.paused ? 'resume' : 'pause'}`);
  if (data) { closePcActions(); doneAndReload(`${pcLabel(pc.number)} ${pc.paused ? 'continues' : 'paused'}`); }
}

async function transferPc() {
  const target = parseInt(document.getElementById('pca-target').value, 10);
  if (!target) return;
  const data = await shopRequest('POST', `/dashboard/api/pc/${_pca.number}/transfer`, { to_pc: target });
  if (data) { closePcActions(); doneAndReload(`Time moved to ${pcLabel(target)}`); }
}

async function removePc() {
  if (!confirm(`Remove ${pcLabel(_pca.number)} from the dashboard?\n\nIts past sales stay in the reports. `
             + 'If the PC connects again, it comes back.')) return;
  const data = await shopRequest('DELETE', `/dashboard/api/pc/${_pca.number}`);
  if (data) { closePcActions(); doneAndReload(`${pcLabel(_pca.number)} removed`); }
}

document.addEventListener('DOMContentLoaded', () => {
  const modal = document.getElementById('pc-actions-modal');
  if (!modal) return;
  modal.addEventListener('click', (e) => { if (e.target === modal) closePcActions(); });
  const form = document.getElementById('pca-edit');
  if (form) form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const data = await shopRequest('POST', `/dashboard/api/pc/${_pca.number}/edit`, {
      name: document.getElementById('pca-name').value,
      mac_address: document.getElementById('pca-mac').value,
    });
    if (data) { closePcActions(); doneAndReload('Saved'); }
  });
});

async function voidTransaction(id, pesos) {
  const what = pesos > 0 ? `the ₱${pesos} entry #${id}` : `the free time of entry #${id}`;
  const reason = prompt(`Void ${what}?\n\nIt will no longer count as a sale, and the time that is left of it is `
                      + 'taken back from the PC. This cannot be undone.\n\nReason:');
  if (reason === null) return;
  const data = await shopRequest('POST', `/dashboard/api/transactions/${id}/void`, { reason });
  if (data) doneAndReload(`Voided. ${Math.round(data.seconds_taken_back / 60)} min taken back.`);
}

// Prints from a hidden frame, so the cashier stays on the page.
function printReceipt(id) {
  document.getElementById('receipt-frame')?.remove();
  const frame = document.createElement('iframe');
  frame.id = 'receipt-frame';
  frame.style.cssText = 'position:fixed;width:0;height:0;border:0;';
  frame.src = `/dashboard/receipt/${id}`;
  document.body.appendChild(frame);
}

async function openShift(e) {
  e.preventDefault();
  const data = await shopRequest('POST', '/dashboard/api/shift/open',
    { opening_cash: parseFloat(document.getElementById('shift-opening').value) });
  if (data) location.reload();
}

async function closeShift(e, id) {
  e.preventDefault();
  if (!confirm('Close this shift? The report can\'t be changed afterwards.')) return;
  const data = await shopRequest('POST', `/dashboard/api/shift/${id}/close`, {
    counted_cash: parseFloat(document.getElementById('shift-counted').value),
    note: document.getElementById('shift-note').value,
  });
  if (data) location.href = `/dashboard/shifts/${id}`;
}

async function addExpense(e) {
  e.preventDefault();
  const data = await shopRequest('POST', '/dashboard/api/expenses', {
    amount: parseFloat(document.getElementById('exp-amount').value),
    category: document.getElementById('exp-category').value,
    spent_on: document.getElementById('exp-date').value,
    note: document.getElementById('exp-note').value,
    from_drawer: document.getElementById('exp-drawer').checked,
  });
  if (data) doneAndReload('Expense saved');
}

async function deleteExpense(id) {
  if (!confirm('Delete this expense? This cannot be undone.')) return;
  if (await shopRequest('DELETE', `/dashboard/api/expenses/${id}`)) doneAndReload('Expense deleted');
}

async function saveCashierPermissions(e) {
  e.preventDefault();
  const allowed = [...document.querySelectorAll('input[name="perm"]:checked')].map(c => c.value);
  if (await shopRequest('POST', '/dashboard/api/settings/cashier-permissions', { allowed })) showToast('Saved');
}

async function saveReceiptSettings(e) {
  e.preventDefault();
  const v = (id) => document.getElementById(id).value;
  if (await shopRequest('POST', '/dashboard/api/settings/receipt', {
    name: v('rc-name'), address: v('rc-address'), footer: v('rc-footer'),
    width_mm: parseInt(v('rc-width'), 10), auto_print: document.getElementById('rc-auto').checked,
  })) showToast('Saved');
}
