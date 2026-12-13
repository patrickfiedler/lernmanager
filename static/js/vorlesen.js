/* Read-aloud: one clip per visible line inside .task-content and [data-vorlesen],
   found by its text. The line rule is the same as in vorlesen.py. Nothing plays on its own,
   playback stops after each line, the highlight stays. */
(function () {
    'use strict';
    var clips = JSON.parse(document.getElementById('vorlesen-clips').textContent);
    var LINE_TAGS = /^(P|LI|OL|UL|BR|HR|DIV|PRE|BLOCKQUOTE|TABLE|TR|TH|TD|H[1-6])$/;
    var SKIP = '.step-box, .uebung, .qi-handle, .qi-pos, .qi-controls, button, select, script';

    /* Every line that has audio, in page order. Rebuilt on each use: the page
       adds step boxes and re-renders sortable questions after loading. */
    function lines() {
        var found = [], parts = [];
        function flush() {
            var key = parts.map(function (n) { return n.data; }).join('').replace(/\s+/g, ' ').trim();
            if (Object.prototype.hasOwnProperty.call(clips, key)) {
                // Whitespace between tags belongs to no line.
                parts = parts.filter(function (n) { return n.data.trim(); });
                var range = document.createRange();
                range.setStart(parts[0], 0);
                range.setEnd(parts[parts.length - 1], parts[parts.length - 1].length);
                found.push({range: range, url: clips[key], element: parts[0].parentElement, text: key});
            }
            parts = [];
        }
        function walk(node) {
            if (node.nodeType === Node.TEXT_NODE) { parts.push(node); return; }
            if (node.nodeType !== Node.ELEMENT_NODE || node.matches(SKIP)) return;
            var isLine = LINE_TAGS.test(node.tagName) || /(^| )qi-/.test(node.className);
            if (isLine) flush();
            node.childNodes.forEach(walk);
            if (isLine) flush();
        }
        document.querySelectorAll('.task-content, [data-vorlesen]').forEach(function (box) {
            walk(box);
            flush();
        });
        return found;
    }

    var bar = document.getElementById('vorlesen-leiste');
    var again = bar.querySelector('[data-vorlesen-knopf="nochmal"]');
    var audio = new Audio();
    var current = -1, marked = null, playing = null;

    /* Every use is logged: action, page, line. Never in the way of playing. */
    function log(aktion, line) {
        var data = {aktion: aktion, seite: bar.dataset.seite, thema: Number(bar.dataset.thema)};
        if (bar.dataset.aufgabe) data.aufgabe = Number(bar.dataset.aufgabe);
        if (line) { data.zeile = line.number; data.zeilen = line.total; data.text = line.text; }
        fetch(bar.dataset.logUrl, {
            method: 'POST', credentials: 'same-origin', keepalive: true,
            headers: {'Content-Type': 'application/json',
                      'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content},
            body: JSON.stringify(data)
        }).catch(function () {});
    }

    function unmark() {
        if (window.CSS && CSS.highlights) CSS.highlights.delete('vorlesen');
        if (marked) marked.classList.remove('vorlesen-markiert');
        marked = null;
    }

    function play(index, aktion) {
        var all = lines();
        if (!all.length) return;
        current = Math.max(0, Math.min(index, all.length - 1));
        var line = all[current];
        playing = {number: current + 1, total: all.length, text: line.text};
        log(aktion, playing);
        unmark();
        var details = line.element.closest('details');
        if (details) details.open = true;
        if (window.CSS && CSS.highlights) {
            CSS.highlights.set('vorlesen', new Highlight(line.range));
        } else {                       // older browsers: mark the whole element
            marked = line.element;
            marked.classList.add('vorlesen-markiert');
        }
        line.element.scrollIntoView({block: 'nearest', behavior: 'smooth'});
        again.textContent = '↻ Nochmal';
        audio.src = line.url;
        audio.play();
    }

    var actions = {
        zurueck: function () { play(current - 1, 'zurueck'); },
        nochmal: function () { play(current < 0 ? 0 : current, current < 0 ? 'start' : 'nochmal'); },
        weiter: function () { play(current + 1, current < 0 ? 'start' : 'weiter'); },
        stopp: function () { audio.pause(); unmark(); log('stopp', playing); }
    };
    bar.querySelectorAll('[data-vorlesen-knopf]').forEach(function (button) {
        button.addEventListener('click', actions[button.dataset.vorlesenKnopf]);
    });

    audio.addEventListener('ended', function () { log('ende', playing); });

    if (lines().length) {
        log('angezeigt');
        bar.hidden = false;
        document.body.classList.add('vorlesen-aktiv');
    }
})();
