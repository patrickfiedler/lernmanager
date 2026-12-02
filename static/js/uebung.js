/* Practice question between two work steps: save the answer, then show the
   model answer. The model answer only comes from the server after saving.
   Student and model texts go into the page as textContent only. */
(function () {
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
        const feld = box.querySelector('textarea');
        const knopf = box.querySelector('button');
        const meldung = box.querySelector('.uebung-meldung');
        knopf.addEventListener('click', async () => {
            knopf.disabled = true;
            meldung.textContent = '';
            try {
                const antwort = await fetch(box.dataset.url, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content
                    },
                    body: JSON.stringify({frage: Number(box.dataset.frage), text: feld.value})
                });
                const daten = await antwort.json();
                if (!antwort.ok) throw new Error(daten.message || daten.error);
                zeige(box, daten);
                meldung.textContent = 'Gespeichert.';
            } catch (e) {
                meldung.textContent = e.message || 'Nicht gespeichert. Versuche es noch einmal.';
            } finally {
                knopf.disabled = false;
            }
        });
    });
})();
