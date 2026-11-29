"""Static URLs carry the file's mtime, so a deploy reaches browsers that cached
the old file (nginx: expires 1d). Found 2026-11-29: the new feedback box rendered
unstyled for a day-old cached style.css."""
import os
import re

import app as app_module


def test_static_url_carries_mtime(app):
    with app.test_request_context():
        url = app_module.url_for('static', filename='css/style.css')
    mtime = int(os.stat(os.path.join(app.static_folder, 'css/style.css')).st_mtime)
    assert url == f'/static/css/style.css?v={mtime}'


def test_page_links_versioned_stylesheet(client):
    html = client.get('/login').get_data(as_text=True)
    assert re.search(r'/static/css/style\.css\?v=\d+', html)


def test_missing_file_gets_no_version(app):
    with app.test_request_context():
        assert app_module.url_for('static', filename='nope.css') == '/static/nope.css'
