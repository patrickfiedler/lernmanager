"""static/js/zip_times.js, run with node against real zip files."""
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / 'static' / 'js' / 'zip_times.js'
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node not installed')


def _times(path):
    code = (f"const {{zipFileTimes}} = require({json.dumps(str(SCRIPT))});"
            "const fs = require('fs');"
            f"zipFileTimes(new Blob([fs.readFileSync({json.dumps(str(path))})]))"
            ".then(t => console.log(JSON.stringify(t)))")
    out = subprocess.run(['node', '-e', code], capture_output=True, text=True, check=True,
                         env={**os.environ, 'TZ': 'Europe/Berlin'})
    return json.loads(out.stdout)


def test_zip_date_is_read_as_local_time(tmp_path):
    path = tmp_path / 'a.zip'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr(zipfile.ZipInfo('anna/Prüfbericht.docx', date_time=(2026, 11, 25, 10, 30, 0)), b'x')
    assert _times(path) == {'anna/Prüfbericht.docx': '2026-11-25T09:30:00Z'}


@pytest.mark.skipif(not shutil.which('7z'), reason='7z not installed')
def test_ntfs_time_wins(tmp_path):
    (tmp_path / 'anna').mkdir()
    source = tmp_path / 'anna' / 'a.txt'
    source.write_text('x')
    os.utime(source, (1_700_000_001, 1_700_000_001))  # odd second: the zip date cannot hold it
    subprocess.run(['7z', 'a', '-tzip', '-mtc=on', 'b.zip', 'anna/a.txt'], cwd=tmp_path,
                   check=True, capture_output=True)
    assert _times(tmp_path / 'b.zip')['anna/a.txt'] == '2023-11-14T22:13:21Z'
