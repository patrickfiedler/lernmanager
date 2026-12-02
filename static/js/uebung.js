/* Practice questions between two work steps. Free text: save, then show the
   model answer. Graded types: check, then verdict, rueckverweis or solution as
   the server decides. Neither answer comes from the server before a try.
   All texts go into the page as textContent only. */
(function () {
    async function sende(box, inhalt) {
        const antwort = await fetch(box.dataset.url, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content
            },
            body: JSON.stringify(Object.assign({frage: Number(box.dataset.frage)}, inhalt))
        });
        const daten = await antwort.json();
        if (!antwort.ok) throw new Error(daten.message || daten.error);
        return daten;
    }

    /* One button, one request at a time, errors next to the button. */
    function knopfSendet(box, inhalt, erfolg) {
        const knopf = box.querySelector(':scope > button');
        const meldung = box.querySelector('.uebung-meldung');
        knopf.addEventListener('click', async () => {
            knopf.disabled = true;
            meldung.textContent = '';
            try {
                const daten = await sende(box, inhalt());
                knopf.disabled = false;
                erfolg(daten, knopf, meldung);
            } catch (e) {
                knopf.disabled = false;
                meldung.textContent = e.message || 'Nicht gespeichert. Versuche es noch einmal.';
            }
        });
    }

    /* ---------- graded types ---------- */

    function zeichne(feld, q, nr) {
        if (q.image) {
            const bild = document.createElement('img');
            bild.src = q.image;
            bild.alt = '';
            bild.className = 'quiz-option-image';
            feld.before(bild);
        }
        if (QuizInteractive.supports(q.type)) {
            QuizInteractive.render(feld, q);
            return () => QuizInteractive.getAnswer(feld, q);
        }
        if (q.type === 'fill_blank') {
            const eingabe = document.createElement('input');
            eingabe.type = 'text';
            eingabe.className = 'form-control';
            eingabe.autocomplete = 'off';
            eingabe.setAttribute('aria-label', q.text);
            feld.append(eingabe);
            return () => eingabe.value;
        }
        q.options.forEach(o => {
            const zeile = document.createElement('label');
            zeile.className = 'quiz-option';
            const wahl = document.createElement('input');
            wahl.type = q.mehrfach ? 'checkbox' : 'radio';
            wahl.name = 'uebung-wahl-' + nr;
            wahl.value = o.nr;
            const text = document.createElement('span');
            text.textContent = o.text;
            zeile.append(wahl, text);
            if (o.image) {
                const bild = document.createElement('img');
                bild.src = o.image;
                bild.alt = o.text;
                bild.className = 'quiz-option-image';
                zeile.append(bild);
            }
            feld.append(zeile);
        });
        return () => Array.from(feld.querySelectorAll('input:checked'), w => Number(w.value));
    }

    function zeigeStand(box, stand) {
        const verweis = box.querySelector('.uebung-verweis');
        verweis.hidden = !stand.verweis || stand.aufgeloest;
        verweis.textContent = stand.verweis ? '📖 ' + stand.verweis : '';
        const loesung = box.querySelector('.uebung-loesung');
        loesung.hidden = !stand.aufgeloest;
        loesung.textContent = stand.aufgeloest ? '✅ Richtig wäre: ' + stand.loesung : '';
        if (!stand.geloest && !stand.aufgeloest) return;
        const feld = box.querySelector('.uebung-eingabe');
        if (feld.querySelector('.qi-matching, .qi-list')) QuizInteractive.lock(feld);
        feld.querySelectorAll('input').forEach(i => { i.disabled = true; });
        box.querySelector(':scope > button').hidden = true;
        if (stand.geloest) box.querySelector('.uebung-meldung').textContent = '✅ Richtig!';
    }

    function pruefFrage(box) {
        const stand = JSON.parse(box.dataset.stand);
        const feld = box.querySelector('.uebung-eingabe');
        // A finished question needs no widget: only the verdict or the solution.
        const fertig = stand.geloest || stand.aufgeloest;
        const lese = fertig ? null : zeichne(feld, JSON.parse(box.dataset.question), box.dataset.frage);
        zeigeStand(box, stand);
        if (fertig) return;
        knopfSendet(box, () => ({antwort: lese()}), (daten, knopf, meldung) => {
            const rest = daten.stand.rest;
            meldung.textContent = daten.richtig || daten.stand.aufgeloest ? daten.meldung
                : `${daten.meldung} Noch ${rest} ${rest === 1 ? 'Versuch' : 'Versuche'}.`;
            zeigeStand(box, daten.stand);
        });
    }

    /* ---------- free text ---------- */

    function zeige(box, daten) {
        box.querySelector('.uebung-muster-text').textContent = daten.musterloesung;
        box.querySelector('.uebung-muster').hidden = false;
        const liste = box.querySelector('.uebung-fruehere ul');
        const fruehere = daten.versionen.slice(0, -1);
        liste.replaceChildren(...fruehere.map(text => {
            const li = document.createElement('li');
            li.textContent = text;
            return li;
        }));
        box.querySelector('.uebung-fruehere').hidden = !fruehere.length;
        box.querySelector('button').textContent = 'Verbesserte Antwort speichern';
    }

    document.querySelectorAll('.uebung-frage').forEach(box => {
        if (!box.classList.contains('uebung-text')) return pruefFrage(box);
        const feld = box.querySelector('textarea');
        knopfSendet(box, () => ({text: feld.value}), (daten, knopf, meldung) => {
            zeige(box, daten);
            meldung.textContent = 'Gespeichert.';
        });
    });
})();
