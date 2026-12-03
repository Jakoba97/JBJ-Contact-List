"""Editable lists behind the contact filters: tags, counties, districts and
industries.

Each list is the options an admin has saved (FilterOption rows) plus any
value already on a contact, so nothing on a contact is ever missing from
its filter. Renaming or deleting an option also updates every contact that
has it. Tags and counties can hold several comma-separated values in one
field ("Chamber, Clergy"), so those are edited value by value.

Districts are also organizations under Community Stakeholders: adding,
renaming or deleting a district does the same to its organization.
"""
from sqlalchemy import func

from db import db
from districts import DISTRICT_CATEGORY, DISTRICT_OPTIONS
from models import Activity, Contact, FilterOption, OutreachOrg

INDUSTRY_DEFAULTS = [
    'Activist', 'Advertising', 'Aerospace & Defense', 'Agriculture', 'Apparel', 'Architecture',
    'Banking', 'Biotechnology', 'Business Services', 'Chemicals', 'Communications', 'Construction',
    'Consulting', 'Design', 'Education', 'Electronics', 'Energy', 'Engineering', 'Entertainment',
    'Environmental', 'Federal Government', 'Finance', 'Food & Beverage', 'Government', 'Healthcare',
    'Hospitality', 'Insurance', 'Labor', 'Local Government', 'Machinery', 'Manufacturing', 'Media',
    'News', 'Not For Profit', 'Other', 'Public Engagement', 'Real Estate', 'Recreation', 'Religion',
    'Retail', 'Shipping', 'State Government', 'Technology', 'Telecommunications', 'Transportation',
    'Utilities',
]

# kind -> (label, Contact column, holds comma-separated values?, keep saved order?)
KINDS = {
    'tag':      ('Tags',       'tag',      True,  False),
    'county':   ('Counties',   'county',   True,  False),
    'district': ('Districts',  'district', True,  True),
    'industry': ('Industries', 'industry', False, False),
}
DEFAULTS = {'district': DISTRICT_OPTIONS, 'industry': INDUSTRY_DEFAULTS}
_SEEDED = '_seeded'   # marker kind: a default list was loaded once, never again


def split_values(raw):
    return [v.strip() for v in str(raw or '').split(',') if v.strip()]


def seed_defaults():
    """Load the built-in district and industry lists the first time only,
    so an admin's deletions aren't undone on the next restart."""
    done = {v for (v,) in db.session.query(FilterOption.value).filter_by(kind=_SEEDED).all()}
    for kind, values in DEFAULTS.items():
        if kind in done:
            continue
        have = {v.lower() for (v,) in db.session.query(FilterOption.value).filter_by(kind=kind).all()}
        for i, v in enumerate(values):
            if v.lower() not in have:
                db.session.add(FilterOption(kind=kind, value=v, position=i))
        db.session.add(FilterOption(kind=_SEEDED, value=kind, position=0))
    db.session.commit()


def _column(kind):
    return getattr(Contact, KINDS[kind][1])


def _saved(kind):
    return FilterOption.query.filter_by(kind=kind).order_by(FilterOption.position, func.lower(FilterOption.value)).all()


def contact_counts(kind):
    """{value: number of contacts (not in the trash)}, keyed by the value
    as first seen; case differences count as the same value."""
    col = _column(kind)
    rows = db.session.query(col, func.count(Contact.id)).filter(
        Contact.deleted_at.is_(None), col.isnot(None), col != '').group_by(col).all()
    counts, shown = {}, {}
    for raw, n in rows:
        parts = split_values(raw) if KINDS[kind][2] else [raw.strip()]
        for part in set(parts):
            key = part.lower()
            shown.setdefault(key, part)
            counts[key] = counts.get(key, 0) + n
    return {shown[k]: v for k, v in counts.items()}


def values(kind):
    """The option list: saved options first (in order for districts),
    then any other value found on contacts."""
    out, seen = [], set()
    for o in _saved(kind):
        if o.value.lower() not in seen:
            seen.add(o.value.lower())
            out.append(o.value)
    extra = [v for v in contact_counts(kind) if v.lower() not in seen]
    out.extend(sorted(extra, key=str.lower))
    if not KINDS[kind][3]:
        out.sort(key=str.lower)
    return out


def list_with_counts(kind):
    counts = {k.lower(): n for k, n in contact_counts(kind).items()}
    return [{'value': v, 'count': counts.get(v.lower(), 0)} for v in values(kind)]


def district_values():
    """Current districts; falls back to the built-in list outside the app."""
    try:
        return values('district')
    except Exception:
        return list(DISTRICT_OPTIONS)


def _find(kind, value):
    return next((v for v in values(kind) if v.lower() == value.lower()), None)


def _ensure_district_org(name):
    if not OutreachOrg.query.filter(func.lower(OutreachOrg.organization) == name.lower()).first():
        db.session.add(OutreachOrg(tag=DISTRICT_CATEGORY, organization=name))


def add(kind, value):
    value = (value or '').strip()
    if not value:
        raise ValueError('Type a name.')
    if KINDS[kind][2] and ',' in value:
        raise ValueError('Names can’t contain commas.')
    if _find(kind, value):
        raise ValueError(f'“{_find(kind, value)}” already exists.')
    last = db.session.query(func.max(FilterOption.position)).filter_by(kind=kind).scalar()
    db.session.add(FilterOption(kind=kind, value=value, position=(last or 0) + 1))
    if kind == 'district':
        _ensure_district_org(value)
    db.session.commit()
    return value


def _rewrite_contacts(kind, old, new):
    """Replace (new) or remove (new=None) `old` on every contact that has
    it. Returns how many contacts changed."""
    col_name, multi = KINDS[kind][1], KINDS[kind][2]
    col = _column(kind)
    changed = 0
    if multi:
        candidates = Contact.query.filter(col.ilike(f'%{old}%')).all()
        for c in candidates:
            parts = split_values(getattr(c, col_name))
            if not any(p.lower() == old.lower() for p in parts):
                continue
            out = []
            for p in parts:
                p = new if p.lower() == old.lower() else p
                if p and p.lower() not in {x.lower() for x in out}:
                    out.append(p)
            setattr(c, col_name, ', '.join(out) or None)
            changed += 1
    else:
        changed = Contact.query.filter(func.lower(col) == old.lower()).update(
            {col_name: new}, synchronize_session=False)
    return changed


def rename(kind, old, new):
    """Rename an option everywhere. Renaming to a name that already exists
    merges the two."""
    new = (new or '').strip()
    current = _find(kind, old or '')
    if not current:
        raise LookupError('That option no longer exists.')
    if not new:
        raise ValueError('Type a new name.')
    if KINDS[kind][2] and ',' in new:
        raise ValueError('Names can’t contain commas.')
    target = _find(kind, new)
    merged = bool(target) and target.lower() != current.lower()
    new = target if merged else new
    changed = _rewrite_contacts(kind, current, new)
    rows = FilterOption.query.filter(FilterOption.kind == kind, func.lower(FilterOption.value) == current.lower()).all()
    if merged:
        for r in rows:
            db.session.delete(r)
        if not FilterOption.query.filter(FilterOption.kind == kind, func.lower(FilterOption.value) == new.lower()).first():
            db.session.add(FilterOption(kind=kind, value=new, position=0))
    elif rows:
        for r in rows:
            r.value = new
    else:
        db.session.add(FilterOption(kind=kind, value=new, position=0))
    if kind == 'district':
        old_org = OutreachOrg.query.filter(func.lower(OutreachOrg.organization) == current.lower()).first()
        new_org = OutreachOrg.query.filter(func.lower(OutreachOrg.organization) == new.lower()).first()
        if old_org and new_org and old_org is not new_org:
            db.session.delete(old_org)
        elif old_org:
            old_org.organization = new
        else:
            _ensure_district_org(new)
        Activity.query.filter(func.lower(Activity.organization) == current.lower()).update(
            {'organization': new}, synchronize_session=False)
    db.session.commit()
    return {'value': new, 'merged': merged, 'contacts': changed}


def delete(kind, value):
    """Remove an option and take it off every contact that has it."""
    current = _find(kind, value or '')
    if not current:
        raise LookupError('That option no longer exists.')
    changed = _rewrite_contacts(kind, current, None)
    FilterOption.query.filter(FilterOption.kind == kind, func.lower(FilterOption.value) == current.lower()).delete(
        synchronize_session=False)
    if kind == 'district':
        OutreachOrg.query.filter(func.lower(OutreachOrg.organization) == current.lower(),
                                 OutreachOrg.tag == DISTRICT_CATEGORY).delete(synchronize_session=False)
    db.session.commit()
    return {'value': current, 'contacts': changed}
