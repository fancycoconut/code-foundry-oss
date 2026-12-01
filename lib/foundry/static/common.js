// Shared by every page: relative times and copy buttons.
(() => {
  const now = Date.now();
  document.querySelectorAll('time[datetime]').forEach(t => {
    const s = (now - Date.parse(t.dateTime)) / 1000;
    if (isNaN(s)) return;
    t.title = t.textContent;
    t.textContent = s < 60 ? 'just now' : s < 3600 ? Math.floor(s / 60) + 'm ago'
      : s < 86400 ? Math.floor(s / 3600) + 'h ago' : Math.floor(s / 86400) + 'd ago';
  });
  document.addEventListener('click', e => {
    const btn = e.target.closest('.copy');
    if (!btn) return;
    e.stopPropagation();
    const done = text => { btn.textContent = text; setTimeout(() => (btn.textContent = 'Copy'), 1400); };
    (navigator.clipboard ? navigator.clipboard.writeText(btn.dataset.copy) : Promise.reject())
      .then(() => done('Copied'), () => done('Select & ⌘C'));
  });
})();
