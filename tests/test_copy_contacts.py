"""Copying contacts into groups and organizations, and select-all ids."""
from db import db
from models import Contact, Group, OutreachOrg


def _make(app, **kw):
    with app.app_context():
        c = Contact(**kw)
        db.session.add(c)
        db.session.commit()
        return c.id


def test_ids_only_returns_every_matching_id(app, standard_client):
    ids = [_make(app, first_name=f'P{i}', county='Dallas') for i in range(30)]
    _make(app, first_name='Other', county='Tarrant')
    res = standard_client.get('/api/contacts', query_string={'county': 'Dallas', 'ids_only': '1', 'limit': 5})
    assert sorted(res.get_json()['ids']) == sorted(ids)


def test_copy_targets_open_to_staff(app, standard_client):
    body = standard_client.get('/api/copy-targets').get_json()
    assert 'groups' in body and 'organizations' in body and 'Community Stakeholders' in body['org_categories']


def test_add_to_existing_org_sets_company(app, standard_client):
    a = _make(app, first_name='A', organization='Old Co')
    b = _make(app, first_name='B')
    with app.app_context():
        db.session.add(OutreachOrg(tag='Education', organization='Dallas College'))
        db.session.commit()
    res = standard_client.post('/api/organizations/add-contacts',
                               json={'organization': 'dallas college', 'contact_ids': [a, b]})
    assert res.status_code == 200, res.get_json()
    assert res.get_json()['organization'] == 'Dallas College'
    with app.app_context():
        assert {db.session.get(Contact, i).organization for i in (a, b)} == {'Dallas College'}
        assert OutreachOrg.query.filter_by(organization='Dallas College').count() == 1
    assert 'B' in standard_client.get('/organizations/Dallas%20College').data.decode()


def test_new_org_needs_category_and_is_created(app, standard_client):
    a = _make(app, first_name='A')
    res = standard_client.post('/api/organizations/add-contacts', json={'organization': 'Brand New', 'contact_ids': [a]})
    assert res.status_code == 400
    res = standard_client.post('/api/organizations/add-contacts',
                               json={'organization': 'Brand New', 'category': 'Clergy', 'contact_ids': [a]})
    assert res.status_code == 200 and res.get_json()['organization_created'] is True
    with app.app_context():
        assert OutreachOrg.query.filter_by(organization='Brand New').one().tag == 'Clergy'


def test_district_org_sets_district_and_keeps_company(app, standard_client):
    a = _make(app, first_name='A', organization='Acme')
    res = standard_client.post('/api/organizations/add-contacts', json={'organization': 'Austin D4', 'contact_ids': [a]})
    assert res.status_code == 200 and res.get_json()['field'] == 'district'
    with app.app_context():
        c = db.session.get(Contact, a)
        assert (c.organization, c.district) == ('Acme', 'Austin D4')


def test_add_to_org_validates_input(app, standard_client):
    assert standard_client.post('/api/organizations/add-contacts', json={'contact_ids': [1]}).status_code == 400
    assert standard_client.post('/api/organizations/add-contacts', json={'organization': 'X', 'contact_ids': []}).status_code == 400


def test_group_page_has_copy_button_with_members(app, standard_client):
    a = _make(app, first_name='Amy', last_name='Lee', organization='Org <One>')
    with app.app_context():
        g = Group(name='Board', contact_ids=[a])
        db.session.add(g)
        db.session.commit()
        gid = g.id
    page = standard_client.get(f'/groups/{gid}').data.decode()
    assert 'id="gdCopyBtn"' in page and '/static/js/copy-contacts.js' in page
    assert '"Amy Lee"' in page
    assert 'Org <One>' not in page.split('copy-contacts.js')[1].split('</script>')[1]  # escaped in the JSON


def test_contacts_page_has_selection_controls(app, standard_client):
    page = standard_client.get('/').data.decode()
    assert 'id="addToOrgBtn"' in page and 'id="selectAllMatchingBtn"' in page
