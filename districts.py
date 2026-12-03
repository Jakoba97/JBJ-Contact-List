"""City council districts a contact can be assigned to.

Each district is also an organization under the "Community Stakeholders"
category, and a contact with a district shows up on that organization's
page (alongside the people whose company is that organization).
"""
import re

DISTRICT_CATEGORY = 'Community Stakeholders'

DISTRICT_OPTIONS = (
    [f'Fort Worth D{n}' for n in range(2, 12)]          # Fort Worth D2 - D11
    + [f'Dallas D{n}' for n in range(1, 15)]            # Dallas D1 - D14
    + [f'Austin D{n}' for n in range(1, 11)]            # Austin D1 - D10
    + [f'Houston D{ch}' for ch in 'ABCDEFGHIJK']        # Houston DA - DK
)


def _key(value):
    text = re.sub(r'\s+', ' ', str(value).strip().lower())
    return re.sub(r'\bdistrict\s*', 'd', text)


def split_districts(raw):
    """A contact's districts, from the stored "Dallas D3, Dallas D4"."""
    return [p.strip() for p in str(raw or '').split(',') if p.strip()]


def normalize_districts(value, options=None):
    """Clean up one or several districts (a list, or text separated by
    commas or semicolons) into the stored form "Dallas D3, Dallas D4".
    Anything that isn't a known district is dropped; None if none are left."""
    if not value:
        return None
    if options is None:
        from filter_options import district_values   # late import: avoids a cycle
        options = district_values()
    parts = value if isinstance(value, (list, tuple)) else re.split(r'[,;]', str(value))
    out = []
    for part in parts:
        d = normalize_district(part, options)
        if d and d not in out:
            out.append(d)
    return ', '.join(out) or None


def normalize_district(value, options=None):
    """Map typed or imported text to its dropdown value, e.g.
    "dallas d3" or "Dallas District 3" -> "Dallas D3". Anything that isn't
    one of the districts comes back as None. The list is the one admins
    edit (Admin > Filter Options) unless `options` is given."""
    if not value:
        return None
    if options is None:
        from filter_options import district_values   # late import: avoids a cycle
        options = district_values()
    by_key = {_key(d): d for d in options}
    return by_key.get(_key(value))
