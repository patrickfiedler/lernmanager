"""The file name check (artifact_gate.filename): containment, never blocking,
one sentence saying what to do."""
from artifact_checker import check_filename, check_gate


def test_correct_name_gives_no_hint():
    assert check_filename("meine-fachraumregeln.docx", "meine-fachraumregeln") is None


def test_wrong_name_says_what_to_do_and_what_the_file_is_called():
    hint = check_filename("01_Deckblatt.docx", "meine-fachraumregeln")
    assert hint == ('Benenne deine Datei so, dass „meine-fachraumregeln.docx“ darin steht. '
                    'Deine Datei heißt „01_Deckblatt.docx“.')


# Containment, not equality (2026-09-03): a version suffix and the "(1)" of a second
# download are not mistakes.
def test_suffixes_and_prefixes_pass():
    for name in ("1-startklar_v2.docx", "1-startklar (1).docx", "MBI_1-startklar.docx"):
        assert check_filename(name, "1-startklar") is None, name


def test_expected_authored_with_extension():
    assert check_filename("meine-fachraumregeln.docx", "meine-fachraumregeln.docx") is None
    assert "regeln.docx.docx" not in check_filename("x.docx", "regeln.docx")


def test_upload_without_extension_shows_bare_name():
    assert "„regeln“ darin" in check_filename("ohne_endung", "regeln")


# Templates are named "vorlage-<target name>" (MBI, 2026-12-02): the target is
# contained, but the student has not renamed the file yet.
def test_leftover_template_prefix_gets_its_own_hint():
    assert check_filename("Vorlage-1-startklar.docx", "1-startklar").startswith(
        "Lösche „vorlage-“ aus dem Dateinamen.")
    assert check_filename("vorlage-3-schulweg.xlsx", "1-startklar").startswith("Benenne")


def test_expected_name_containing_the_prefix_is_exempt():
    assert check_filename("meine-briefvorlage-neu.docx", "briefvorlage-neu") is None


def test_gate_lists_the_name_with_hints_or_hits_but_never_fails_on_it():
    gate = {"format": [".docx"], "filename": "regeln"}
    bad = check_gate(b"kein zip", "x.docx", gate)
    assert bad["warnings"][0].startswith("Benenne")
    good = check_gate(b"kein zip", "regeln.docx", gate)
    assert good["matches"][0] == "Dateiname passt"
