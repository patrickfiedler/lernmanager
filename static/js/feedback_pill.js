/* Feedback pill (bottom right of the page column), dashboard + topic pages.
 *
 * Grey "⏳ Abgabe wird geprüft …" while the grading service works, blue
 * "💬 Rückmeldung ist da" with one soft pulse when the hints are in. A click leads
 * to the upload card of the task the hints belong to; opening it marks them seen
 * and the pill is gone. Errors and uncovered tasks: no pill at all.
 *
 * A page that shows the hints itself (topic page, card of that task) listens to
 * the 'feedback-update' event; when the hints are visible there, the pill hides
 * and marks them seen. Hints are AI text: textContent only, never innerHTML.
 */
(function () {
    const POLL_MS = 15000;
    const MAX_POLLS = 40;                 // 10 minutes; the next page load asks again
    const state = { timer: null, shown: false, lastStatus: null, flyFrom: null, seenSent: false };
    const toast = () => document.getElementById('ai-toast');
    const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    function place() {
        const el = toast();
        if (!el) return;
        const col = document.querySelector(el.dataset.column || '.container');
        if (!col || window.innerWidth <= 768) { el.style.right = ''; return; }
        const r = col.getBoundingClientRect();
        el.style.right = Math.max(8, window.innerWidth - r.right + 16) + 'px';
    }

    function hintsVisibleHere(fb) {
        return !!document.querySelector(`.ai-feedback-box[data-subtask-id="${fb.subtask_id}"]`);
    }

    function markSeen(fb) {
        if (state.seenSent) return;
        state.seenSent = true;
        const meta = document.querySelector('meta[name="csrf-token"]');
        fetch(toast().dataset.seenUrl, {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRFToken': meta ? meta.content : '' },
            body: JSON.stringify({ id: fb.id }),
        }).catch(() => {});
    }

    function render(fb) {
        const el = toast();
        if (!el) return;
        document.dispatchEvent(new CustomEvent('feedback-update', { detail: fb }));
        const status = fb && fb.status;
        const done = status === 'done';
        const here = done && hintsVisibleHere(fb);
        if (here && !fb.seen) markSeen(fb);
        if (!status || status === 'failed' || fb.seen || here) {
            el.hidden = true; state.shown = false; state.lastStatus = status; return;
        }
        el.href = fb.url || '#';
        el.classList.toggle('ai-toast-ready', done);
        el.textContent = done ? '💬 Rückmeldung ist da' : '⏳ Abgabe wird geprüft …';
        const first = !state.shown;
        el.hidden = false;
        state.shown = true;
        place();
        if (done && state.lastStatus && state.lastStatus !== 'done' && !reducedMotion()) {
            el.classList.remove('ai-toast-pulse');
            void el.offsetWidth;          // restart the one pulse
            el.classList.add('ai-toast-pulse');
        }
        if (first && state.flyFrom && !reducedMotion()) {
            // The note in the upload card moves into the corner: students see where it went.
            const from = state.flyFrom.getBoundingClientRect();
            const to = el.getBoundingClientRect();
            el.style.transition = 'none';
            el.style.transform = `translate(${from.left - to.left}px, ${from.top - to.top}px)`;
            void el.offsetWidth;
            el.style.transition = '';
            el.style.transform = '';
            state.flyFrom.style.visibility = 'hidden';
        }
        state.flyFrom = null;
        state.lastStatus = status;
    }

    function poll() {
        const el = toast();
        if (!el) return Promise.resolve(null);
        return fetch(el.dataset.url, { credentials: 'same-origin' })
            .then(r => r.ok ? r.json() : null)
            .then(fb => { if (fb) render(fb); return fb; })
            .catch(() => null);
    }

    function start(fromEl) {
        if (fromEl) state.flyFrom = fromEl;
        state.seenSent = false;
        if (state.timer) { poll(); return; }
        let polls = 0;
        const tick = () => poll().then(fb => {
            if (!fb || fb.status === 'pending' || fb.status === 'sent') return;
            clearInterval(state.timer); state.timer = null;
        });
        state.timer = setInterval(() => {
            if (++polls > MAX_POLLS) { clearInterval(state.timer); state.timer = null; return; }
            tick();
        }, POLL_MS);
        tick();
    }

    window.FeedbackPill = { start };

    document.addEventListener('DOMContentLoaded', () => {
        if (!toast()) return;
        const col = document.querySelector(toast().dataset.column || '.container');
        if (col && window.ResizeObserver) new ResizeObserver(place).observe(col);
        window.addEventListener('resize', place);
        start();                          // one ask on load; keeps asking only while checking
    });
})();
