/* Progressive enhancement: native links and disclosures work without JavaScript. */
(() => {
  'use strict';

  const visits = document.querySelector('[data-goatcounter]');
  if (visits && location.origin === 'https://hanyuyuan6.github.io' &&
      ['/', '/index.html'].includes(location.pathname)) {
    const site = visits.dataset.goatcounter;
    // Both homepage URLs share one counter. Send only the root path.
    const pixel = new Image();
    pixel.referrerPolicy = 'no-referrer';
    pixel.src = `${site}/count?p=%2F`;

    // Keep the start date fixed at the first day of homepage tracking.
    fetch(`${site}/counter/%2F.json?start=2026-12-14`, {referrerPolicy: 'no-referrer'})
      .then(response => response.ok ? response.json() : null)
      .then(data => {
        const count = data?.count;
        if (typeof count !== 'string' || !/^\d+([,.\s]\d{3})*$/.test(count)) return;
        visits.querySelector('strong').textContent = count.replace(/[.\s]/g, ',');
        visits.hidden = false;
      })
      .catch(() => { /* Keep the counter hidden when statistics are unavailable. */ });
  }

  // Once the heading has scrolled away, the bar takes over the name.
  const bar = document.querySelector('.site-header');
  const heading = document.querySelector('h1');
  if (bar && heading && 'IntersectionObserver' in window) {
    new IntersectionObserver(([entry]) => bar.classList.toggle('is-past', !entry.isIntersecting), {rootMargin: `-${bar.offsetHeight}px 0px 0px`}).observe(heading);
  }

  // Lists behind "More": a link into one opens it, printing opens all, and closing one from its
  // far end returns the reader to the top of its section.
  const lists = [...document.querySelectorAll('details.more')];
  const reveal = () => {
    const target = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1)));
    const list = target && target.closest('details.more');
    if (!list || list.open) return;
    list.open = true;
    target.scrollIntoView();
  };
  window.addEventListener('hashchange', reveal);
  reveal();
  let folded = [];
  window.addEventListener('beforeprint', () => { folded = lists.filter(list => !list.open); folded.forEach(list => { list.open = true; }); });
  window.addEventListener('afterprint', () => folded.forEach(list => { list.open = false; }));
  lists.forEach(list => list.querySelector('summary').addEventListener('click', () => {
    const section = list.closest('section');
    if (list.open && section.getBoundingClientRect().top < 0) section.scrollIntoView();
  }));

  if (typeof HTMLDialogElement === 'undefined') return;
  let dialog;
  let image;
  let title;
  let original;
  let zoom;
  let viewport;
  let previousFocus;

  function createFigureDialog() {
    dialog = document.createElement('dialog');
    dialog.className = 'figure-dialog';
    dialog.setAttribute('aria-labelledby', 'figure-dialog-title');
    const header = document.createElement('div');
    header.className = 'figure-dialog-heading';
    title = document.createElement('p');
    title.id = 'figure-dialog-title';
    const actions = document.createElement('div');
    actions.className = 'figure-dialog-actions';
    original = document.createElement('a');
    original.textContent = 'Original ↗';
    original.target = '_blank';
    original.rel = 'noopener noreferrer';
    original.setAttribute('aria-label', 'Open original figure in a new tab');
    zoom = document.createElement('button');
    zoom.type = 'button';
    zoom.textContent = 'Zoom in';
    zoom.setAttribute('aria-pressed', 'false');
    zoom.addEventListener('click', () => enlarge(!dialog.classList.contains('is-zoomed')));
    const close = document.createElement('button');
    close.type = 'button';
    close.textContent = 'Close ×';
    close.autofocus = true;
    close.addEventListener('click', () => dialog.close());
    image = document.createElement('img');
    image.addEventListener('click', event => enlarge(!dialog.classList.contains('is-zoomed'),
      event.offsetX / image.clientWidth, event.offsetY / image.clientHeight));
    viewport = document.createElement('div');
    viewport.className = 'figure-dialog-view';
    viewport.tabIndex = 0;
    viewport.setAttribute('aria-label', 'Figure; scroll to explore when zoomed');
    viewport.append(image);
    actions.append(original, zoom, close);
    header.append(title, actions);
    dialog.append(header, viewport);
    dialog.addEventListener('close', () => previousFocus?.focus());
    viewport.addEventListener('click', event => { if (event.target === viewport) dialog.close(); });
    document.body.append(dialog);
  }

  // x and y name the point of the figure that was clicked, so the enlarged view opens there.
  function enlarge(on, x = 0, y = 0) {
    dialog.classList.toggle('is-zoomed', on);
    zoom.textContent = on ? 'Fit figure' : 'Zoom in';
    zoom.setAttribute('aria-pressed', String(on));
    viewport.scrollTo(x * viewport.scrollWidth - viewport.clientWidth / 2, y * viewport.scrollHeight - viewport.clientHeight / 2);
  }

  // The plate grows out of its place on the page, so it is plainly the same figure.
  function grow(from, to, open) {
    if (!document.startViewTransition || matchMedia('(prefers-reduced-motion: reduce)').matches) { open(); return; }
    from.style.viewTransitionName = 'figure';
    document.startViewTransition(() => {
      from.style.viewTransitionName = '';
      to.style.viewTransitionName = 'figure';
      open();
    }).finished.catch(() => { /* a hidden tab skips the animation; the figure still opens */ }).finally(() => { to.style.viewTransitionName = ''; });
  }

  document.querySelectorAll('.figure-link').forEach(link => {
    link.addEventListener('click', event => {
      if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const preview = link.querySelector('img');
      if (!preview) return;
      event.preventDefault();
      if (!dialog) createFigureDialog();
      previousFocus = link;
      title.textContent = link.getAttribute('aria-label').replace(/^Open /, '').replace(/ at full size$/, '');
      image.alt = preview.alt;
      image.style.setProperty('--ar', preview.getAttribute('width') / preview.getAttribute('height'));
      image.style.removeProperty('--full');
      // The preview is already loaded, so the view is never blank; the original replaces it once decoded.
      image.src = preview.currentSrc || link.href;
      const full = new Image();
      full.src = original.href = link.href;
      full.decode().then(() => {
        if (original.href !== full.src) return;
        image.style.setProperty('--full', `${full.naturalWidth}px`);
        image.src = full.src;
      }, () => {});
      enlarge(false);
      grow(link, viewport, () => dialog.showModal());
    });
  });
})();
