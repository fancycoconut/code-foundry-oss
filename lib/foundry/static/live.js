// Served pages only.
// Reload every 10s for new runs, pauses and PR status, but never while you're typing,
// have something filled in, or have a run's details open.
setInterval(() => {
  // A result draft starts filled in, so only a change from what the server sent counts.
  const busy = [...document.querySelectorAll('textarea,input[type=search],input[type=checkbox]')]
    .some(x => x.value !== x.defaultValue || x.checked !== x.defaultChecked || x === document.activeElement);
  const reading = document.querySelector('tr.run.open, details.sec[data-user-opened]');
  if (busy || reading || document.hidden) return;
  const token = new URLSearchParams(location.search).get('token') || '';
  location.replace(location.pathname + '?token=' + encodeURIComponent(token));
}, 10000);

// Browser notifications for runs that newly need you: a pause, a failure, red CI or new review comments.
// The page only shows the server's text (textContent, never HTML), so ticket or PR text can't inject markup.
(() => {
  const meta = document.querySelector('meta[name=foundry-alerts]');
  let alerts = [];
  try { alerts = JSON.parse(meta ? meta.content : '[]'); } catch (e) { return; }
  const key = 'foundry.alerts';
  let seen = null;
  try { seen = JSON.parse(localStorage.getItem(key)); } catch (e) {}
  try { localStorage.setItem(key, JSON.stringify(alerts.map(a => a.k))); } catch (e) {}
  const btn = document.getElementById('notify');
  if (!('Notification' in window)) return;
  if (btn && Notification.permission === 'default') {
    btn.hidden = false;
    btn.addEventListener('click', () => Notification.requestPermission().then(() => { btn.hidden = true; }));
  }
  // The first load only remembers what's already there, so opening the page doesn't fire a burst.
  if (!Array.isArray(seen) || Notification.permission !== 'granted') return;
  const fresh = alerts.filter(a => !seen.includes(a.k));
  if (!fresh.length) return;
  const n = new Notification('Code Foundry', {
    body: fresh.slice(0, 4).map(a => a.t).join('\n') + (fresh.length > 4 ? `\n+${fresh.length - 4} more` : ''),
    tag: 'foundry-alerts',
  });
  n.onclick = () => { window.focus(); n.close(); };
})();
