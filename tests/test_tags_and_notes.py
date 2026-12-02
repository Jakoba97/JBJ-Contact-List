"""Tag filter splits comma-joined tags; contact notes import and edit."""
import io

import pytest

from db import db
from models import Contact


@pytest.fixture(autouse=True)
def _sync_upload(monkeypatch):
    monkeypatch.setenv('VERCEL', '1')


def _seed(app):
    with app.app_context():
        rows = [
            Contact(first_name='Both', tag='Chamber, Clergy'),
            Contact(first_name='Chamber', tag='chamber'),
            Contact(first_name='Clergy', tag='Clergy'),
            Contact(first_name='Edu', tag='Education'),
            Contact(first_name='None'),
        ]
        db.session.add_all(rows)
        db.session.commit()


def _names(client, tag):
    res = client.get('/api/contacts', query_string={'tag': tag, 'limit': 100})
    return {c['first_name'] for c in res.get_json()['contacts']}


def test_tag_options_are_split_and_deduped(app, standard_client):
    _seed(app)
    assert standard_client.get('/api/tags').get_json() == ['Chamber', 'Clergy', 'Education']


def test_filter_matches_any_value_in_a_combined_tag(app, standard_client):
    _seed(app)
    assert _names(standard_client, 'Clergy') == {'Both', 'Clergy'}
    assert _names(standard_client, 'Chamber') == {'Both', 'Chamber'}


def test_filter_with_several_tags_selected(app, standard_client):
    _seed(app)
    assert _names(standard_client, 'Clergy,Education') == {'Both', 'Clergy', 'Edu'}


def test_filter_with_unknown_tag_returns_nothing(app, standard_client):
    _seed(app)
    assert _names(standard_client, 'Nope') == set()


def test_imported_notes_are_saved_and_editable(app, admin_client):
    csv = ("First Name,Last Name,Email - Work,Company,Notes\n"
           "Nia,Notes,nia@example.com,Acme,Met at the gala\n")
    res = admin_client.post('/api/upload', data={'file': (io.BytesIO(csv.encode()), 'p.csv')},
                            content_type='multipart/form-data')
    assert res.status_code == 200, res.get_json()
    with app.app_context():
        cid = Contact.query.filter_by(email='nia@example.com').first().id
    assert admin_client.get(f'/api/contacts/{cid}').get_json()['notes'] == 'Met at the gala'

    assert admin_client.put(f'/api/contacts/{cid}', json={'notes': 'Follow up in May'}).status_code == 200
    assert admin_client.get(f'/api/contacts/{cid}').get_json()['notes'] == 'Follow up in May'
