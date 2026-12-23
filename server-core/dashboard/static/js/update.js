// Dashboard → Update page. Uses apiPost / shopRequest / showToast from admin.js.
const el = (id) => document.getElementById(id);
const BUSY = ['downloading', 'preparing', 'ready', 'installing', 'checking', 'rolling_back'];
let wasBusy = false;

function serverText(s) {
  switch (s.phase) {
    case 'downloading':  return `Downloading… ${s.percent || 0}%`;
    case 'preparing':    return `${s.message || 'Preparing'}…`;
    case 'ready':        return 'Starting the installer…';
    case 'installing':
    case 'checking':     return 'Installing. The server will be back in a few minutes…';
    case 'rolling_back': return 'The new version did not work. Putting the old one back…';
    case 'done':         return `Updated from ${s.from_version} to ${s.version}.`;
    case 'rolled_back':  return `The update to ${s.version} did not work, so the old version was put back. ${s.message}`;
    case 'failed':       return `The update failed. ${s.message}`;
    default:             return '';
  }
}

function show(status) {
  const s = status.server, c = status.clients;
  const busy = BUSY.includes(s.phase);
  el('server-progress').textContent = serverText(s);
  el('server-progress').classList.toggle('update-bad', ['failed', 'rolled_back'].includes(s.phase));
  if (el('update-server-btn')) el('update-server-btn').disabled = busy;

  const running = ['downloading', 'running'].includes(c.phase);
  el('update-clients-btn').disabled = busy || running || !c.ready;
  el('stop-clients-btn').hidden = !running;
  el('clients-progress').textContent =
    c.phase === 'downloading' ? `Downloading the client… ${c.percent}%` :
    c.phase === 'running' ? 'Updating. You can leave this page.' :
    c.message || (c.ready ? '' : status.available ? 'Update this server first.' :
      'Press "Check for updates" to look for the client of this version.');
  el('clients-progress').classList.toggle('update-bad', c.phase === 'stopped');

  el('client-rows').replaceChildren(...status.pcs.map((pc) => {
    const row = document.createElement('tr');
    for (const text of [`PC ${String(pc.number).padStart(2, '0')}`, pc.version, pc.state]) {
      row.insertCell().textContent = text;
    }
    return row;
  }));

  // The new version is running: reload so the page itself is the new one.
  if (wasBusy && !busy) location.reload();
  wasBusy = busy;
}

async function poll() {
  try {
    const res = await fetch('/dashboard/api/update/status');
    if (res.status === 401) { location.href = '/dashboard/login'; return; }
    if (res.ok) show(await res.json());
  } catch {
    if (wasBusy) el('server-progress').textContent = 'The server is restarting…';
  }
  setTimeout(poll, 2000);
}

async function checkForUpdate(btn) {
  btn.disabled = true;
  const answer = await shopRequest('POST', '/dashboard/api/update/check');
  btn.disabled = false;
  if (answer) doneAndReload(answer.available ? `Version ${answer.available} is available` : 'No newer version was found');
}

async function updateServer(version) {
  if (!confirm(`Update this server to ${version} now? The dashboard and coin slot will stop for a few minutes.`)) return;
  if (await shopRequest('POST', '/dashboard/api/update/server')) wasBusy = true;
}

async function updateClients() {
  if (await shopRequest('POST', '/dashboard/api/update/clients')) showToast('Updating the café PCs', 'success');
}

async function stopClients() {
  if (await shopRequest('POST', '/dashboard/api/update/clients/stop')) showToast('Stopped. PCs already installing will finish', 'success');
}

show(JSON.parse(el('update-status').textContent));
poll();
