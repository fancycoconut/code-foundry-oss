// Approvals page: stage filter, answer progress, the post-and-close label, two-step reject, and no double submits.
(() => {
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];

  // Filter cards by the stage they paused at.
  let stage = '';
  $$('.chip-btn').forEach(b => b.addEventListener('click', () => {
    stage = stage === b.dataset.stage ? '' : b.dataset.stage;
    $$('.chip-btn').forEach(x => x.setAttribute('aria-pressed', x.dataset.stage === stage));
    $$('.card[data-stage]').forEach(c => (c.hidden = !!stage && c.dataset.stage !== stage));
  }));

  // Remember sections you opened, so the live refresh waits while you read them.
  $$('details.sec').forEach(d => d.addEventListener('toggle', () => {
    if (d.open) d.dataset.userOpened = '1'; else delete d.dataset.userOpened;
  }));

  $$('form.decide').forEach(form => {
    const approve = form.querySelector('.approve');
    const reject = form.querySelector('.reject');
    // Only the label changes, so the decorative icon beside it stays.
    const approveLabel = approve.querySelector('.label');
    const rejectLabel = reject.querySelector('.label');
    const answers = $$('.answer', form);
    const progress = form.querySelector('.progress');
    const update = () => {
      const filled = answers.filter(a => a.value.trim()).length;
      if (progress) progress.textContent = `${filled} of ${answers.length} answered`;
      approve.disabled = filled < answers.length;
      approve.title = approve.disabled ? 'Answer every question first' : '';
    };
    answers.forEach(a => a.addEventListener('input', update));
    update();

    const close = form.querySelector('input[name=close]');
    if (close) close.addEventListener('change', () => {
      approveLabel.textContent = close.checked ? 'Approve, post and close' : 'Approve and post';
    });

    // Reject needs a second click, so a stray click can't fail a run.
    let armed = false;
    reject.addEventListener('click', e => {
      if (armed) return; // second click: let the form submit as rejected
      e.preventDefault();
      armed = true;
      rejectLabel.textContent = 'Click again to reject';
      setTimeout(() => { armed = false; rejectLabel.textContent = 'Reject'; }, 4000);
    });

    form.addEventListener('submit', e => {
      e.preventDefault();
      submit((e.submitter && e.submitter.value) || 'approved');
    });

    function submit(decision) {
      const hidden = document.createElement('input');
      hidden.type = 'hidden'; hidden.name = 'decision'; hidden.value = decision;
      form.append(hidden);
      $$('button', form).forEach(b => (b.disabled = true));
      (decision === 'approved' ? approveLabel : rejectLabel).textContent = 'Recording…';
      HTMLFormElement.prototype.submit.call(form);
    }
  });

  $$('.flash .dismiss').forEach(b => b.addEventListener('click', () => b.parentElement.remove()));
  // Drop ?msg= from the address bar so a reload doesn't show the message again.
  const url = new URL(location.href);
  if (url.searchParams.has('msg')) { url.searchParams.delete('msg'); history.replaceState(null, '', url); }
})();
