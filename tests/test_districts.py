"""Council districts: contact field, filter, and Community Stakeholders orgs."""
import io

import pytest

from districts import DISTRICT_OPTIONS, normalize_district
from models import Contact, OutreachOrg


@pytest.fixture(autouse=True)
def _sync_upload(monkeypatch):
    monkeypatch.setenv('VERCEL', '1')


def test_district_list():
    assert DISTRICT_OPTIONS[0] == 'Fort Worth D2' and 'Fort Worth D11' in DISTRICT_OPTIONS
    assert 'Fort Worth D1' not in DISTRICT_OPTIONS
    assert 'Dallas D1' in DISTRICT_OPTIONS and 'Dallas D14' in DISTRICT_OPTIONS
    assert 'Austin D10' in DISTRICT_OPTIONS and 'Austin D11' not in DISTRICT_OPTIONS
    assert 'Houston DA' in DISTRICT_OPTIONS and 'Houston DK' in DISTRICT_OPTIONS
    assert len(DISTRICT_OPTIONS) == 10 + 14 + 10 + 11


def test_normalize_district():
    assert normalize_district('dallas d3') == 'Dallas D3'
    assert normalize_district('Houston District A') == 'Houston DA'
    assert normalize_district('Fort  Worth  District 11') == 'Fort Worth D11'
    assert normalize_district('Dallas D15') is None
    assert normalize_district('') is None


def test_every_district_has_a_community_stakeholders_org(app):
    with app.app_context():
        orgs = {o.organization: o.tag for o in OutreachOrg.query.all()}
    for d in DISTRICT_OPTIONS:
        assert orgs.get(d) == 'Community Stakeholders'


def test_contact_with_district_is_on_that_org_page(app, standard_client):
    res = standard_client.post('/api/contacts', json={
        'first_name': 'Dee', 'last_name': 'Strict', 'organization': 'Acme', 'district': 'dallas d3'})
    cid = res.get_json()['id']
    assert standard_client.get(f'/api/contacts/{cid}').get_json()['district'] == 'Dallas D3'

    page = standard_client.get('/organizations/Dallas%20D3').data.decode()
    assert 'Dee' in page
    # Their company page still has them too.
    assert 'Dee' in standard_client.get('/organizations/Acme').data.decode()
    assert 'Dee' not in standard_client.get('/organizations/Dallas%20D4').data.decode()

    # Changing the district moves them.
    standard_client.put(f'/api/contacts/{cid}', json={'district': 'Dallas D4'})
    assert 'Dee' in standard_client.get('/organizations/Dallas%20D4').data.decode()
    assert 'Dee' not in standard_client.get('/organizations/Dallas%20D3').data.decode()


def test_filter_by_district(app, standard_client):
    standard_client.post('/api/contacts', json={'first_name': 'A', 'district': 'Austin D1'})
    standard_client.post('/api/contacts', json={'first_name': 'B', 'district': 'Houston DB'})
    standard_client.post('/api/contacts', json={'first_name': 'C'})

    def names(d):
        res = standard_client.get('/api/contacts', query_string={'district': d, 'limit': 100})
        return {c['first_name'] for c in res.get_json()['contacts']}

    assert names('Austin D1') == {'A'}
    assert names('Austin D1,Houston DB') == {'A', 'B'}


def test_org_category_filter_includes_district_members(app, standard_client):
    standard_client.post('/api/contacts', json={'first_name': 'Stake', 'district': 'Austin D2'})
    res = standard_client.get('/api/contacts', query_string={'organization': 'Austin D2'})
    assert [c['first_name'] for c in res.get_json()['contacts']] == ['Stake']


def test_import_reads_district_column(app, admin_client):
    csv = ("First Name,Last Name,Email - Work,Company,District\n"
           "Ida,Imp,ida@example.com,Acme,Houston District C\n")
    res = admin_client.post('/api/upload', data={'file': (io.BytesIO(csv.encode()), 'p.csv')},
                            content_type='multipart/form-data')
    assert res.status_code == 200, res.get_json()
    with app.app_context():
        assert Contact.query.filter_by(email='ida@example.com').first().district == 'Houston DC'


def test_contact_can_have_several_districts(app, standard_client):
    res = standard_client.post('/api/contacts', json={
        'first_name': 'Multi', 'district': ['dallas d3', 'Austin District 2', 'Nowhere D9', 'Dallas D3']})
    cid = res.get_json()['id']
    assert standard_client.get(f'/api/contacts/{cid}').get_json()['district'] == 'Dallas D3, Austin D2'

    # On both district pages, found by either filter, counted under both.
    assert 'Multi' in standard_client.get('/organizations/Dallas%20D3').data.decode()
    assert 'Multi' in standard_client.get('/organizations/Austin%20D2').data.decode()
    for d in ('Dallas D3', 'Austin D2'):
        res = standard_client.get('/api/contacts', query_string={'district': d})
        assert [c['first_name'] for c in res.get_json()['contacts']] == ['Multi']
    facets = standard_client.get('/api/contacts/facets').get_json()['districts']
    assert facets == {'Dallas D3': 1, 'Austin D2': 1}

    # Editing can drop one.
    standard_client.put(f'/api/contacts/{cid}', json={'district': ['Austin D2']})
    assert 'Multi' not in standard_client.get('/organizations/Dallas%20D3').data.decode()


def test_district_filter_does_not_match_prefix(app, standard_client):
    standard_client.post('/api/contacts', json={'first_name': 'Eleven', 'district': 'Dallas D11'})
    res = standard_client.get('/api/contacts', query_string={'district': 'Dallas D1'})
    assert res.get_json()['contacts'] == []


def test_add_to_district_org_keeps_other_districts(app, standard_client):
    cid = standard_client.post('/api/contacts', json={'first_name': 'K', 'district': 'Dallas D1'}).get_json()['id']
    standard_client.post('/api/organizations/add-contacts', json={'organization': 'Houston DB', 'contact_ids': [cid]})
    assert standard_client.get(f'/api/contacts/{cid}').get_json()['district'] == 'Dallas D1, Houston DB'


def test_import_reads_several_districts(app, admin_client):
    csv = ("First Name,Last Name,Email - Work,Company,District\n"
           "Ivy,Imp,ivy@example.com,Acme,\"Dallas D2; Fort Worth District 5\"\n")
    admin_client.post('/api/upload', data={'file': (io.BytesIO(csv.encode()), 'p.csv')},
                      content_type='multipart/form-data')
    with app.app_context():
        assert Contact.query.filter_by(email='ivy@example.com').first().district == 'Dallas D2, Fort Worth D5'


def test_renaming_a_district_inside_a_list(app, admin_client, standard_client):
    cid = standard_client.post('/api/contacts', json={'first_name': 'R', 'district': 'Dallas D1, Dallas D2'}).get_json()['id']
    admin_client.put('/api/admin/filter-options/district', json={'old': 'Dallas D1', 'new': 'Dallas D1 North'})
    assert standard_client.get(f'/api/contacts/{cid}').get_json()['district'] == 'Dallas D1 North, Dallas D2'
    admin_client.delete('/api/admin/filter-options/district', json={'value': 'Dallas D2'})
    assert standard_client.get(f'/api/contacts/{cid}').get_json()['district'] == 'Dallas D1 North'


def test_directory_groups_districts_by_city(app, standard_client):
    page = standard_client.get('/community-directory').data.decode()
    heads = [h.split('<')[0].strip() for h in page.split('class="cd-subsection-header">')[1:]]
    assert heads == ['Fort Worth', 'Dallas', 'Austin', 'Houston']
    # Numeric order inside a city: D2 ... D9 before D10.
    dallas = page.split('class="cd-subsection-header">Dallas')[1].split('cd-subsection-header')[0]
    assert dallas.index('>Dallas D2<') < dallas.index('>Dallas D10<')
    assert 'Austin D1<' not in dallas
