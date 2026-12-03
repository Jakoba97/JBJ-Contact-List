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


def test_notes_are_added_not_overwritten(app, admin_client, standard_client):
    cid = admin_client.post('/api/contacts', json={'first_name': 'Noted'}).get_json()['id']
    assert admin_client.post(f'/api/contacts/{cid}/notes', json={'body': 'First from admin'}).status_code == 201
    assert standard_client.post(f'/api/contacts/{cid}/notes', json={'body': 'Second from staff'}).status_code == 201
    assert standard_client.post(f'/api/contacts/{cid}/notes', json={'body': '   '}).status_code == 400

    notes = admin_client.get(f'/api/contacts/{cid}/notes').get_json()['notes']
    assert [(n['author_name'], n['body']) for n in notes] == [
        ('Standard Test', 'Second from staff'), ('Admin Test', 'First from admin')]
    assert all(n['created_at'] for n in notes)


def test_only_author_or_admin_can_delete_a_note(app, admin_client, standard_client):
    cid = admin_client.post('/api/contacts', json={'first_name': 'Noted'}).get_json()['id']
    admin_note = admin_client.post(f'/api/contacts/{cid}/notes', json={'body': 'admin'}).get_json()['id']
    staff_note = standard_client.post(f'/api/contacts/{cid}/notes', json={'body': 'staff'}).get_json()['id']
    assert standard_client.delete(f'/api/contact-notes/{admin_note}').status_code == 403
    assert standard_client.delete(f'/api/contact-notes/{staff_note}').status_code == 200
    assert admin_client.delete(f'/api/contact-notes/{admin_note}').status_code == 200
    assert admin_client.get(f'/api/contacts/{cid}/notes').get_json()['notes'] == []


def test_imported_note_listed_separately_and_purge_removes_notes(app, admin_client):
    from models import ContactNote
    cid = admin_client.post('/api/contacts', json={'first_name': 'Imp', 'notes': 'From the sheet'}).get_json()['id']
    admin_client.post(f'/api/contacts/{cid}/notes', json={'body': 'added later'})
    assert admin_client.get(f'/api/contacts/{cid}/notes').get_json()['imported'] == 'From the sheet'
    admin_client.delete(f'/api/contacts/{cid}')
    assert admin_client.delete(f'/api/contacts/{cid}/purge').status_code == 200
    with app.app_context():
        assert ContactNote.query.filter_by(contact_id=cid).count() == 0


def test_facet_counts(app, standard_client):
    _seed(app)
    with app.app_context():
        for c in Contact.query.all():
            c.county = 'Dallas' if c.first_name in ('Both', 'Clergy') else 'Tarrant'
        db.session.commit()
    f = standard_client.get('/api/contacts/facets').get_json()
    assert f['total'] == 5
    assert f['tags'] == {'Chamber': 2, 'Clergy': 2, 'Education': 1}
    assert f['counties'] == {'Dallas': 2, 'Tarrant': 3}
    assert f['followup'][''] == 5 and f['followup']['never'] == 5
    assert f['favorites'] == 0

    # A section's counts ignore its own filter but apply the others.
    f = standard_client.get('/api/contacts/facets', query_string={'county': 'Dallas'}).get_json()
    assert f['total'] == 2
    assert f['counties'] == {'Dallas': 2, 'Tarrant': 3}
    assert f['tags'] == {'Chamber': 1, 'Clergy': 2}


def test_contacts_page_has_filter_sidebar(app, standard_client):
    page = standard_client.get('/').data.decode()
    assert 'id="filterSidebar"' in page and 'id="clearFiltersBtn"' in page
    assert 'id="applyFiltersBtn"' not in page   # changes apply right away
