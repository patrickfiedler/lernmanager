"""Required slide titles: fuzzy for typos, exact for numbers, one slide per title."""
import pytest
import artifact_checker as ac


def _found(required, titles):
    return [required[i] for i in sorted(ac._titles_found(required, titles, 0.6))]


@pytest.mark.parametrize("title", ["Quelle 2", "Qelle 2", "quelle2", "3 - Quelle 2", "Quelle 2: Wiki"])
def test_the_same_number_still_matches_with_typos_and_additions(title):
    assert _found(["Quelle 2"], [title]) == ["Quelle 2"]


@pytest.mark.parametrize("title", ["Quelle 1", "2 - Quelle 1", "Quelle"])
def test_another_number_is_another_slide(title):
    assert _found(["Quelle 2"], [title]) == []


def test_a_students_own_slide_numbering_is_ignored():
    assert _found(["Meine Frage"], ["1 - Meine Frage"]) == ["Meine Frage"]


def test_one_slide_title_counts_once_and_goes_to_its_best_match():
    required = ["Erlaubtes Bild", "Mein eigenes Bild"]
    assert _found(required, ["Mein eigenes Bild"]) == ["Mein eigenes Bild"]
    assert _found(required, ["Mein eigenes Bild", "Erlaubtes Bild"]) == required


def test_a_required_heading_keeps_its_number_too():
    rule = {"text": "Versuch 2", "kind": "heading"}
    block = {"kind": "heading", "region": "body", "text": "Versuch 1"}
    assert not ac._text_present([block], rule, 0.6)
