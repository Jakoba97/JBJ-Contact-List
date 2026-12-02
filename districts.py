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

_BY_KEY = {re.sub(r'\s+', ' ', d.lower()): d for d in DISTRICT_OPTIONS}


def normalize_district(value):
    """Map typed or imported text to its dropdown value, e.g.
    "dallas d3" or "Dallas District 3" -> "Dallas D3". Anything that isn't
    one of the districts comes back as None."""
    if not value:
        return None
    text = re.sub(r'\s+', ' ', str(value).strip().lower())
    text = re.sub(r'\bdistrict\s*', 'd', text)
    return _BY_KEY.get(text)
