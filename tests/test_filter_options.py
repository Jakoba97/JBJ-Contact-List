"""Admin > Filter Options: add / rename (merge) / delete tags, counties,
districts and industries, keeping contacts in step."""
from db import db
from models import Contact, OutreachOrg

URL = '/api/admin/filter-options/'


def _make(app, **kw):
    with app.app_context():
        c = Contact(**kw)
        db.session.add(c)
        db.session.commit()
        return c.id


def _get(app, cid):
    with app.app_context():
        return db.session.get(Contact, cid)


def _values(client, kind):
    return {r['value']: r['count'] for r in client.get(URL + kind).get_json()}


def test_admin_only(app, standard_client):
    assert standard_client.get(URL + 'tag').status_code == 403
    assert standard_client.post(URL + 'tag', json={'value': 'X'}).status_code == 403
    assert standard_client.get('/admin/filters').status_code == 302


def test_unknown_kind_404(app, admin_client):
    assert admin_client.get(URL + 'nope').status_code == 404


def test_page_loads(app, admin_client):
    page = admin_client.get('/admin/filters').data.decode()
    assert 'Filter Options' in page and 'data-kind="district"' in page and 'data-kind="industry"' in page
    assert admin_client.get('/admin/tags').status_code == 200


def test_defaults_seeded(app, admin_client):
    assert 'Dallas D14' in _values(admin_client, 'district')
    assert 'Healthcare' in _values(admin_client, 'industry')
    assert 'Healthcare' in admin_client.get('/api/industries').get_json()


def test_add_tag_shows_with_zero_and_rejects_duplicates(app, admin_client, standard_client):
    assert admin_client.post(URL + 'tag', json={'value': 'Donor'}).status_code == 201
    assert _values(admin_client, 'tag') == {'Donor': 0}
    assert 'Donor' in standard_client.get('/api/tags').get_json()
    assert admin_client.post(URL + 'tag', json={'value': 'donor'}).status_code == 400
    assert admin_client.post(URL + 'tag', json={'value': 'A, B'}).status_code == 400


def test_rename_tag_inside_combined_values(app, admin_client):
    a = _make(app, first_name='A', tag='Chamber, Clergy')
    b = _make(app, first_name='B', tag='chamber')
    res = admin_client.put(URL + 'tag', json={'old': 'Chamber', 'new': 'Business'})
    assert res.status_code == 200 and res.get_json()['contacts'] == 2
    assert _get(app, a).tag == 'Business, Clergy'
    assert _get(app, b).tag == 'Business'


def test_rename_into_existing_merges(app, admin_client):
    a = _make(app, first_name='A', tag='Clergy, Faith')
    _make(app, first_name='B', tag='Faith')
    res = admin_client.put(URL + 'tag', json={'old': 'Faith', 'new': 'clergy'})
    assert res.get_json()['merged'] is True
    assert _get(app, a).tag == 'Clergy'
    assert _values(admin_client, 'tag') == {'Clergy': 2}


def test_delete_tag_removes_it_from_contacts(app, admin_client):
    a = _make(app, first_name='A', tag='Chamber, Clergy')
    b = _make(app, first_name='B', tag='Clergy')
    assert admin_client.delete(URL + 'tag', json={'value': 'Clergy'}).get_json()['contacts'] == 2
    assert _get(app, a).tag == 'Chamber'
    assert _get(app, b).tag is None


def test_county_rename(app, admin_client, standard_client):
    a = _make(app, first_name='A', county='Dallas, Tarrant')
    admin_client.put(URL + 'county', json={'old': 'Tarrant', 'new': 'Tarrant County'})
    assert _get(app, a).county == 'Dallas, Tarrant County'
    assert 'Tarrant County' in standard_client.get('/api/counties').get_json()


def test_industry_rename_and_delete(app, admin_client):
    a = _make(app, first_name='A', industry='Healthcare')
    admin_client.put(URL + 'industry', json={'old': 'Healthcare', 'new': 'Health Care'})
    assert _get(app, a).industry == 'Health Care'
    assert 'Healthcare' not in _values(admin_client, 'industry')
    admin_client.delete(URL + 'industry', json={'value': 'Health Care'})
    assert _get(app, a).industry is None


def test_district_add_creates_org_and_is_usable(app, admin_client, standard_client):
    assert admin_client.post(URL + 'district', json={'value': 'San Antonio D1'}).status_code == 201
    with app.app_context():
        assert OutreachOrg.query.filter_by(organization='San Antonio D1').one().tag == 'Community Stakeholders'
    cid = standard_client.post('/api/contacts', json={'first_name': 'Sam', 'district': 'san antonio district 1'}).get_json()['id']
    assert _get(app, cid).district == 'San Antonio D1'


def test_district_rename_moves_org_and_contacts(app, admin_client, standard_client):
    a = _make(app, first_name='Ann', district='Dallas D3')
    admin_client.put(URL + 'district', json={'old': 'Dallas D3', 'new': 'Dallas D3 (North)'})
    assert _get(app, a).district == 'Dallas D3 (North)'
    with app.app_context():
        assert OutreachOrg.query.filter_by(organization='Dallas D3').count() == 0
        assert OutreachOrg.query.filter_by(organization='Dallas D3 (North)').count() == 1
    assert 'Ann' in standard_client.get('/organizations/Dallas%20D3%20(North)').data.decode()


def test_district_delete_clears_contacts_and_org_and_stays_deleted(app, admin_client):
    a = _make(app, first_name='A', district='Austin D2')
    admin_client.delete(URL + 'district', json={'value': 'Austin D2'})
    assert _get(app, a).district is None
    with app.app_context():
        assert OutreachOrg.query.filter_by(organization='Austin D2').count() == 0
        # Restarting must not bring it back.
        import filter_options
        from app import _seed_district_orgs
        filter_options.seed_defaults()
        _seed_district_orgs()
        assert OutreachOrg.query.filter_by(organization='Austin D2').count() == 0
    assert 'Austin D2' not in _values(admin_client, 'district')


def test_rename_or_delete_missing_option_404(app, admin_client):
    assert admin_client.put(URL + 'tag', json={'old': 'Ghost', 'new': 'X'}).status_code == 404
    assert admin_client.delete(URL + 'tag', json={'value': 'Ghost'}).status_code == 404
