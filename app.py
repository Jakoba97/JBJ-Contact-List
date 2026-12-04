# =============================================================================
# Author: Kadin Lee-Smith
# Contact & Relationship Management Platform
# Full-stack Flask/PostgreSQL web application — designed, built, and deployed
# by Kadin Lee-Smith. All core logic, routing, data models, and UI written
# by Kadin Lee-Smith during a management internship (2025–2026).
# =============================================================================
import os                       # lets the app read environment variables (like API keys) from your .env file
import io                       # handles data in memory, like reading/writing files without saving them to disk first
import csv                      # lets the app read and write CSV spreadsheet files (like contact exports)
import hashlib                  # makes short fixed IDs from text (used for Archived Constant Contact group IDs)
import threading                # allows multiple tasks to run at the same time in the background
import uuid as uuid_mod         # generates unique random IDs (like "a3f9b2c1-...") for database records
from urllib.parse import unquote  # turns "%20" back into spaces in organization names taken from the URL
from datetime import date, datetime, timedelta  # tools for working with dates and times (today's date, adding 7 days, etc.)
from dotenv import load_dotenv  # reads your .env file so the app can see your API keys and secrets
from flask import Flask, request, jsonify, send_file, render_template, redirect, url_for, abort, session  # Flask is the web framework powering this site; these are its main tools for handling web requests
from flask_login import LoginManager, login_user, logout_user, login_required, current_user  # handles user login sessions (who is logged in, logging in/out, protecting pages that require a login)
from flask_limiter import Limiter                # rate-limiting tool that blocks someone making too many requests too fast (e.g. brute-force login attempts)
from flask_limiter.util import get_remote_address  # helper that identifies a visitor by their IP address so rate limiting knows who to track
from config import Config       # imports your app's settings (database URL, secret key, etc.) from config.py
from db import db               # your database connection - all contacts, users, emails, etc. are stored and retrieved through this
from districts import DISTRICT_CATEGORY, group_by_city, normalize_district, normalize_districts, split_districts
import filter_options
from models import Contact, OutreachOrg, Activity, User, AuditLog, CaseStudy, Task, Group, LoginEvent, ContactFavorite, ContactNote  # imports every database table - each word is one type of record the app can store
from schemas import ContactSchema  # defines rules for formatting contact data when sending it to the browser as JSON
from utils import (              # imports helper functions from utils.py for handling file uploads and data cleanup
    read_uploaded_file, clean_dataframe, clean_outreach_orgs,  # read an uploaded file, clean its data, and clean org import data
    looks_like_contacts_sheet, looks_like_orgs_sheet,          # detect whether an uploaded spreadsheet contains contacts or organizations
)
from sqlalchemy import or_, and_, func, false  # database query helpers: or_=match A or B, and_=match A and B, func=run DB functions like COUNT()

load_dotenv()  # actually reads the .env file right now - without this call, API keys stay invisible to the app

# Error monitoring is opt-in: only initializes if SENTRY_DSN is set, so the
# app runs exactly as before for local dev or anyone who hasn't created a
# Sentry account. Without this, the only way to learn about a production
# error is a user reporting it.
_sentry_dsn = os.environ.get('SENTRY_DSN')  # checks if you have a Sentry error-monitoring account key saved in .env
if _sentry_dsn:                              # only runs the block below if that key was found - skipped entirely otherwise
    import sentry_sdk                        # loads Sentry, a service that records and emails you about app crashes
    from sentry_sdk.integrations.flask import FlaskIntegration  # connects Sentry to Flask so it automatically catches web request errors
    sentry_sdk.init(
        dsn=_sentry_dsn,                     # your Sentry project address - tells the library where to send error reports
        integrations=[FlaskIntegration()],   # enables the Flask-specific error catching plugin
        traces_sample_rate=0.0,              # turns off performance tracking (we only want error alerts, not speed data)
        send_default_pii=False,              # tells Sentry NOT to include personal info (names, emails) in error reports - for privacy
    )

login_manager = LoginManager()      # creates the login system object that keeps track of who is currently logged in
login_manager.login_view = 'login'  # if someone visits a protected page while logged out, send them to the login page

# In-memory storage -- fine for brute-force protection on a single login
# form, but each gunicorn worker process counts independently (no shared
# Redis), so the effective limit across the whole fleet is up to
# (per-worker limit x worker count), not a hard global ceiling. Good
# enough to stop naive password guessing; revisit with a shared store
# (e.g. Redis) if that gap ever matters.
limiter = Limiter(key_func=get_remote_address, default_limits=[])  # sets up rate limiting - uses the visitor's IP address to track them; default_limits=[] means limits are set individually per route, not globally


# --- Query helpers — written by Kadin Lee-Smith ---
def parse_multi_param(name):
    """Several filters (county, tag, org_tag) are multi-select -- the
    frontend sends the chosen values as a single comma-joined query param
    (e.g. county=Dallas,Tarrant or tag=Chamber,Clergy)."""
    raw = request.args.get(name, type=str)  # reads the URL parameter by name (e.g. ?tag=Chamber,Clergy)
    if not raw:          # if nothing was passed, return an empty list (no filter applied)
        return []
    return [v.strip() for v in raw.split(',') if v.strip()]  # splits "Dallas,Tarrant" into ["Dallas", "Tarrant"], trimming spaces


def org_members_clause(names_lower):
    """Contacts that belong to any of these organizations (lowercased names):
    their company is the organization, or their council district is (each
    district is an organization under Community Stakeholders)."""
    return or_(func.lower(Contact.organization).in_(names_lower),
               list_contains_clause(Contact.district, names_lower))


def list_contains_clause(column, values):
    """Matches when any of `values` is one of the comma-separated entries
    in `column` ("Dallas D3, Dallas D4"), ignoring case."""
    clauses = []
    for v in values:
        clauses += [column.ilike(v), column.ilike(f'{v}, %'), column.ilike(f'%, {v}'), column.ilike(f'%, {v}, %')]
    return or_(*clauses) if clauses else false()


def _seed_district_orgs():
    """Make sure every council district has its organization under
    Community Stakeholders (matched by name, so renamed/moved ones aren't
    duplicated)."""
    existing = {(o or '').lower() for (o,) in db.session.query(OutreachOrg.organization).all()}
    added = False
    for name in filter_options.district_values():
        if name.lower() not in existing:
            db.session.add(OutreachOrg(tag=DISTRICT_CATEGORY, organization=name))
            added = True
    if added:
        db.session.commit()


def split_tag_values(tag):
    """Split a stored Contact.tag ("Chamber, Clergy") into its individual values."""
    return [v.strip() for v in str(tag or '').split(',') if v.strip()]


def split_multi(value):
    """Normalizes a tag/org_tag/county value that may arrive as a list, a
    comma-joined string, or a single plain string (e.g. from a JSON body)
    into a list."""
    if not value:                              # if the value is empty/None, return an empty list
        return []
    if isinstance(value, (list, tuple)):       # if it's already a list or tuple, clean each item and return it
        return [str(v).strip() for v in value if v and str(v).strip()]
    return [v.strip() for v in str(value).split(',') if v.strip()]  # otherwise treat it as a comma-separated string and split it


def county_filter_clause(counties):
    """Matches if ANY selected county appears as one of the comma-separated
    entries in Contact.county, not just an exact whole-field match --
    e.g. selecting "Dallas" should also match a contact filed under
    "Dallas, Tarrant"."""
    if not counties:     # if no counties were selected, return None (meaning no county filter)
        return None
    clauses = []         # start with an empty list to collect each county's filter rule
    for c in counties:   # loop through each selected county name
        clauses.append(or_(                           # add a rule: match this county appearing anywhere in the field
            Contact.county.ilike(c),                  # exact match: the whole field is just this county
            Contact.county.ilike(f"{c}, %"),           # starts with this county: "Dallas, Tarrant"
            Contact.county.ilike(f"%, {c}"),           # ends with this county: "Tarrant, Dallas"
            Contact.county.ilike(f"%, {c}, %"),        # middle of a list: "Collin, Dallas, Tarrant"
        ))
    return or_(*clauses)  # return a rule that matches if ANY of the county clauses above is true


def contact_incomplete_clause():
    """A contact counts as incomplete when there's no way to reach them --
    no email AND no phone of either kind. Mirrors the "Incomplete"/
    "Complete" flag shown on the contact detail panel (see `incomplete` in
    showContactDetail() in app.js), so the dashboard stat and the per-
    contact flag never disagree. Contact.data_complete is unused here --
    nothing in the UI ever sets it, so it was permanently 0%."""
    no_email = or_(Contact.email.is_(None), Contact.email == '')  # true when the email field is blank or missing
    no_phone = and_(                                               # true when BOTH phone fields are also blank
        or_(Contact.phone_office.is_(None), Contact.phone_office == ''),   # office phone is blank
        or_(Contact.phone_cell.is_(None), Contact.phone_cell == ''),       # cell phone is blank
    )
    return and_(no_email, no_phone)  # a contact is "incomplete" only when email AND all phones are missing


def filtered_contacts_query(q=None, tag=None, county=None, contact_id=None, group_id=None, org_tag=None, organization=None, industry=None, followup=None, favorites_only=False, incomplete_only=False, show_deleted=False, district=None):
    """Shared filter logic for /api/contacts and the export endpoints, so
    exports always match what's currently shown on screen.

    `tag` filters Contact.tag (People view categories). `org_tag` filters by
    organizations whose OutreachOrg.tag matches (Organizations view categories)
    -- the two category sets use different names for the same kind of group,
    so org_tag is resolved to organization names first rather than treated as
    a Contact.tag value.

    `followup` is 'never' (no Activity at all) or a number of days as a
    string ('30'/'60'/'90') meaning "no Activity logged in that many days,
    including never" -- a contact with no activity at all always counts as
    overdue, regardless of the threshold.
    """
    query = Contact.query                                      # start with all contacts in the database
    if show_deleted:                                           # if showing the trash/archive view...
        query = query.filter(Contact.deleted_at.isnot(None))  # only show contacts that have been soft-deleted
    else:
        query = query.filter(Contact.deleted_at.is_(None))    # normal view: only show contacts that are NOT deleted
    if contact_id:                                             # if a specific contact ID was requested...
        query = query.filter(Contact.id == contact_id)        # filter down to just that one contact
    if group_id:                                               # if scoped to a Group's membership...
        group = Group.query.get(group_id)                     # look up the group
        member_ids = (group.contact_ids or []) if group else []  # its list of member contact IDs (empty if the group doesn't exist)
        if not member_ids:                                     # no members (or no such group) -- return zero results
            return query.filter(False)
        query = query.filter(Contact.id.in_(member_ids))      # only keep contacts that are members of this group
    if q:                                                      # if there is a search term typed in the search box...
        like = f"%{q}%"                                        # wrap the search term with % wildcards (matches anywhere in the field)
        full_name = func.coalesce(Contact.first_name, '') + ' ' + func.coalesce(Contact.last_name, '')  # combine first and last name into one searchable field
        query = query.filter(or_(                              # match any contact where the search term appears in any of these fields:
            full_name.ilike(like),                             # full name (first + last)
            Contact.organization.ilike(like),                  # organization name
            Contact.title.ilike(like),                         # job title
            Contact.email.ilike(like),                         # email address
            Contact.county.ilike(like),                        # county
        ))
    if tag:                                                    # if a People category filter (tag) is selected...
        tags = split_multi(tag)                                # split it into a list (e.g. "Chamber,Clergy" → ["Chamber","Clergy"])
        if tags:
            # Imported tags can hold several values in one field ("Chamber, Clergy").
            # Match a contact when any of its comma-separated values is selected.
            wanted = {t.lower() for t in tags}
            stored = [t for (t,) in db.session.query(Contact.tag).distinct().all() if t]
            matching = [t for t in stored if wanted & {v.lower() for v in split_tag_values(t)}]
            query = query.filter(Contact.tag.in_(matching) if matching else false())
    if org_tag:                                                # if an Organizations category filter is selected...
        org_tags = split_multi(org_tag)                        # split the org tags into a list
        org_names = [o[0].lower() for o in db.session.query(OutreachOrg.organization).filter(OutreachOrg.tag.in_(org_tags)).all() if o[0]]  # look up which organization names belong to those org tags
        if not org_names:                                      # if no organizations match those tags, return zero results
            return query.filter(False)
        query = query.filter(org_members_clause(org_names))   # only keep contacts in one of those organizations (by company or district)
    if organization:                                           # if one or more specific organization names are selected...
        orgs = [o.lower() for o in split_multi(organization)]  # split into a list and lowercase for case-insensitive matching
        if orgs:
            query = query.filter(org_members_clause(orgs))    # only keep contacts in one of those organizations (by company or district)
    if district:                                               # if one or more council districts are selected...
        districts = split_multi(district)
        if districts:
            query = query.filter(list_contains_clause(Contact.district, districts))  # a contact can be in several
    if industry:                                               # if one or more industries are selected...
        industries = split_multi(industry)                     # split into a list
        if industries:
            query = query.filter(Contact.industry.in_(industries))  # only keep contacts in one of those industries
    if county:                                                 # if a county filter is selected...
        counties = split_multi(county)                         # split into a list of county names
        clause = county_filter_clause(counties)                # build the flexible county matching rule (handles "Dallas, Tarrant" combos)
        if clause is not None:
            query = query.filter(clause)                       # apply the county filter
    if followup:                                               # if a follow-up filter is selected (e.g. "No contact in 30 days")...
        last_contacted = (
            db.session.query(Activity.contact_id, func.max(Activity.contacted_on).label('last_contacted'))
            .group_by(Activity.contact_id)                     # for each contact, find the date of their most recent activity log entry
            .subquery()                                        # treat this as a mini sub-table we can join against
        )
        query = query.outerjoin(last_contacted, last_contacted.c.contact_id == Contact.id)  # attach the last-contacted date to each contact row
        if followup == 'never':                                # "never contacted" filter: only contacts with no activity at all
            query = query.filter(last_contacted.c.last_contacted.is_(None))
        else:
            try:
                cutoff = date.today() - timedelta(days=int(followup))  # calculate the cutoff date (e.g. today minus 30 days)
            except (TypeError, ValueError):
                cutoff = None                                  # if the followup value isn't a valid number, skip the filter
            if cutoff is not None:
                query = query.filter(or_(
                    last_contacted.c.last_contacted.is_(None),         # include contacts with no activity at all
                    last_contacted.c.last_contacted < cutoff,          # include contacts not contacted since before the cutoff date
                ))
    if favorites_only:                                         # if the Favorites filter is on...
        favorited_ids = db.session.query(ContactFavorite.contact_id).filter(ContactFavorite.user_id == current_user.id)  # contacts the CURRENT user personally starred
        query = query.filter(Contact.id.in_(favorited_ids))    # only return those -- other users' favorites don't show up here
    if incomplete_only:                                        # if the Incomplete filter is on...
        query = query.filter(contact_incomplete_clause())      # only return contacts with no email and no phone
    return query                                               # return the final filtered query (caller will call .all() or .count() on it)


def favorited_contact_ids(contact_ids):
    """Which of `contact_ids` the CURRENT user has personally starred --
    favorites are per-user, so this never looks at other users' stars."""
    if not contact_ids:
        return set()
    rows = (
        db.session.query(ContactFavorite.contact_id)
        .filter(ContactFavorite.user_id == current_user.id, ContactFavorite.contact_id.in_(contact_ids))
        .all()
    )
    return {cid for (cid,) in rows}


def log_audit(action, entity_type, entity_id=None, entity_label=None, details=None):
    """Records who did what, for the admin-only Audit Log page. Commits on
    its own -- callers should already have committed the actual change, so
    a failure here never rolls back the change it's describing."""
    entry = AuditLog(                                                               # create a new audit log record
        user_id=current_user.id if current_user.is_authenticated else None,        # the ID of the logged-in user (or None if system did it)
        actor_name=current_user.display_name if current_user.is_authenticated else 'System',  # the display name shown in the audit log
        action=action,          # the action code, e.g. "contact_updated"
        entity_type=entity_type,  # what kind of thing was acted on, e.g. "contact"
        entity_id=entity_id,    # the database ID of the specific record that was changed
        entity_label=entity_label,  # a human-readable name for the record, e.g. "Jane Doe"
        details=details,        # a dictionary with extra info (old/new values for edits, counts for imports, etc.)
    )
    db.session.add(entry)   # queue the audit log record to be saved
    db.session.commit()     # actually save it to the database right now


ACTION_LABELS = {                                              # maps internal action codes to friendly labels shown in the audit log UI
    'contact_created': 'Added contact',
    'contact_updated': 'Edited contact',
    'contact_deleted': 'Deleted contact',
    'organization_created': 'Added organization',
    'group_created': 'Created campaign',
    'group_updated': 'Edited campaign',
    'group_deleted': 'Deleted campaign',
    'spreadsheet_sync': 'Synced spreadsheet',
    'user_created': 'Created user login',
    'user_updated': 'Edited user login',
    'password_reset': 'Reset password for',
    'case_study_created': 'Added case study',
    'case_study_updated': 'Edited case study',
    'case_study_deleted': 'Deleted case study',
    'case_study_uploaded': 'Uploaded case study file(s)',
}


def format_audit_details(action, details):
    """Turns an AuditLog row's raw `details` JSON into a one-line, readable
    summary for the audit log page -- the shape of `details` differs per
    action (a field-diff for edits, import counts for a sync, etc)."""
    d = details or {}                                          # if details is None, treat it as an empty dictionary
    if action == 'contact_updated':                            # for edits, list every changed field with old → new values
        parts = []
        for field, change in d.items():                        # loop through each changed field
            parts.append(f"{field}: \"{change.get('old') or ''}\" → \"{change.get('new') or ''}\"")  # format as: fieldname: "old" → "new"
        return '; '.join(parts)                                # join all changed fields into one line separated by semicolons
    if action == 'spreadsheet_sync':                           # for spreadsheet imports, show counts of what changed
        c = d.get('contacts', {})                              # get the contacts section of the import summary
        o = d.get('organizations', {})                         # get the organizations section
        return (
            f"Contacts: {c.get('inserted', 0)} new, {c.get('updated', 0)} updated · "
            f"Organizations: {o.get('inserted', 0)} new, {o.get('updated', 0)} updated"
        )
    if action == 'user_created':                               # for new user accounts, show what access level they got
        return 'Admin access' if d.get('is_admin') else 'Standard access'
    if action == 'case_study_uploaded':                        # for case study uploads, show how many files and their names
        titles = d.get('titles') or []
        return f"{d.get('count', len(titles))} file(s): {', '.join(titles[:5])}{'...' if len(titles) > 5 else ''}"  # cap at first 5 titles to keep it readable
    return ''                                                  # for any other action type with no special formatting, return blank


def format_audit_summary(entry):
    """Builds the one-line "what happened" summary shown per row on the
    Audit Log page, e.g. 'Edited contact Jane Doe -- title: "" -> "Mayor"'."""
    action_label = ACTION_LABELS.get(entry.action, entry.action)              # look up the friendly label (e.g. "Edited contact"), falling back to the raw code
    line = f"{action_label} {entry.entity_label}" if entry.entity_label else action_label  # combine label + name, e.g. "Edited contact Jane Doe"
    detail = format_audit_details(entry.action, entry.details)                # get the detail string (old→new values, counts, etc.)
    return f"{line} - {detail}" if detail else line                           # combine into one line, or return just the label if no detail


# --- Startup bootstrap — Kadin Lee-Smith ---
def _bootstrap_admin_user():
    """Create one admin account from env vars if no user exists yet.

    Render's Shell tab (the obvious way to run create_user.py against the
    production database) needs a paid plan. This lets the very first
    account get created from env vars set in Render's free Environment
    tab instead. Only fires while the users table is empty, so it can't
    be replayed later to reset someone's password.
    """
    if User.query.count() > 0:  # if ANY users already exist in the database, skip this entirely (don't overwrite existing accounts)
        return
    username = os.environ.get('BOOTSTRAP_ADMIN_USERNAME')  # read the desired admin username from .env
    password = os.environ.get('BOOTSTRAP_ADMIN_PASSWORD')  # read the desired admin password from .env
    if not username or not password:  # if either is missing, abort - we can't create an account without both
        return
    display_name = os.environ.get('BOOTSTRAP_ADMIN_DISPLAY_NAME', username)  # read a display name from .env, defaulting to the username if not set
    user = User(username=username, display_name=display_name, is_admin=True)  # create the admin User object
    user.set_password(password)   # hash the password securely before storing it (never stored as plain text)
    db.session.add(user)          # queue the new user record to be saved
    db.session.commit()           # save the new admin account to the database


_CIVIC_ORGS = [
    # (tag, name, description)
    ("Dallas Civic", "Dallas Friday Group", "Public membership and programs featuring business, political and civic leaders."),
    ("Dallas Civic", "Dallas Regional Chamber", "Membership organization with public events, policy programs and networking opportunities."),
    ("Dallas Civic", "North Dallas Chamber of Commerce", "Open membership and public-facing business and policy events."),
    ("Dallas Civic", "League of Women Voters of Dallas", "Open membership, voter education, public forums and volunteer opportunities."),
    ("Dallas Civic", "Greater Dallas Planning Council", "Public membership and programs concerning planning, development, transportation and housing."),
    ("Dallas Civic", "World Affairs Council of Dallas/Fort Worth", "Public membership, speaker programs and community events."),
    ("Dallas Civic", "Dallas Bar Association", "Primarily attorney membership, but provides public programs, legal education and community service."),
    ("Dallas Civic", "Rotary Club of Dallas", "Membership-based civic service organization with meetings, speakers and volunteer activities."),
    ("Dallas Civic", "Dallas County Young Democrats", "Open political participation, meetings and community events."),
    ("Dallas Civic", "Dallas County Republican Party Clubs", "Open political meetings, volunteer opportunities and public events."),
    ("Civil Rights & Advocacy", "NAACP Dallas Branch", "Public membership, meetings, advocacy campaigns and community programs."),
    ("Civil Rights & Advocacy", "Dallas–Fort Worth Urban League", "Public programs centered on economic opportunity, education, employment and civil rights."),
    ("Civil Rights & Advocacy", "DFW Urban League Young Professionals", "Open to young professionals interested in civic engagement, service and leadership."),
    ("Civil Rights & Advocacy", "LULAC Dallas-area councils", "Public membership and advocacy involving civil rights, education and economic opportunity."),
    ("Civil Rights & Advocacy", "Texas Organizing Project", "Open grassroots organizing, public meetings and issue campaigns."),
    ("Civil Rights & Advocacy", "Faith in Texas", "Public community organizing through congregations and neighborhood partnerships."),
    ("Civil Rights & Advocacy", "AARP Texas", "Public programs, advocacy initiatives and volunteer opportunities."),
    ("Civil Rights & Advocacy", "Dallas LGBT Chamber of Commerce", "Open membership, networking, business advocacy and public events."),
    ("Civil Rights & Advocacy", "Dallas Southern Pride", "Public cultural, community and advocacy events."),
    ("Civil Rights & Advocacy", "Human Rights Initiative of North Texas", "Public education, volunteer and advocacy opportunities."),
    ("Civil Rights & Advocacy", "The Senior Source", "Public programs, volunteer opportunities and advocacy for older adults."),
    ("Business Chambers", "Dallas Black Chamber of Commerce", "Public membership, business programs, advocacy and community events."),
    ("Business Chambers", "Greater Dallas Hispanic Chamber of Commerce", "Public membership, business development, procurement and community events."),
    ("Business Chambers", "Greater Dallas Asian American Chamber of Commerce", "Public membership, networking and business-development programs."),
    ("Business Chambers", "Regional Hispanic Contractors Association", "Public membership, contractor education, procurement events and workforce programs."),
    ("Business Chambers", "Oak Cliff Chamber of Commerce", "Public membership, committee meetings and economic-development events."),
    ("Business Chambers", "Greater East Dallas Chamber of Commerce", "Public membership and community-business events."),
    ("Business Chambers", "Greater Southwest Black Chamber of Commerce", "Public business advocacy and community programming."),
    ("Business Chambers", "Southeast Dallas Hispanic Chamber of Commerce", "Public membership and community-business programming."),
    ("Business Chambers", "American Indian Chamber of Commerce of Texas", "Public membership, business development and advocacy."),
    ("Business Chambers", "Greater Dallas Korean American Chamber of Commerce", "Public business and cultural events."),
    ("Business Chambers", "Greater Dallas Taiwanese Chamber of Commerce", "Public-facing business and community programs."),
    ("Business Chambers", "Greater Dallas Vietnamese American Chamber of Commerce", "Public membership and business programs."),
    ("Development & Transportation", "The Real Estate Council", "Public membership and ticketed events addressing development, housing and public policy."),
    ("Development & Transportation", "Downtown Dallas, Inc.", "Public events, community meetings, volunteer activities and downtown programs."),
    ("Development & Transportation", "Better Block Foundation", "Public workshops and neighborhood placemaking projects."),
    ("Development & Transportation", "Preservation Dallas", "Open membership, tours, advocacy and educational programs."),
    ("Development & Transportation", "The Loop Dallas", "Public events and community engagement around trails and mobility."),
    ("Development & Transportation", "Deep Ellum Foundation", "Public neighborhood, cultural and business events."),
    ("Development & Transportation", "Uptown Dallas, Inc.", "Public events and neighborhood programming."),
    ("Development & Transportation", "Oak Lawn Committee", "Public-facing land-use and development discussions; meeting participation may have specific rules."),
    ("Development & Transportation", "Cedars Neighborhood Association", "Community meetings and neighborhood events."),
    ("Development & Transportation", "Oak Cliff Gateway", "Community and development engagement in North Oak Cliff."),
    ("Development & Transportation", "Dallas Neighborhood Coalition", "Neighborhood advocacy and public civic participation."),
    ("Development & Transportation", "Housing Forward", "Public education, volunteer engagement and regional housing initiatives."),
    ("Development & Transportation", "Dallas Area Habitat for Humanity", "Public volunteering, housing advocacy and neighborhood programs."),
    ("Development & Transportation", "Fair Park First", "Public meetings, programs and community engagement involving Fair Park."),
    ("Nonprofit & Community", "United Way of Metropolitan Dallas", "Public volunteer opportunities, community programs and ticketed events."),
    ("Nonprofit & Community", "Communities Foundation of Texas", "Public programs, nonprofit events and North Texas Giving Day participation."),
    ("Nonprofit & Community", "The Dallas Foundation", "Community programs and public nonprofit initiatives."),
    ("Nonprofit & Community", "Social Venture Partners Dallas", "Membership, volunteer consulting and nonprofit engagement."),
    ("Nonprofit & Community", "Commit Partnership", "Public education advocacy and community programming."),
    ("Nonprofit & Community", "Child Poverty Action Lab", "Public policy research and community-engagement opportunities."),
    ("Nonprofit & Community", "United to Learn", "Open volunteer opportunities supporting Dallas ISD schools."),
    ("Nonprofit & Community", "VolunteerNow", "Public access to volunteer opportunities throughout North Texas."),
    ("Nonprofit & Community", "North Texas Food Bank", "Public volunteering, community events and advocacy."),
    ("Nonprofit & Community", "CitySquare", "Public volunteering and community programs addressing poverty and housing."),
    ("Women's & Cultural", "Junior League of Dallas", "Application-based but publicly open membership, volunteering and community events."),
    ("Women's & Cultural", "Texas Women's Foundation", "Public events, advocacy programs and community participation."),
    ("Women's & Cultural", "Dallas Alumnae Chapter of Delta Sigma Theta", "Membership limited to sorority members, but many community programs are public."),
    ("Women's & Cultural", "Dallas Council of the National Pan-Hellenic Council", "Public community events involving Dallas' historically Black fraternities and sororities."),
    ("Women's & Cultural", "Dallas Mexican American Historical League", "Open membership, public meetings and cultural programs."),
    ("Women's & Cultural", "Anita N. Martinez Ballet Folklorico", "Public cultural programs and community events."),
    ("Women's & Cultural", "Latino Cultural Center", "Public cultural events, exhibitions and community programs."),
    ("Women's & Cultural", "African American Museum of Dallas", "Public events, lectures and cultural programming."),
]


def _seed_civic_orgs():
    """Seed Dallas civic/community organizations into OutreachOrg if not already present."""
    existing = {(o.tag, o.organization) for o in OutreachOrg.query.filter(
        OutreachOrg.tag.in_([
            "Dallas Civic", "Civil Rights & Advocacy", "Business Chambers",
            "Development & Transportation", "Nonprofit & Community", "Women's & Cultural",
        ])
    ).all()}
    added = 0
    for tag, name, desc in _CIVIC_ORGS:
        if (tag, name) not in existing:
            db.session.add(OutreachOrg(tag=tag, organization=name, notes=desc))
            added += 1
    if added:
        db.session.commit()


# --- Demo data seeder — written by Kadin Lee-Smith ---
def _seed_demo_contacts():
    """Auto-seed realistic fake contacts on first boot when the DB is empty.
    Covers every filter (tag, county, organization, status, pipeline stage)
    so interviewers can test the full UI without any real company data."""
    if Contact.query.count() > 0:
        return  # already seeded, do nothing

    import random
    from datetime import date as _date, timedelta as _td

    rng = random.Random(42)  # fixed seed so data is consistent across redeploys

    PEOPLE = [
        ("James","Washington"),("Maria","Gonzalez"),("David","Thompson"),("Linda","Patel"),
        ("Robert","Kim"),("Patricia","Johnson"),("Michael","Davis"),("Barbara","Martinez"),
        ("William","Anderson"),("Susan","Taylor"),("Richard","Moore"),("Jessica","Jackson"),
        ("Joseph","Harris"),("Sarah","White"),("Thomas","Robinson"),("Karen","Clark"),
        ("Charles","Lewis"),("Lisa","Walker"),("Christopher","Hall"),("Nancy","Young"),
        ("Daniel","Allen"),("Matthew","Scott"),("Anthony","Green"),("Mark","Baker"),
        ("Donald","Adams"),("Steven","Nelson"),("Paul","Hill"),("Andrew","Rivera"),
        ("Kenneth","Campbell"),("George","Mitchell"),("Joshua","Carter"),("Kevin","Roberts"),
        ("Brian","Turner"),("Edward","Phillips"),("Ronald","Evans"),("Timothy","Torres"),
        ("Jason","Parker"),("Jeffrey","Collins"),("Ryan","Edwards"),("Jacob","Stewart"),
        ("Gary","Flores"),("Nicholas","Morris"),("Eric","Nguyen"),("Jonathan","Murphy"),
        ("Stephen","Rivera"),("Larry","Cook"),("Justin","Rogers"),("Scott","Morgan"),
        ("Brandon","Peterson"),("Benjamin","Cooper"),("Angela","Reed"),("Melissa","Bailey"),
        ("Stephanie","Bell"),("Rebecca","Kelly"),("Sharon","Howard"),("Laura","Ward"),
        ("Cynthia","Cox"),("Kathleen","Diaz"),("Amy","Richardson"),("Shirley","Wood"),
    ]

    ORGS = [
        ("City of Dallas","City Council","Local Government"),
        ("Dallas County","County Official","Local Government"),
        ("Dallas ISD","Education Leader","Education"),
        ("North Texas Council of Governments","Regional Official","Local Government"),
        ("Dallas Area Rapid Transit","Transportation","Transportation"),
        ("Greater Dallas Chamber","Business Leader","Business Services"),
        ("Dallas Black Chamber of Commerce","Business Leader","Business Services"),
        ("United Way of Metropolitan Dallas","Nonprofit Leader","Not For Profit"),
        ("Communities Foundation of Texas","Nonprofit Leader","Not For Profit"),
        ("North Texas Food Bank","Nonprofit Leader","Not For Profit"),
        ("Parkland Health","Healthcare","Healthcare"),
        ("UT Southwestern Medical Center","Healthcare","Healthcare"),
        ("Southern Methodist University","Education Leader","Education"),
        ("University of Texas at Dallas","Education Leader","Education"),
        ("Texas Department of Transportation","State Legislator","State Government"),
        ("Texas Education Agency","State Legislator","State Government"),
        ("Office of the Governor","State Legislator","State Government"),
        ("Dallas Housing Authority","City Council","Local Government"),
        ("DART Police","City Council","Local Government"),
        ("Dallas Water Utilities","City Council","Local Government"),
    ]

    TITLES = [
        "Executive Director","Chief of Staff","Deputy Director","Policy Advisor",
        "Communications Director","Government Affairs Manager","Senior Advisor",
        "Director of Community Engagement","Deputy Chief of Staff","Program Manager",
        "Legislative Liaison","Public Affairs Coordinator","Chief Operating Officer",
        "Director of External Affairs","Senior Policy Analyst","Vice President",
        "Community Relations Manager","Director of Development","Chief Executive Officer",
        "Assistant Director","Senior Manager","Director of Operations",
        "Board Member","Commissioner","Council Member","Deputy Commissioner",
    ]

    COUNTIES = ["Dallas","Tarrant","Collin","Denton","Rockwall","Ellis","Kaufman"]
    STAGES   = ["lead","qualified","proposal","closed_won","closed_lost",None]
    CHANNELS = ["phone","email","in-person","event"]
    NOTES_POOL = [
        "Met at Chamber luncheon. Very receptive to partnership discussions.",
        "Called re: infrastructure bill. Wants briefing before committee vote.",
        "Introduced at gala. Scheduled follow-up coffee for next month.",
        "Key contact for procurement opportunities in the district.",
        "Attended town hall. Expressed interest in community programs.",
        "Connected via mutual referral. Strong advocate for housing policy.",
        "Follow up after legislative session ends.",
        "Prefers email communication. Responds within 24 hours.",
    ]
    ACTIVITY_POOL = [
        "Called to discuss upcoming budget session. Will follow up next week.",
        "Met at Chamber event. Expressed interest in partnership opportunities.",
        "Sent briefing on infrastructure priorities. Awaiting response.",
        "Coffee meeting downtown. Discussed community engagement strategy.",
        "Attended town hall. Connected during Q&A session.",
        "Email exchange regarding upcoming legislative session priorities.",
        "Introduced at nonprofit gala. Exchanged cards, scheduling follow-up.",
        "Phone call re: procurement opportunities. Very receptive.",
        "Attended city council meeting. Brief conversation after adjournment.",
        "Sent proposal overview. Requested 30-minute call to review.",
        "Zoom briefing on regional transit expansion. Very engaged.",
        "Left voicemail. Will try again Thursday.",
        "Forwarded policy one-pager. Waiting for feedback.",
        "Met with chief of staff. Decision maker is the director.",
    ]

    def rphone():
        area = rng.choice(["214","972","469","817","682"])
        return f"({area}) {rng.randint(200,999)}-{rng.randint(1000,9999)}"

    def rdate(days=400):
        return _date.today() - _td(days=rng.randint(0, days))

    contacts = []
    used_emails = set()
    for i, (first, last) in enumerate(PEOPLE):
        org_name, tag, industry = rng.choice(ORGS)
        title   = rng.choice(TITLES)
        county  = rng.choice(COUNTIES)
        stage   = rng.choice(STAGES)
        domain  = org_name.lower().replace(" ","").replace(",","").replace(".","")[:14]
        email   = f"{first.lower()}.{last.lower()}@{domain}.org"
        if email in used_emails:
            email = f"{first.lower()}.{last.lower()}{i}@{domain}.org"
        used_emails.add(email)

        c = Contact(
            first_name=first,
            last_name=last,
            organization=org_name,
            title=title,
            email=email if rng.random() > 0.08 else None,
            phone_cell=rphone() if rng.random() > 0.25 else None,
            phone_office=rphone() if rng.random() > 0.45 else None,
            tag=tag,
            county=county,
            industry=industry,
            active="Active" if rng.random() > 0.12 else "Inactive",
            added=rdate(500),
            data_complete=rng.random() > 0.18,
            pipeline_stage=stage,
            notes=rng.choice(NOTES_POOL) if rng.random() > 0.5 else None,
        )
        db.session.add(c)
        contacts.append(c)

    db.session.flush()  # get IDs without committing

    # Star ~18% of contacts as favorites for the first (bootstrap admin)
    # user, so the demo shows a populated favorites list -- favorites are
    # per-user, so this doesn't touch anyone else's account.
    demo_user = User.query.order_by(User.id).first()
    if demo_user:
        for c in contacts:
            if rng.random() > 0.82:
                db.session.add(ContactFavorite(user_id=demo_user.id, contact_id=c.id))

    # Activity logs for ~35 contacts
    for c in rng.sample(contacts, min(35, len(contacts))):
        for _ in range(rng.randint(1, 3)):
            db.session.add(Activity(
                contact_id=c.id,
                organization=c.organization,
                employee_name="Demo Admin",
                channel=rng.choice(CHANNELS),
                summary=rng.choice(ACTIVITY_POOL),
                contacted_on=rdate(180),
            ))

    db.session.commit()


_SHEET_FIELDS = [                        # the list of contact fields that can be updated when syncing from a spreadsheet
    'first_name', 'last_name', 'organization', 'title',
    'phone_office', 'phone_cell', 'phone_personal', 'phone_misc',
    'active', 'county', 'district', 'notes', 'tag', 'industry', 'email_status',
    'salutation', 'middle_initial', 'suffix', 'email_secondary',
    'street', 'city', 'state', 'zip_code', 'website',
    'duns_number', 'b2gnow_vendor_number', 'cmbl_status',
    'certification_type', 'dba_name', 'certifying_agency',
]


# --- Spreadsheet import engine — Kadin Lee-Smith ---
def _import_contacts(df, result, archive_missing=False, add_to_crm=True, touched=None, default_org=None):
    """Upsert a People-sheet DataFrame into Contact.

    add_to_crm=False only *matches* rows to existing contacts -- nothing is
    created or updated, and unmatched rows are counted in
    result['not_in_crm']. Used when an import should only fill a group or
    organization. Every contact a row maps to (matched or newly created) is
    appended to `touched`, so the caller can add them to a group/org.

    Loads all existing contacts into memory in one query, then does all
    matching in Python -- this keeps the total number of SQL round-trips
    at O(1) rather than O(n), which is critical for large sheets (24K+
    rows would time out on a remote database with per-row lookups).
    """
    cleaned = clean_dataframe(df, default_org=default_org)  # run the raw spreadsheet data through our cleaner (normalizes column names, strips whitespace, etc.)

    # Flush any pending writes before querying so the query doesn't trigger
    # an autoflush mid-import (which would fail if a prior sheet wrote a row
    # that violates a column constraint before we widened it).
    db.session.flush()  # push any queued-but-not-yet-saved database changes so our query sees a consistent state

    # One query to load every existing contact
    all_existing = Contact.query.all()  # load all contacts from the database in one shot (faster than querying one-by-one per row)
    by_email   = {c.email.strip().lower(): c for c in all_existing if c.email}  # build a lookup dict: email → contact object, for fast matching
    by_nameorg = {                       # for contacts without an email, build a lookup by (first name, last name, organization)
        (
            (c.first_name  or '').lower(),
            (c.last_name   or '').lower(),
            (c.organization or '').lower(),
        ): c
        for c in all_existing if not c.email  # only include contacts that have no email (those with email use the by_email dict above)
    }

    seen_emails   = set()   # track which emails we've processed so far in this import (to detect duplicates within the file)
    seen_nameorgs = set()   # track which name+org combos we've processed (for contacts without emails)

    for row in cleaned:                                # loop through each row (contact) in the cleaned spreadsheet
        email = (row.get('email') or '').strip()       # get the email from this row, or blank string if missing
        if email:                                      # if this row has an email address...
            existing = by_email.get(email.lower())     # look up whether we already have a contact with this email
            seen_emails.add(email.lower())             # mark this email as seen so duplicates in the same file don't get double-inserted
        else:                                          # if no email, match by name + organization instead
            fn  = (row.get('first_name')   or '').lower()
            ln  = (row.get('last_name')    or '').lower()
            org = (row.get('organization') or '').lower()
            existing = by_nameorg.get((fn, ln, org))   # look up whether we already have a contact with this exact name+org combo
            seen_nameorgs.add((fn, ln, org))           # mark as seen

        if not add_to_crm:                             # match-only mode: never create or update
            if existing and existing.deleted_at is None:
                if touched is not None:
                    touched.append(existing)
                result['skipped'] += 1
            else:
                result['not_in_crm'] = result.get('not_in_crm', 0) + 1
            continue

        if existing:                                   # if a matching contact already exists in the database...
            if touched is not None:
                touched.append(existing)
            changed = False                           # track whether we actually changed anything
            for field in _SHEET_FIELDS:                # loop through every updatable field
                val = row.get(field)                   # get the value from the spreadsheet row
                if val and val != getattr(existing, field):  # if the spreadsheet has a non-blank value that differs from what's in the database...
                    setattr(existing, field, val)      # update the contact's field with the new value
                    changed = True                     # mark that we changed something
            existing_lists = existing.lists or []      # get the contact's current email list memberships
            new_lists = row.get('lists') or []         # get the list memberships from the spreadsheet
            merged = list(dict.fromkeys(existing_lists + new_lists))  # combine both lists, removing duplicates while preserving order
            if merged != existing_lists:               # if the merged list is different from what was there before...
                existing.lists = merged                # update the contact's list memberships
                changed = True
            existing_archived = existing.archived_constant_contact or []  # same merge, for the "Archived Constant Contact" import column
            new_archived = row.get('archived_constant_contact') or []
            merged_archived = list(dict.fromkeys(existing_archived + new_archived))
            if merged_archived != existing_archived:
                existing.archived_constant_contact = merged_archived
                changed = True
            if existing.data_complete != bool(row.get('data_complete')):  # if the "data complete" flag changed...
                existing.data_complete = bool(row.get('data_complete'))
                changed = True
            if changed:
                result['updated'] += 1                 # count this row as an update
            else:
                result['skipped'] += 1                 # nothing changed, count as skipped
        else:                                          # no existing contact found — create a brand new one
            c = Contact(
                tag=row.get('tag') or None,
                organization=row.get('organization') or None,
                first_name=row.get('first_name') or None,
                last_name=row.get('last_name') or None,
                title=row.get('title') or None,
                phone_office=row.get('phone_office') or None,
                phone_cell=row.get('phone_cell') or None,
                phone_personal=row.get('phone_personal') or None,
                phone_misc=row.get('phone_misc') or None,
                email=email or None,
                active=row.get('active') or None,
                lists=row.get('lists') or [],
                archived_constant_contact=row.get('archived_constant_contact') or [],
                county=row.get('county') or None,
                district=row.get('district') or None,
                notes=row.get('notes') or None,
                industry=row.get('industry') or None,
                email_status=row.get('email_status') or None,
                salutation=row.get('salutation') or None,
                middle_initial=row.get('middle_initial') or None,
                suffix=row.get('suffix') or None,
                email_secondary=row.get('email_secondary') or None,
                street=row.get('street') or None,
                city=row.get('city') or None,
                state=row.get('state') or None,
                zip_code=row.get('zip_code') or None,
                website=row.get('website') or None,
                duns_number=row.get('duns_number') or None,
                b2gnow_vendor_number=row.get('b2gnow_vendor_number') or None,
                cmbl_status=row.get('cmbl_status') or None,
                certification_type=row.get('certification_type') or None,
                dba_name=row.get('dba_name') or None,
                certifying_agency=row.get('certifying_agency') or None,
                data_complete=bool(row.get('data_complete')),
            )
            db.session.add(c)   # queue the new contact to be saved to the database
            if touched is not None:
                touched.append(c)
            # Register in lookup so duplicate rows in the same file don't re-insert
            if email:
                by_email[email.lower()] = c  # add to our in-memory lookup so a duplicate row later in the file matches this new contact
            result['inserted'] += 1          # count this row as a new insert

    if archive_missing:                      # if "archive missing contacts" was requested (full sync mode)...
        archived = 0
        for c in all_existing:              # loop through every contact that was in the database before this import
            if (c.active or '').lower() == 'inactive':  # skip contacts already marked Inactive
                continue
            if c.email and c.email.lower() in seen_emails:  # skip contacts whose email appeared in the spreadsheet (they're still active)
                continue
            if not c.email:                # for contacts without email, check if their name+org appeared in the spreadsheet
                key = (
                    (c.first_name  or '').lower(),
                    (c.last_name   or '').lower(),
                    (c.organization or '').lower(),
                )
                if key in seen_nameorgs:   # this contact was in the spreadsheet, so keep them active
                    continue
            c.active = 'Inactive'          # contact was NOT in the spreadsheet - mark them Inactive (archive)
            archived += 1
        result['archived'] = archived      # record how many contacts were archived in the result summary


def _import_orgs(df, result):
    """Upsert an Organizations-sheet DataFrame into OutreachOrg, matching
    existing rows by (tag, organization)."""
    cleaned = clean_outreach_orgs(df)                                          # run the org spreadsheet through our cleaner
    for row in cleaned:                                                        # loop through each organization row
        existing = OutreachOrg.query.filter_by(tag=row['tag'], organization=row['organization']).first()  # check if this org already exists (matched by tag + name)
        if existing:                                                           # if it already exists, check if anything needs updating
            changed = False
            if row.get('updated') and existing.updated != row['updated']:     # if the "last updated" date changed...
                existing.updated = row['updated']
                changed = True
            if row.get('notes') and existing.notes != row['notes']:           # if the notes changed...
                existing.notes = row['notes']
                changed = True
            if changed:
                db.session.add(existing)    # queue the update to be saved
                result['updated'] += 1
            else:
                result['skipped'] += 1      # nothing changed, skip it
        else:                               # org doesn't exist yet - create a new record
            rec = OutreachOrg(tag=row['tag'], organization=row['organization'], updated=row.get('updated'), notes=row.get('notes'))
            db.session.add(rec)             # queue the new org to be saved
            result['inserted'] += 1


def extract_case_study_text(file_storage):
    """Pulls raw text out of an uploaded .pdf or .docx for the case-study
    importer to hand to Claude. Returns (text, error) -- exactly one is
    None. Native Google Docs aren't readable here (no Drive API access);
    the user has to export them to .docx or PDF first via Drive's
    Download menu, same as old binary .doc files."""
    filename = file_storage.filename or ''                     # get the uploaded filename
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''  # extract the file extension (e.g. "pdf" or "docx")

    if ext == 'pdf':                                           # if the uploaded file is a PDF...
        from pypdf import PdfReader                            # import the PDF-reading library
        try:
            reader = PdfReader(file_storage.stream)            # open the PDF from the uploaded file stream
            text = '\n'.join((page.extract_text() or '') for page in reader.pages)  # extract text from every page and join it
        except Exception as e:
            return None, f'Could not read this PDF: {e}'      # if reading fails, return an error message
    elif ext == 'docx':                                        # if the uploaded file is a Word document...
        from docx import Document as DocxReader               # import the Word-reading library
        try:
            doc = DocxReader(file_storage.stream)             # open the Word doc from the uploaded file stream
            text = '\n'.join(p.text for p in doc.paragraphs)  # extract text from every paragraph and join it
        except Exception as e:
            return None, f'Could not read this Word document: {e}'  # if reading fails, return an error message
    else:                                                      # if it's any other file type we don't support...
        return None, (
            f'Unsupported file type ".{ext or "unknown"}" -- only .pdf and .docx are supported. '
            'Native Google Docs need to be exported first (File > Download > Microsoft Word or PDF).'
        )

    text = text.strip()                                        # remove leading/trailing blank space from the extracted text
    if len(text) < 30:                                         # if the text is extremely short, the file was probably a scanned image with no real text
        return None, 'Could not find readable text in this file (it may be a scanned/image-only PDF).'
    return text, None                                          # success: return the text and no error


_upload_tasks: dict = {}  # in-memory dictionary that tracks the status/progress of background spreadsheet import jobs


# Organization (OutreachOrg) categories offered when creating an org from the
# import dialog. Categories otherwise exist only as tags on orgs, so this list
# lets a category be picked before any org uses it (e.g. Community
# Stakeholders). Same order as the category chips: the six civic categories
# first, the rest alphabetically.
ORG_CATEGORY_ORDER = [
    "Dallas Civic", "Civil Rights & Advocacy", "Business Chambers",
    "Development & Transportation", "Nonprofit & Community", "Women's & Cultural",
]
ORG_CATEGORIES = ORG_CATEGORY_ORDER + [
    "Advocacy Agencies", "Chamber of Commerce", "Clergy", "Community Stakeholders",
    "County Commissioners", "Education", "State Legislators", "Town/City Council",
]


def ordered_org_categories(extra=()):
    names = {c.lower(): c for c in ORG_CATEGORIES}
    for c in extra:
        if c and c.strip():
            names.setdefault(c.strip().lower(), c.strip())
    rest = sorted((c for c in names.values() if c not in ORG_CATEGORY_ORDER), key=str.lower)
    return ORG_CATEGORY_ORDER + rest


def _apply_import_targets(contacts, opts, result):
    """Adds the imported contacts to the group / organization picked in the
    import dialog. opts keys (all optional):
      group_id      -- id of an existing Group
      group_name    -- name for a new Group (reuses one with the same name)
      organization  -- org name to set on every contact
      org_category  -- category for a new OutreachOrg directory entry
    """
    # The same contact can appear on several rows; keep first-seen order.
    unique = list({id(c): c for c in contacts}.values())
    db.session.flush()  # new contacts need ids before they can join a group

    group = None
    if opts.get('group_id'):
        group = db.session.get(Group, int(opts['group_id']))
        if group is None:
            raise ValueError('The selected campaign no longer exists.')
    elif opts.get('group_name'):
        name = opts['group_name']
        group = Group.query.filter(func.lower(Group.name) == name.lower()).first()
        if group is None:
            group = Group(name=name, contact_ids=[], created_by_id=opts.get('user_id'))
            db.session.add(group)
            result['group_created'] = True
    if group is not None:
        ids = list(group.contact_ids or [])
        before = len(ids)
        for c in unique:
            if c.id not in ids:
                ids.append(c.id)
        group.contact_ids = ids  # new list, so SQLAlchemy sees the change
        result['group'] = {'name': group.name, 'added': len(ids) - before}

    org = opts.get('organization')
    if org:
        if not OutreachOrg.query.filter(func.lower(OutreachOrg.organization) == org.lower()).first():
            # Not in the directory yet: give it an entry so it shows up in the
            # Organizations view and sidebar, not just on its own page.
            db.session.add(OutreachOrg(tag=opts.get('org_category') or 'Uncategorized', organization=org))
            result['organization_created'] = True
        changed = 0
        for c in unique:
            if c.organization != org:
                c.organization = org
                changed += 1
        result['organization'] = {'name': org, 'assigned': changed, 'total': len(unique)}


def _run_import_task(app_obj, task_id, file_bytes, filename, archive_missing, opts=None):
    task = _upload_tasks[task_id]                    # get the task status dict for this import job
    with app_obj.app_context():                      # run inside the Flask app context to access the database
        try:
            from werkzeug.datastructures import FileStorage  # Werkzeug's file wrapper (same type Flask uses for uploads)
            fake_f = FileStorage(stream=io.BytesIO(file_bytes), filename=filename)  # wrap the raw file bytes so it looks like an uploaded file
            task['progress'] = 10                    # update progress to 10% (file loaded)
            sheets = read_uploaded_file(fake_f)      # parse the file into sheets (handles .xlsx, .csv, etc.)
            opts = opts or {}
            add_to_crm = opts.get('add_to_crm', True)
            touched = []                             # every contact a row mapped to, for the group/org step
            contacts_result = {'inserted': 0, 'updated': 0, 'skipped': 0}  # track counts for contacts
            orgs_result = {'inserted': 0, 'updated': 0, 'skipped': 0}      # track counts for organizations
            sheet_list = [(k, v) for k, v in sheets.items() if v is not None and not v.empty]  # filter out any empty/None sheets
            n = max(len(sheet_list), 1)              # number of sheets (at least 1 to avoid division by zero)
            for i, (_, df) in enumerate(sheet_list):  # loop through each non-empty sheet
                task['progress'] = 20 + int((i / n) * 70)  # update progress proportionally as each sheet is processed
                if looks_like_contacts_sheet(df):    # if this sheet looks like a contacts sheet...
                    _import_contacts(df, contacts_result, archive_missing=archive_missing and add_to_crm,
                                     add_to_crm=add_to_crm, touched=touched,
                                     default_org=opts.get('organization'))  # import it as contacts
                elif looks_like_orgs_sheet(df) and add_to_crm:  # if it looks like an organizations sheet...
                    _import_orgs(df, orgs_result)    # import it as organizations
            targets = {}
            _apply_import_targets(touched, opts, targets)  # add to the chosen group / organization, if any
            db.session.commit()                      # save all changes to the database
            task['status'] = 'done'
            task['progress'] = 100                   # import complete
            task['result'] = {'contacts': contacts_result, 'organizations': orgs_result, 'targets': targets}  # store the final counts
        except Exception as exc:
            db.session.rollback()                    # if anything went wrong, undo all database changes
            import traceback
            task['status'] = 'error'
            task['error'] = str(exc)
            task['details'] = traceback.format_exc() # capture the full error details for debugging


# --- Application factory — all routes and features wired by Kadin Lee-Smith ---
def create_app(config_class=Config):
    app = Flask(__name__)                            # create the Flask web application instance
    app.config.from_object(config_class)            # load settings from the Config class in config.py
    db.init_app(app)                                # connect the database to the app
    login_manager.init_app(app)                     # connect the login system to the app
    limiter.init_app(app)                           # connect the rate limiter to the app

    with app.app_context():                          # run the setup code inside the app context (required for database access)
        db.create_all()                              # create all database tables if they don't exist yet
        # Add columns that didn't exist in earlier schema versions
        for stmt in [                                # list of SQL statements to add new columns to existing tables (safe to run repeatedly)
            "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS notes TEXT",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS pipeline_stage VARCHAR(32)",
            "ALTER TABLE contacts ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS failed_login_attempts INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS locked_until TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS can_draft_email BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS can_export_contacts BOOLEAN NOT NULL DEFAULT FALSE",
            # is_favorite moved to the per-user contact_favorites table -- drop
            # the old NOT NULL column (and its index, which SQLite requires
            # to be gone first) left over on any DB created before that
            # change, or every contact creation fails (INSERT omits a column
            # the schema still requires).
            "DROP INDEX IF EXISTS ix_contacts_is_favorite",
            "ALTER TABLE contacts DROP COLUMN is_favorite",
            # SQLite has no "IF NOT EXISTS" for ADD COLUMN (it's a syntax
            # error there, silently swallowed below) -- a bare ADD COLUMN
            # works on both SQLite and Postgres and re-running it once the
            # column exists just fails safely into the except, same as the
            # DROP COLUMN above.
            "ALTER TABLE contacts ADD COLUMN archived_constant_contact JSON",
            "ALTER TABLE contacts ADD COLUMN district VARCHAR(64)",
            "CREATE INDEX IF NOT EXISTS ix_contacts_district ON contacts (district)",
            "ALTER TABLE contacts ALTER COLUMN district TYPE VARCHAR(1024)",   # several districts per contact
        ]:
            try:
                db.session.execute(db.text(stmt))    # run each ALTER TABLE statement
                db.session.commit()
            except Exception:
                db.session.rollback()                # if the column already exists (or is already gone), this will fail safely - just roll back and continue
        _bootstrap_admin_user()                      # create the first admin account from .env if no users exist yet
        _seed_civic_orgs()                           # seed Dallas civic orgs into the outreach org table if not already there
        filter_options.seed_defaults()               # built-in district/industry lists, loaded once
        _seed_district_orgs()                        # one Community Stakeholders org per council district
        _seed_demo_contacts()                        # auto-seed fake contacts on first boot if DB is empty (portfolio demo)

    contact_schema = ContactSchema()                 # schema for serializing a single contact to JSON
    contacts_schema = ContactSchema(many=True)       # schema for serializing a list of contacts to JSON

    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))          # Flask-Login calls this to look up the current user by their session ID

    def _check_permission(flag):
        """Return a 403 JSON/redirect if the current user lacks the given permission.
        Admins always pass. Returns None if access is allowed."""
        if current_user.is_admin:
            return None
        if not getattr(current_user, flag, False):
            if request.path.startswith('/api/'):
                return jsonify({'error': 'You do not have permission to do that.'}), 403
            return render_template('login.html',
                                   error='You do not have permission to access that page.'), 403
        return None

    # Every page and API route requires login except the login page itself
    # and static assets -- gated centrally here instead of decorating each
    # of the ~20 routes individually, so a newly added route can't
    # accidentally end up unprotected.
    @app.before_request
    # Auth guard — centralized login protection written by Kadin Lee-Smith
    def require_login():
        if request.endpoint in (None, 'login', 'static'):  # allow the login page and static files (CSS/JS/images) without login
            return None
        if not current_user.is_authenticated:               # if the visitor is NOT logged in...
            if request.path.startswith('/api/'):             # if they're hitting an API endpoint, return a JSON error
                return jsonify({'error': 'authentication required'}), 401
            return redirect(url_for('login', next=request.path))  # otherwise redirect them to the login page

    @app.route('/login', methods=['GET', 'POST'])
    @limiter.limit("10 per minute", methods=["POST"])       # allow max 10 login attempts per minute per IP (prevents brute-force guessing)
    def login():
        if current_user.is_authenticated:                   # if already logged in, skip the login page and go to the main app
            return redirect(url_for('index'))
        error = None
        username = ''
        if request.method == 'POST':                        # if the login form was submitted...
            username = (request.form.get('username') or '').strip()  # get the submitted username
            password = request.form.get('password') or ''            # get the submitted password
            ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()  # get the visitor's real IP address (even behind a proxy)
            ua = (request.user_agent.string or '')[:256]   # get the browser/device identifier (capped to 256 chars)
            user = User.query.filter_by(username=username).first()  # look up the user by username

            if user and user.is_locked():                   # if the account is currently locked out from too many failed attempts...
                remaining = int((user.locked_until - datetime.utcnow()).total_seconds() // 60) + 1  # calculate minutes remaining in the lockout
                event = LoginEvent(username=username, user_id=user.id, ip_address=ip, user_agent=ua,
                                   success=False, note='account_locked')  # log this blocked attempt
                db.session.add(event)
                db.session.commit()
                error = f'Account locked due to too many failed attempts. Try again in {remaining} minute{"s" if remaining != 1 else ""}.'
            elif user and user.check_password(password):    # if the username and password are correct...
                user.reset_login_attempts()                 # clear the failed attempt counter
                event = LoginEvent(username=username, user_id=user.id, ip_address=ip, user_agent=ua,
                                   success=True)            # log the successful login
                db.session.add(event)
                db.session.commit()
                login_user(user, remember=True)             # log the user in and remember them across browser sessions
                session['show_landing'] = True              # show the welcome screen once, right after signing in
                next_path = request.args.get('next')        # check if they were trying to visit a specific page before being redirected to login
                return redirect(next_path or url_for('index'))  # send them where they were going, or to the home page
            else:                                           # wrong username or password...
                if user:
                    user.record_failed_login()              # increment the failed attempt counter for this user
                event = LoginEvent(username=username, user_id=user.id if user else None,
                                   ip_address=ip, user_agent=ua, success=False,
                                   note='bad_password' if user else 'unknown_user')  # log the failed attempt
                db.session.add(event)
                db.session.commit()
                if user and user.is_locked():               # if this failure just triggered a lockout...
                    error = 'Too many failed attempts — account locked for 15 minutes.'
                else:
                    attempts_left = max(0, 5 - (user.failed_login_attempts if user else 0))  # calculate how many tries remain before lockout
                    error = f'Invalid username or password.{f" {attempts_left} attempt{'s' if attempts_left != 1 else ''} remaining before lockout." if user and attempts_left < 5 else ""}'
        return render_template('login.html', error=error, username=username)  # show the login page (with error message if any)

    @app.errorhandler(429)
    def too_many_login_attempts(e):
        # Only /login is rate-limited today, so a generic handler is safe;
        # revisit this if another route ever gets its own limit.
        return render_template(
            'login.html',
            error='Too many login attempts. Please wait a minute and try again.',  # friendly error shown on the login page when rate-limited
            username=''
        ), 429

    @app.route('/logout')
    def logout():
        logout_user()                                       # clear the user's login session
        return redirect(url_for('login'))                   # send them to the login page

    @app.route('/')
    def index():
        # Serve single-page frontend
        # The welcome screen shows only on the first page load after signing
        # in; any other visit (Back, Main Hub links) opens the contacts list.
        return render_template('index.html', show_landing=session.pop('show_landing', False))

    @app.route('/profile/<int:contact_id>')
    def profile(contact_id):
        return render_template('profile.html', contact_id=contact_id)  # serve the contact profile page, passing the contact ID to the template

    @app.route('/case-studies')
    def case_studies_list():
        q = request.args.get('q', type=str)
        sector = request.args.get('sector', type=str)
        page = request.args.get('page', default=1, type=int)
        limit = 12

        query = CaseStudy.query
        if q:
            like = f"%{q}%"
            query = query.filter(or_(
                CaseStudy.title.ilike(like),
                CaseStudy.client.ilike(like),
                CaseStudy.sector.ilike(like),
                CaseStudy.challenges.ilike(like),
                CaseStudy.solution.ilike(like),
                CaseStudy.results.ilike(like),
                CaseStudy.extracted_text.ilike(like),
            ))
        if sector:
            query = query.filter(CaseStudy.sector == sector)

        total = query.count()
        pages = max(1, (total + limit - 1) // limit)
        page = max(1, min(page, pages))
        items = query.order_by(CaseStudy.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
        sectors = [s[0] for s in db.session.query(CaseStudy.sector)
                   .filter(CaseStudy.sector.isnot(None), CaseStudy.sector != '')
                   .distinct().order_by(CaseStudy.sector).all()]

        return render_template(
            'case_studies.html', items=items, total=total, page=page, pages=pages,
            q=q or '', sector=sector or '', sectors=sectors,
        )

    @app.route('/case-studies/new')
    def case_study_new_form():
        if not current_user.is_admin:
            return redirect(url_for('case_studies_list'))
        return render_template('case_study_form.html', case_study=None)

    @app.route('/case-studies/upload')
    def case_study_upload_form():
        if not current_user.is_admin:
            return redirect(url_for('case_studies_list'))
        return render_template('case_study_upload.html')

    @app.route('/case-studies/<int:case_study_id>')
    def case_study_detail(case_study_id):
        cs = CaseStudy.query.get_or_404(case_study_id)
        return render_template('case_study_detail.html', cs=cs)

    @app.route('/case-studies/<int:case_study_id>/file')
    def case_study_file(case_study_id):
        cs = CaseStudy.query.get_or_404(case_study_id)
        if not cs.file_data:
            abort(404)
        return send_file(
            io.BytesIO(cs.file_data),
            mimetype=cs.file_mimetype or 'application/octet-stream',
            as_attachment=True,
            download_name=cs.file_name or f'case-study-{cs.id}',
        )

    @app.route('/case-studies/<int:case_study_id>/edit')
    def case_study_edit_form(case_study_id):
        if not current_user.is_admin:
            return redirect(url_for('case_studies_list'))
        cs = CaseStudy.query.get_or_404(case_study_id)
        return render_template('case_study_form.html', case_study=cs)

    @app.route('/admin')
    def admin():
        if not current_user.is_admin:
            return redirect(url_for('index'))
        return render_template('admin.html')

    @app.route('/admin/sync')
    def admin_sync():
        if not current_user.is_admin:
            return redirect(url_for('index'))
        return render_template('admin_sync.html')

    @app.route('/admin/login-audit')
    def login_audit():
        if not current_user.is_admin:
            return redirect(url_for('index'))
        page = request.args.get('page', default=1, type=int)
        limit = 50
        query = LoginEvent.query.order_by(LoginEvent.created_at.desc())
        total = query.count()
        events = query.offset((page - 1) * limit).limit(limit).all()
        pages = max(1, (total + limit - 1) // limit)
        return render_template('login_audit.html', events=events, page=page, pages=pages, total=total)

    @app.route('/admin/tags')
    @app.route('/admin/filters')
    def filter_options_page():
        # Admin > Filter Options: edit the lists behind the contact filters.
        if not current_user.is_admin:
            return redirect(url_for('index'))
        return render_template('filter_options.html',
                               kinds=[(k, v[0]) for k, v in filter_options.KINDS.items() if k != 'county'])   # counties are no longer used in the UI

    @app.route('/admin/merge')
    def contact_merge_page():
        if not current_user.is_admin:
            return redirect(url_for('index'))
        return render_template('contact_merge.html')

    @app.route('/api/contacts/duplicates')
    @login_required
    def contact_duplicates():
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        # Find duplicate emails
        dup_email_subq = (
            db.session.query(Contact.email)
            .filter(Contact.email != None, Contact.email != '')
            .group_by(Contact.email)
            .having(func.count(Contact.id) > 1)
            .subquery()
        )
        email_dups = Contact.query.filter(Contact.email.in_(db.session.query(dup_email_subq))).order_by(Contact.email).all()
        # Group by email
        email_groups: dict = {}
        for c in email_dups:
            email_groups.setdefault(c.email.strip().lower(), []).append(c)
        # Find duplicate names (first + last)
        dup_name_subq = (
            db.session.query(Contact.first_name, Contact.last_name)
            .filter(Contact.first_name != None, Contact.last_name != None)
            .group_by(Contact.first_name, Contact.last_name)
            .having(func.count(Contact.id) > 1)
            .subquery()
        )
        name_dups = Contact.query.join(
            dup_name_subq,
            and_(Contact.first_name == dup_name_subq.c.first_name, Contact.last_name == dup_name_subq.c.last_name)
        ).order_by(Contact.last_name, Contact.first_name).all()
        name_groups: dict = {}
        for c in name_dups:
            key = f"{(c.first_name or '').lower()}|{(c.last_name or '').lower()}"
            name_groups.setdefault(key, []).append(c)

        def c_to_dict(c):
            return {'id': c.id, 'first_name': c.first_name, 'last_name': c.last_name,
                    'email': c.email, 'organization': c.organization, 'tag': c.tag,
                    'added': c.added.isoformat() if c.added else None}

        email_pairs = [{'reason': 'same_email', 'key': k, 'contacts': [c_to_dict(c) for c in v]}
                       for k, v in email_groups.items() if len(v) > 1]
        name_pairs = [{'reason': 'same_name', 'key': k, 'contacts': [c_to_dict(c) for c in v]}
                      for k, v in name_groups.items() if len(v) > 1]
        return jsonify({'email_duplicates': email_pairs, 'name_duplicates': name_pairs,
                        'total': len(email_pairs) + len(name_pairs)})

    @app.route('/api/contacts/merge', methods=['POST'])
    @login_required
    def merge_contacts():
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        data = request.get_json(force=True)
        keep_id = data.get('keep_id')
        drop_id = data.get('drop_id')
        if not keep_id or not drop_id:
            return jsonify({'error': 'keep_id and drop_id required'}), 400
        keep = Contact.query.get_or_404(keep_id)
        drop = Contact.query.get_or_404(drop_id)
        # Copy non-null fields from drop -> keep where keep is null
        for col in ('email', 'phone_work', 'phone_cell', 'organization', 'tag',
                    'street', 'city', 'state', 'zip_code', 'county', 'notes',
                    'industry', 'website', 'title'):
            if not getattr(keep, col, None) and getattr(drop, col, None):
                setattr(keep, col, getattr(drop, col))
        # Transfer activities
        Activity.query.filter_by(contact_id=drop.id).update({'contact_id': keep.id})
        ContactNote.query.filter_by(contact_id=drop.id).update({'contact_id': keep.id})
        db.session.delete(drop)
        db.session.commit()
        return jsonify({'ok': True, 'kept_id': keep.id})

    @app.route('/admin/users')
    def manage_users():
        if not current_user.is_admin:
            return redirect(url_for('index'))
        users = User.query.order_by(User.username).all()
        return render_template('users.html', users=users)

    @app.route('/admin/audit')
    def audit_log():
        if not current_user.is_admin:
            return redirect(url_for('index'))
        page = request.args.get('page', default=1, type=int)
        limit = 50
        query = AuditLog.query.order_by(AuditLog.created_at.desc())
        total = query.count()
        rows = query.offset((page - 1) * limit).limit(limit).all()
        pages = max(1, (total + limit - 1) // limit)
        entries = [{
            'created_at': e.created_at,
            'actor_name': e.actor_name,
            'summary': format_audit_summary(e),
        } for e in rows]
        return render_template('audit.html', entries=entries, page=page, pages=pages)

    @app.route('/admin/analytics')
    def analytics():
        if not current_user.is_admin:
            return redirect(url_for('index'))

        def ranked(rows):
            """[(label, count), ...] -> [{'label','count','pct'}, ...], pct relative to the top row."""
            top = rows[0][1] if rows else 0
            return [{'label': label, 'count': count, 'pct': round(100 * count / top) if top else 0}
                    for label, count in rows]

        total_contacts = Contact.query.count()
        total_orgs = OutreachOrg.query.count()
        total_activities = Activity.query.count()
        incomplete_count = Contact.query.filter(contact_incomplete_clause()).count()
        data_complete_pct = round(100 * (total_contacts - incomplete_count) / total_contacts) if total_contacts else 0

        contacted_ids = {r[0] for r in db.session.query(Activity.contact_id)
                          .filter(Activity.contact_id.isnot(None)).distinct().all()}
        never_contacted = max(0, total_contacts - len(contacted_ids))

        today = date.today()
        activities_30d = Activity.query.filter(Activity.contacted_on >= today - timedelta(days=30)).count()
        audit_cutoff = datetime.utcnow() - timedelta(days=30)
        audit_30d = AuditLog.query.filter(AuditLog.created_at >= audit_cutoff).count()

        # Weekly outreach trend, oldest to newest, last 12 weeks.
        weeks_back = 12
        trend_start = today - timedelta(weeks=weeks_back)
        contacted_dates = [d for (d,) in db.session.query(Activity.contacted_on)
                           .filter(Activity.contacted_on >= trend_start).all() if d]
        week_counts = [0] * weeks_back
        for d in contacted_dates:
            idx = weeks_back - 1 - (today - d).days // 7
            if 0 <= idx < weeks_back:
                week_counts[idx] += 1
        max_week = max(week_counts) if week_counts else 0
        weekly_trend = []
        for idx, c in enumerate(week_counts):
            weeks_ago = weeks_back - 1 - idx
            week_end = today - timedelta(days=weeks_ago * 7)
            week_start = week_end - timedelta(days=6)
            weekly_trend.append({
                'count': c,
                'pct': round(100 * c / max_week) if max_week else 0,
                'week_start': week_start.isoformat(),
                'week_end': week_end.isoformat(),
            })

        by_employee = ranked(
            db.session.query(Activity.employee_name, func.count(Activity.id))
            .group_by(Activity.employee_name)
            .order_by(func.count(Activity.id).desc()).limit(10).all()
        )

        by_channel = ranked(
            db.session.query(Activity.channel, func.count(Activity.id))
            .group_by(Activity.channel)
            .order_by(func.count(Activity.id).desc()).all()
        )
        for row in by_channel:
            row['label'] = row['label'] or 'Unspecified'

        # Contact.county can hold several comma-separated counties in one
        # field (see /api/counties) -- split those apart so each county
        # name is counted on its own instead of every combination being a
        # separate bucket.
        county_counts = {}
        county_rows = (db.session.query(Contact.county, func.count(Activity.id))
                        .join(Activity, Activity.contact_id == Contact.id)
                        .filter(Contact.county.isnot(None), Contact.county != '')
                        .group_by(Contact.county).all())
        for county_str, count in county_rows:
            for part in county_str.split(','):
                part = part.strip()
                if part:
                    county_counts[part] = county_counts.get(part, 0) + count
        by_county = ranked(sorted(county_counts.items(), key=lambda kv: -kv[1])[:10])

        by_action = ranked(
            db.session.query(AuditLog.action, func.count(AuditLog.id))
            .filter(AuditLog.created_at >= audit_cutoff)
            .group_by(AuditLog.action)
            .order_by(func.count(AuditLog.id).desc()).all()
        )
        for row in by_action:
            row['action'] = row['label']
            row['label'] = ACTION_LABELS.get(row['label'], row['label'])

        return render_template(
            'analytics.html',
            total_contacts=total_contacts,
            total_orgs=total_orgs,
            total_activities=total_activities,
            activities_30d=activities_30d,
            never_contacted=never_contacted,
            data_complete_pct=data_complete_pct,
            audit_30d=audit_30d,
            weekly_trend=weekly_trend,
            by_employee=by_employee,
            by_channel=by_channel,
            by_county=by_county,
            by_action=by_action,
        )

    @app.route('/api/analytics/activities', methods=['GET'])
    def analytics_activities():
        """Backs the click-to-drill-down on the Analytics dashboard --
        given one of the breakdown dimensions (employee/channel/county) or a
        week range from the trend chart, returns the actual outreach entries
        behind that number, including who the contact was."""
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403

        employee = request.args.get('employee', type=str)
        channel = request.args.get('channel', type=str)
        county = request.args.get('county', type=str)
        week_start = request.args.get('week_start', type=str)
        week_end = request.args.get('week_end', type=str)

        query = Activity.query.options(db.joinedload(Activity.contact))
        if employee:
            query = query.filter(Activity.employee_name == employee)
        if channel:
            if channel == 'Unspecified':
                query = query.filter(or_(Activity.channel.is_(None), Activity.channel == ''))
            else:
                query = query.filter(Activity.channel == channel)
        if county:
            query = query.join(Contact, Activity.contact_id == Contact.id).filter(Contact.county.ilike(f'%{county}%'))
        if week_start and week_end:
            query = query.filter(Activity.contacted_on >= week_start, Activity.contacted_on <= week_end)

        rows = query.order_by(Activity.contacted_on.desc()).limit(200).all()
        activities = []
        for a in rows:
            contact = a.contact
            contact_name = f"{contact.first_name or ''} {contact.last_name or ''}".strip() if contact else ''
            activities.append({
                'employee_name': a.employee_name,
                'channel': a.channel,
                'contacted_on': a.contacted_on.isoformat() if a.contacted_on else None,
                'summary': a.summary,
                'contact_name': contact_name or None,
                'contact_email': contact.email if contact else None,
                'organization': a.organization or (contact.organization if contact else None),
            })
        return jsonify({'count': len(activities), 'activities': activities})

    @app.route('/api/analytics/audit-entries', methods=['GET'])
    def analytics_audit_entries():
        """Backs the click-to-drill-down on the Analytics dashboard's Admin
        Activity breakdown -- same idea as analytics_activities(), but for
        AuditLog rows instead of outreach Activity rows."""
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403

        action = request.args.get('action', type=str)
        query = AuditLog.query.filter(AuditLog.created_at >= datetime.utcnow() - timedelta(days=30))
        if action:
            query = query.filter(AuditLog.action == action)

        rows = query.order_by(AuditLog.created_at.desc()).limit(200).all()
        entries = [{
            'created_at': e.created_at.isoformat() if e.created_at else None,
            'actor_name': e.actor_name,
            'summary': format_audit_summary(e),
        } for e in rows]
        return jsonify({'count': len(entries), 'entries': entries})

    # --- User management + granular permission system — Kadin Lee-Smith ---
    @app.route('/api/users', methods=['POST'])
    def create_user_api():
        # Lets an admin create more employee logins from the browser, so
        # only the very first account ever needs the env-var bootstrap above.
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        data = request.get_json(force=True) or {}
        username = (data.get('username') or '').strip()
        password = data.get('password') or ''
        display_name = (data.get('display_name') or '').strip() or username
        is_admin = bool(data.get('is_admin'))
        if not username or not password:
            return jsonify({'error': 'username and password are required'}), 400
        if len(password) < 8:
            return jsonify({'error': 'password must be at least 8 characters'}), 400
        if User.query.filter_by(username=username).first():
            return jsonify({'error': 'that username is already taken'}), 409
        user = User(
            username=username,
            display_name=display_name,
            is_admin=is_admin,
            can_draft_email=bool(data.get('can_draft_email')),
            can_export_contacts=bool(data.get('can_export_contacts')),
        )
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        log_audit('user_created', 'user', user.id, username, {'is_admin': is_admin})
        return jsonify(user.to_dict()), 201

    @app.route('/api/users/<int:user_id>', methods=['PUT'])
    def update_user(user_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        user = User.query.get_or_404(user_id)
        data = request.get_json(force=True) or {}
        if 'username' in data:
            new_username = (data.get('username') or '').strip()
            if not new_username:
                return jsonify({'error': 'username is required'}), 400
            conflict = User.query.filter(func.lower(User.username) == new_username.lower(), User.id != user.id).first()
            if conflict:
                return jsonify({'error': 'that username is already taken'}), 409
            user.username = new_username
        if 'display_name' in data:
            user.display_name = (data.get('display_name') or '').strip() or user.username
        db.session.commit()
        log_audit('user_updated', 'user', user.id, user.username)
        return jsonify(user.to_dict())

    @app.route('/api/users/<int:user_id>/reset-password', methods=['POST'])
    def reset_user_password(user_id):
        # There's no self-service "forgot password" flow (no email service
        # configured) -- an admin resetting it here is the only path today.
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        data = request.get_json(silent=True) or {}
        password = data.get('password') or ''
        if len(password) < 8:
            return jsonify({'error': 'password must be at least 8 characters'}), 400
        user = User.query.get_or_404(user_id)
        user.set_password(password)
        db.session.commit()
        log_audit('password_reset', 'user', user.id, user.username)
        return jsonify({'ok': True})

    @app.route('/api/users/<int:user_id>/permissions', methods=['POST'])
    @login_required
    def update_user_permissions(user_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        user = User.query.get_or_404(user_id)
        if user.is_admin:
            return jsonify({'error': 'Admin accounts have full access — permissions are not individually adjustable.'}), 400
        data = request.get_json(force=True) or {}
        _flags = ['can_draft_email', 'can_export_contacts']
        for flag in _flags:
            if flag in data:
                setattr(user, flag, bool(data[flag]))
        db.session.commit()
        return jsonify(user.to_dict())

    def _case_study_fields(data):
        return {
            'title': (data.get('title') or '').strip(),
            'client': (data.get('client') or '').strip() or None,
            'sector': (data.get('sector') or '').strip() or None,
            'challenges': (data.get('challenges') or '').strip() or None,
            'solution': (data.get('solution') or '').strip() or None,
            'results': (data.get('results') or '').strip() or None,
        }

    @app.route('/api/case-studies', methods=['GET'])
    def list_case_studies_json():
        """Lightweight list (no full text) for pickers like Draft Email's
        case-study reference dropdown -- the HTML /case-studies page has its
        own richer, paginated query and isn't reused here."""
        items = CaseStudy.query.order_by(CaseStudy.title).all()
        return jsonify({'case_studies': [
            {'id': c.id, 'title': c.title, 'client': c.client, 'sector': c.sector}
            for c in items
        ]})

    @app.route('/api/case-studies', methods=['POST'])
    def create_case_study():
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        fields = _case_study_fields(request.get_json(force=True) or {})
        if not fields['title']:
            return jsonify({'error': 'title is required'}), 400
        cs = CaseStudy(**fields)
        db.session.add(cs)
        db.session.commit()
        log_audit('case_study_created', 'case_study', cs.id, cs.title)
        return jsonify(cs.to_dict()), 201

    @app.route('/api/case-studies/<int:case_study_id>', methods=['PUT'])
    def update_case_study(case_study_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        cs = CaseStudy.query.get_or_404(case_study_id)
        fields = _case_study_fields(request.get_json(force=True) or {})
        if not fields['title']:
            return jsonify({'error': 'title is required'}), 400
        for key, value in fields.items():
            setattr(cs, key, value)
        db.session.commit()
        log_audit('case_study_updated', 'case_study', cs.id, cs.title)
        return jsonify(cs.to_dict())

    @app.route('/api/case-studies/<int:case_study_id>', methods=['DELETE'])
    def delete_case_study(case_study_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        cs = CaseStudy.query.get_or_404(case_study_id)
        label = cs.title
        db.session.delete(cs)
        db.session.commit()
        log_audit('case_study_deleted', 'case_study', case_study_id, label)
        return jsonify({'deleted': True})

    @app.route('/api/case-studies/upload', methods=['POST'])
    def upload_case_study_files():
        """Stores uploaded PDF/Word files as-is (downloadable later) and
        best-effort extracts their text for search -- no AI involved.
        Title defaults to the filename; sector/client/challenges/solution/
        results are left blank for the admin to fill in later via Edit if
        they want that level of detail."""
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403

        files = request.files.getlist('files')
        if not files:
            return jsonify({'error': 'No files uploaded.'}), 400
        if len(files) > 15:
            return jsonify({'error': 'Upload at most 15 files at a time.'}), 400

        results = []
        created_titles = []
        for f in files:
            filename = f.filename or 'Untitled'
            file_bytes = f.read()
            if not file_bytes:
                results.append({'filename': filename, 'success': False, 'error': 'Empty file.'})
                continue
            f.stream.seek(0)
            text, extract_error = extract_case_study_text(f)

            title = filename.rsplit('.', 1)[0].replace('_', ' ').replace('-', ' ').strip() or filename
            cs = CaseStudy(
                title=title,
                file_data=file_bytes,
                file_name=filename,
                file_mimetype=f.mimetype or 'application/octet-stream',
                extracted_text=text,
            )
            db.session.add(cs)
            db.session.commit()
            created_titles.append(cs.title)
            results.append({
                'filename': filename, 'success': True, 'id': cs.id, 'title': cs.title,
                'text_extracted': bool(text),
                'note': None if text else (extract_error or 'File stored, but text could not be extracted for search.'),
            })

        if created_titles:
            log_audit('case_study_uploaded', 'case_study', None, None, {'count': len(created_titles), 'titles': created_titles})

        return jsonify({'results': results})

    # --- Contact list, search, and filter API — Kadin Lee-Smith ---
    @app.route('/api/contacts', methods=['GET'])
    def list_contacts():
        q = request.args.get('q', type=str)
        tag = parse_multi_param('tag')
        county = parse_multi_param('county')
        organization = parse_multi_param('organization')
        industry = parse_multi_param('industry')
        district = parse_multi_param('district')
        followup = request.args.get('followup', type=str)
        favorites_only = request.args.get('favorites_only', type=str) in ('1', 'true', 'True')
        incomplete_only = request.args.get('incomplete_only', type=str) in ('1', 'true', 'True')
        show_deleted = request.args.get('show_deleted', type=str) in ('1', 'true', 'True')
        page = request.args.get('page', default=1, type=int)
        limit = request.args.get('limit', default=25, type=int)

        query = filtered_contacts_query(q=q, tag=tag, county=county, organization=organization, industry=industry, followup=followup, favorites_only=favorites_only, incomplete_only=incomplete_only, show_deleted=show_deleted, district=district)

        if request.args.get('ids_only', type=str) in ('1', 'true', 'True'):
            # "Select all matching" on the contacts table: every id the
            # current filters match, not just this page.
            return jsonify({'ids': [cid for (cid,) in query.with_entities(Contact.id).all()]})

        total = query.count()
        results = query.order_by(func.lower(Contact.first_name), func.lower(Contact.last_name)).offset((page - 1) * limit).limit(limit).all()
        contacts = contacts_schema.dump(results)

        # Batched per-page lookup of outreach recency, not per-contact --
        # this page has at most `limit` rows, so one extra query here is
        # cheap regardless of how many contacts exist in total.
        contact_ids = [c.id for c in results]
        if contact_ids:
            rows = (
                db.session.query(Activity.contact_id, Activity.channel, func.max(Activity.contacted_on))
                .filter(Activity.contact_id.in_(contact_ids))
                .group_by(Activity.contact_id, Activity.channel)
                .all()
            )
            last_contacted = {}
            last_emailed = {}
            for cid, channel, latest in rows:
                if latest and (cid not in last_contacted or latest > last_contacted[cid]):
                    last_contacted[cid] = latest
                if channel == 'Email' and latest and (cid not in last_emailed or latest > last_emailed[cid]):
                    last_emailed[cid] = latest
            fav_ids = favorited_contact_ids(contact_ids)      # which of these THIS user has starred
            for c in contacts:
                lc = last_contacted.get(c['id'])
                le = last_emailed.get(c['id'])
                c['last_contacted_on'] = lc.isoformat() if lc else None
                c['last_emailed_on'] = le.isoformat() if le else None
                c['is_favorite'] = c['id'] in fav_ids

        return jsonify({
            'page': page,
            'limit': limit,
            'total': total,
            'contacts': contacts
        })

    @app.route('/api/contacts/<int:contact_id>', methods=['GET'])
    def get_contact(contact_id):
        c = Contact.query.get_or_404(contact_id)
        d = contact_schema.dump(c)
        d['is_favorite'] = contact_id in favorited_contact_ids([contact_id])
        return jsonify(d)

    @app.route('/api/contacts/<int:contact_id>', methods=['PUT'])
    def update_contact(contact_id):
        c = Contact.query.get_or_404(contact_id)
        data = request.get_json() or {}
        new_email = (data.get('email') or '').strip() or None
        if 'email' in data and new_email and new_email != c.email:
            conflict = Contact.query.filter(func.lower(Contact.email) == new_email.lower(), Contact.id != contact_id).first()
            if conflict:
                return jsonify({'error': 'email exists', 'id': conflict.id}), 409

        changes = {}
        if 'email' in data and new_email != c.email:
            changes['email'] = {'old': c.email, 'new': new_email}
        if 'district' in data:
            data['district'] = normalize_districts(data.get('district'))
        for field in ['first_name','last_name','organization','title','phone_office','phone_cell','active','county','district','notes','tag','industry']:
            if field in data:
                old = getattr(c, field)
                new = data.get(field)
                if old != new:
                    changes[field] = {'old': old, 'new': new}
                setattr(c, field, new)
        if 'email' in data:
            c.email = new_email
        if 'lists' in data:
            new_lists = data.get('lists') or []
            if (c.lists or []) != new_lists:
                changes['lists'] = {'old': c.lists or [], 'new': new_lists}
            c.lists = new_lists
        if 'data_complete' in data:
            new_dc = bool(data.get('data_complete'))
            if bool(c.data_complete) != new_dc:
                changes['data_complete'] = {'old': bool(c.data_complete), 'new': new_dc}
            c.data_complete = new_dc
        db.session.add(c)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': 'database error', 'details': str(e)}), 500
        if changes:
            label = f"{c.first_name or ''} {c.last_name or ''}".strip() or c.email or f'#{c.id}'
            log_audit('contact_updated', 'contact', c.id, label, changes)
        return jsonify(contact_schema.dump(c))

    @app.route('/api/contacts/<int:contact_id>', methods=['DELETE'])
    def delete_contact(contact_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        c = Contact.query.get_or_404(contact_id)
        label = f"{c.first_name or ''} {c.last_name or ''}".strip() or c.email or f'#{c.id}'
        c.deleted_at = datetime.utcnow()
        db.session.commit()
        log_audit('contact_deleted', 'contact', contact_id, label)
        return jsonify({'deleted': True})

    @app.route('/api/contacts/<int:contact_id>/restore', methods=['POST'])
    def restore_contact(contact_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        c = Contact.query.get_or_404(contact_id)
        c.deleted_at = None
        db.session.commit()
        return jsonify({'restored': True})

    @app.route('/api/contacts/<int:contact_id>/purge', methods=['DELETE'])
    def purge_contact(contact_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        c = Contact.query.get_or_404(contact_id)
        Activity.query.filter_by(contact_id=c.id).delete()
        ContactNote.query.filter_by(contact_id=c.id).delete()
        db.session.delete(c)
        db.session.commit()
        return jsonify({'purged': True})

    @app.route('/api/contacts/<int:contact_id>/favorite', methods=['PUT'])
    def toggle_contact_favorite(contact_id):
        # Deliberately not run through update_contact()'s change-diffing --
        # starring something is a personal organizing action, not a data
        # edit worth cluttering the Audit Log over. Stored per-user (not on
        # Contact) so starring a contact only shows up on your own
        # favorites list, not everyone else's.
        Contact.query.get_or_404(contact_id)
        data = request.get_json(silent=True) or {}
        want = bool(data.get('is_favorite'))
        existing = ContactFavorite.query.filter_by(user_id=current_user.id, contact_id=contact_id).first()
        if want and not existing:
            db.session.add(ContactFavorite(user_id=current_user.id, contact_id=contact_id))
        elif not want and existing:
            db.session.delete(existing)
        db.session.commit()
        return jsonify({'id': contact_id, 'is_favorite': want})

    @app.route('/api/contacts', methods=['POST'])
    def create_contact():
        data = request.get_json() or {}
        email = (data.get('email') or '').strip() or None
        force = bool(data.get('force_create'))
        if email:
            existing = Contact.query.filter(func.lower(Contact.email) == email.lower()).first()
            if existing:
                return jsonify({'error': 'email exists', 'id': existing.id}), 409
        if not force:
            first_name = (data.get('first_name') or '').strip()
            last_name = (data.get('last_name') or '').strip()
            organization = (data.get('organization') or '').strip()
            if first_name and last_name and organization:
                possible_dup = Contact.query.filter(
                    func.lower(Contact.first_name) == first_name.lower(),
                    func.lower(Contact.last_name) == last_name.lower(),
                    func.lower(Contact.organization) == organization.lower(),
                ).first()
                if possible_dup:
                    return jsonify({
                        'warning': 'possible_duplicate',
                        'id': possible_dup.id,
                        'message': f'A contact named {first_name} {last_name} at {organization} already exists. Add anyway?',
                    }), 409
        c = Contact(
            email=email,
            first_name=data.get('first_name') or None,
            last_name=data.get('last_name') or None,
            organization=data.get('organization') or None,
            title=data.get('title') or None,
            industry=data.get('industry') or None,
            district=normalize_districts(data.get('district')),
            phone_office=data.get('phone_office') or None,
            phone_cell=data.get('phone_cell') or None,
            active=data.get('active') or None,
            lists=data.get('lists') or [],
            county=data.get('county') or None,
            notes=data.get('notes') or None,
            tag=data.get('tag') or None,
            data_complete=bool(data.get('data_complete')),
        )
        db.session.add(c)
        db.session.commit()
        label = f"{c.first_name or ''} {c.last_name or ''}".strip() or c.email or f'#{c.id}'
        log_audit('contact_created', 'contact', c.id, label)
        return jsonify(contact_schema.dump(c)), 201

    @app.route('/api/contacts/<int:contact_id>/activity', methods=['GET'])
    def list_contact_activity(contact_id):
        Contact.query.get_or_404(contact_id)
        rows = Activity.query.filter_by(contact_id=contact_id) \
            .order_by(Activity.contacted_on.desc(), Activity.created_at.desc()).all()
        return jsonify({'activity': [a.to_dict() for a in rows]})

    @app.route('/api/contacts/<int:contact_id>/activity', methods=['POST'])
    def create_contact_activity(contact_id):
        c = Contact.query.get_or_404(contact_id)
        data = request.get_json(silent=True) or {}
        summary = (data.get('summary') or '').strip()
        if not summary:
            return jsonify({'error': 'summary is required'}), 400
        a = Activity(
            contact_id=c.id,
            organization=c.organization,
            employee_name=current_user.display_name,
            channel=data.get('channel') or None,
            summary=summary,
            contacted_on=date.fromisoformat(data['contacted_on']) if data.get('contacted_on') else date.today(),
        )
        db.session.add(a)
        db.session.commit()
        return jsonify(a.to_dict()), 201

    @app.route('/api/contacts/<int:contact_id>/notes', methods=['GET'])
    def list_contact_notes(contact_id):
        c = Contact.query.get_or_404(contact_id)
        rows = ContactNote.query.filter_by(contact_id=contact_id)             .order_by(ContactNote.created_at.desc(), ContactNote.id.desc()).all()
        return jsonify({'imported': c.notes or None, 'notes': [n.to_dict() for n in rows]})

    @app.route('/api/contacts/<int:contact_id>/notes', methods=['POST'])
    def create_contact_note(contact_id):
        # Each save adds a new note signed with the user's name and the
        # date; nothing already written is changed.
        c = Contact.query.get_or_404(contact_id)
        body = ((request.get_json(silent=True) or {}).get('body') or '').strip()
        if not body:
            return jsonify({'error': 'note is empty'}), 400
        n = ContactNote(contact_id=c.id, user_id=current_user.id,
                        author_name=current_user.display_name or current_user.username, body=body)
        db.session.add(n)
        db.session.commit()
        return jsonify(n.to_dict()), 201

    @app.route('/api/contact-notes/<int:note_id>', methods=['DELETE'])
    def delete_contact_note(note_id):
        # Only the person who wrote a note (or an admin) can remove it.
        n = ContactNote.query.get_or_404(note_id)
        if n.user_id != current_user.id and not current_user.is_admin:
            return jsonify({'error': 'only the author or an admin can delete this note'}), 403
        db.session.delete(n)
        db.session.commit()
        return jsonify({'deleted': True})

    @app.route('/community-directory')
    @login_required
    def community_directory():
        # Shows every OutreachOrg (the same set as the main page's
        # Organizations view), grouped by category. Every category in
        # ORG_CATEGORIES gets a filter chip even with no orgs yet (e.g. a new
        # Community Stakeholders); the six civic categories come first, the
        # rest alphabetically, and orgs with no category go last.
        uncategorized = "Uncategorized"
        all_orgs = OutreachOrg.query.order_by(func.lower(OutreachOrg.organization)).all()
        grouped = {}
        for o in all_orgs:
            grouped.setdefault((o.tag or '').strip() or uncategorized, []).append(o)
        civic_tags = ordered_org_categories(t for t in grouped if t != uncategorized)
        if uncategorized in grouped:
            civic_tags.append(uncategorized)
        # Community Stakeholders is mostly council districts: show them in
        # one section per city.
        district_sections = group_by_city(grouped.get(DISTRICT_CATEGORY, []), filter_options.district_values())
        return render_template('community_directory.html',
            grouped=grouped,
            civic_tags=civic_tags,
            district_category=DISTRICT_CATEGORY,
            district_sections=district_sections,
            total=len(all_orgs),
        )

    @app.route('/organizations/<path:org_name>')
    @login_required
    def org_detail_page(org_name):
        # On Vercel the path reaches Flask still percent-encoded
        # ("Metroplex%20Organization..."), so the title showed %20 and no
        # contacts matched. Locally it's already decoded and unquote is a no-op.
        org_name = unquote(org_name)
        contacts = Contact.query.filter(
            org_members_clause([org_name.lower()]),
            Contact.deleted_at.is_(None)
        ).order_by(Contact.last_name, Contact.first_name).all()
        outreach = OutreachOrg.query.filter(
            func.lower(OutreachOrg.organization) == org_name.lower()
        ).first()
        activity = Activity.query.filter(
            func.lower(Activity.organization) == org_name.lower()
        ).order_by(Activity.contacted_on.desc(), Activity.created_at.desc()).limit(50).all()
        tags = list({c.tag for c in contacts if c.tag})
        avg_score = round(sum(c._score() for c in contacts) / len(contacts)) if contacts else 0
        return render_template('org_detail.html',
            org_name=org_name,
            contacts=contacts,
            outreach=outreach,
            activity=activity,
            tags=tags,
            avg_score=avg_score,
        )

    # --- Organization activity log API — Kadin Lee-Smith ---
    @app.route('/api/organizations/<organization>/activity', methods=['GET'])
    def list_org_activity(organization):
        organization = unquote(organization)  # see org_detail_page
        rows = Activity.query.filter(func.lower(Activity.organization) == organization.lower()) \
            .order_by(Activity.contacted_on.desc(), Activity.created_at.desc()).all()
        return jsonify({'activity': [a.to_dict() for a in rows]})

    @app.route('/api/organizations/<organization>/activity', methods=['POST'])
    def create_org_activity(organization):
        organization = unquote(organization)  # see org_detail_page
        data = request.get_json(silent=True) or {}
        summary = (data.get('summary') or '').strip()
        if not summary:
            return jsonify({'error': 'summary is required'}), 400
        a = Activity(
            contact_id=None,
            organization=organization,
            employee_name=current_user.display_name,
            channel=data.get('channel') or None,
            summary=summary,
            contacted_on=date.fromisoformat(data['contacted_on']) if data.get('contacted_on') else date.today(),
        )
        db.session.add(a)
        db.session.commit()
        return jsonify(a.to_dict()), 201

    @app.route('/api/activity/<int:activity_id>', methods=['DELETE'])
    def delete_activity(activity_id):
        a = Activity.query.get_or_404(activity_id)
        db.session.delete(a)
        db.session.commit()
        return jsonify({'ok': True})

    @app.route('/api/stats', methods=['GET'])
    def stats():
        total = Contact.query.count()
        incomplete = Contact.query.filter(contact_incomplete_clause()).count()
        organizations = OutreachOrg.query.count()
        groups = Group.query.count()
        complete_pct = round(100 * (total - incomplete) / total) if total else 0
        per_tag = db.session.query(Contact.tag, func.count(Contact.id)).group_by(Contact.tag).all()
        per_county = db.session.query(Contact.county, func.count(Contact.id)).group_by(Contact.county).all()
        return jsonify({
            'total': total,
            'incomplete': incomplete,
            'organizations': organizations,
            'groups': groups,
            'complete_pct': complete_pct,
            'by_tag': {k if k else '': v for k, v in per_tag},
            'by_county': {k if k else '': v for k, v in per_county}
        })

    @app.route('/api/contacts/facets', methods=['GET'])
    def contact_facets():
        # Counts shown next to each option in the filter sidebar. Like a
        # shopping site, each section's counts apply every OTHER active
        # filter but not its own -- so ticking "Dallas" doesn't make the
        # other counties all drop to 0, and the number next to an option is
        # how many contacts you'd have if you also ticked it.
        base = dict(
            q=request.args.get('q', type=str),
            tag=parse_multi_param('tag'),
            county=parse_multi_param('county'),
            industry=parse_multi_param('industry'),
            district=parse_multi_param('district'),
            followup=request.args.get('followup', type=str),
            favorites_only=request.args.get('favorites_only', type=str) in ('1', 'true', 'True'),
            show_deleted=request.args.get('show_deleted', type=str) in ('1', 'true', 'True'),
        )

        def query_without(*keys):
            kw = dict(base)
            for k in keys:
                kw[k] = False if k == 'favorites_only' else None
            return filtered_contacts_query(**kw)

        def grouped(column, without):
            q = query_without(without).with_entities(column, func.count(func.distinct(Contact.id))).group_by(column)
            return [(v, n) for v, n in q.all() if v]

        def split_counts(rows):
            # Tags and counties can hold several comma-separated values in
            # one field; a contact counts once toward each of its values.
            out, shown = {}, {}
            for value, n in rows:
                for part in {p.strip() for p in value.split(',') if p.strip()}:
                    key = part.lower()
                    shown.setdefault(key, part)
                    out[key] = out.get(key, 0) + n
            return {shown[k]: v for k, v in out.items()}

        followup = {}
        no_followup = dict(base, followup=None)
        for opt in ('never', '30', '60', '90'):
            followup[opt] = filtered_contacts_query(**dict(no_followup, followup=opt)).count()
        followup[''] = filtered_contacts_query(**no_followup).count()

        return jsonify({
            'total': filtered_contacts_query(**base).count(),
            'tags': split_counts(grouped(Contact.tag, 'tag')),
            'counties': split_counts(grouped(Contact.county, 'county')),
            'industries': dict(grouped(Contact.industry, 'industry')),
            'districts': split_counts(grouped(Contact.district, 'district')),
            'followup': followup,
            'favorites': filtered_contacts_query(**dict(base, favorites_only=True)).count(),
        })

    @app.route('/api/districts', methods=['GET'])
    def districts():
        return jsonify(filter_options.values('district'))

    @app.route('/api/industries', methods=['GET'])
    def industries():
        return jsonify(filter_options.values('industry'))

    # --- Admin > Filter Options: add / rename (or merge) / delete ---------
    def _filter_kind_or_404(kind):
        if kind not in filter_options.KINDS:
            abort(404)

    @app.route('/api/admin/filter-options/<kind>', methods=['GET'])
    def admin_list_filter_options(kind):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        _filter_kind_or_404(kind)
        return jsonify(filter_options.list_with_counts(kind))

    @app.route('/api/admin/filter-options/<kind>', methods=['POST'])
    def admin_add_filter_option(kind):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        _filter_kind_or_404(kind)
        try:
            value = filter_options.add(kind, (request.get_json(silent=True) or {}).get('value'))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        log_audit('filter_option_added', kind, entity_label=value)
        return jsonify({'value': value}), 201

    @app.route('/api/admin/filter-options/<kind>', methods=['PUT'])
    def admin_rename_filter_option(kind):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        _filter_kind_or_404(kind)
        data = request.get_json(silent=True) or {}
        try:
            result = filter_options.rename(kind, data.get('old'), data.get('new'))
        except LookupError as e:
            return jsonify({'error': str(e)}), 404
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        log_audit('filter_option_merged' if result['merged'] else 'filter_option_renamed', kind,
                  entity_label=result['value'], details={'old': data.get('old'), 'new': result['value'], 'contacts': result['contacts']})
        return jsonify(result)

    @app.route('/api/admin/filter-options/<kind>', methods=['DELETE'])
    def admin_delete_filter_option(kind):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        _filter_kind_or_404(kind)
        try:
            result = filter_options.delete(kind, (request.get_json(silent=True) or {}).get('value'))
        except LookupError as e:
            return jsonify({'error': str(e)}), 404
        log_audit('filter_option_deleted', kind, entity_label=result['value'], details={'contacts': result['contacts']})
        return jsonify(result)

    @app.route('/api/tags', methods=['GET'])
    def tags():
        # Each comma-separated value is its own option (imports can put
        # several in one field); duplicates differing only in case collapse.
        # Admins can add/rename/remove these in Admin > Filter Options.
        return jsonify(filter_options.values('tag'))

    @app.route('/api/contact-organizations', methods=['GET'])
    def contact_organizations():
        # Distinct organization names contacts belong to, for the
        # People-view "Organization" filter -- separate from OutreachOrg,
        # which backs the Organizations view's own category filter.
        orgs = [o[0] for o in db.session.query(Contact.organization).filter(
            Contact.organization.isnot(None), Contact.organization != '',
            Contact.deleted_at.is_(None),
        ).distinct().all()]
        return jsonify(sorted(orgs, key=str.lower))

    @app.route('/api/categories', methods=['GET'])
    def categories():
        # Categories map to tags with counts
        rows = db.session.query(Contact.tag, func.count(Contact.id)).group_by(Contact.tag).all()
        return jsonify([{'tag': r[0], 'count': r[1]} for r in rows])

    @app.route('/api/section-categories', methods=['GET'])
    def section_categories():
        # Categories for the Sections/outreach-checklist page (its own tag set,
        # separate from Contact.tag since the two sheets label categories differently).
        # Includes the standard categories even before any org uses them.
        return jsonify(ordered_org_categories(t for (t,) in db.session.query(OutreachOrg.tag).distinct().all()))

    @app.route('/api/section-stats', methods=['GET'])
    def section_stats():
        total = OutreachOrg.query.count()
        contact_orgs = set(
            (o[0] or '').lower() for o in db.session.query(Contact.organization).filter(Contact.organization != None).all()
        )
        org_names = db.session.query(OutreachOrg.organization).all()
        no_contact = sum(1 for o in org_names if o[0].lower() not in contact_orgs)
        return jsonify({'total': total, 'no_contact': no_contact})

    @app.route('/api/counties', methods=['GET'])
    def counties():
        # Contact.county can hold several comma-separated counties in one
        # string (e.g. "Dallas, Tarrant, Collin") -- split those apart so
        # each county name is offered exactly once in the filter, instead
        # of every distinct combination showing up as its own option.
        return jsonify(filter_options.values('county'))

    @app.route('/api/sections', methods=['GET'])
    def sections():
        """Organizations view: the outreach checklist (OutreachOrg: category,
        org, last-touched date, notes) cross-referenced against the live
        Contact table by organization name, returned as a flat paginated list
        (same shape as /api/contacts) with every matching contact at that
        organization -- not just one "primary" contact -- so coworkers who
        share an organization show up together.

        Supports optional filters: q (text), tag (category), county, page, limit.
        """
        q = request.args.get('q', type=str)
        tag_filter = parse_multi_param('tag')
        county = parse_multi_param('county')
        page = request.args.get('page', default=1, type=int)
        limit = request.args.get('limit', default=25, type=int)

        org_query = OutreachOrg.query
        if tag_filter:
            org_query = org_query.filter(OutreachOrg.tag.in_(tag_filter))
        if q:
            like = f"%{q}%"
            org_query = org_query.filter(or_(OutreachOrg.organization.ilike(like), OutreachOrg.tag.ilike(like), OutreachOrg.notes.ilike(like)))

        rows = org_query.order_by(OutreachOrg.tag, OutreachOrg.organization).all()

        # Fetch every relevant contact in one query and group by lowercased
        # organization name in Python, instead of issuing a query per
        # organization -- that N+1 pattern was the main reason this endpoint
        # felt slow/unresponsive with ~280 organizations.
        contacts_query = Contact.query
        county_clause = county_filter_clause(county)
        if county_clause is not None:
            contacts_query = contacts_query.filter(county_clause)
        contacts_by_org = {}
        for c in contacts_query.order_by(Contact.first_name, Contact.last_name).all():
            # A contact counts toward its company's organization and, if it
            # has one, its council district's organization.
            keys = {k.lower() for k in [c.organization, *split_districts(c.district)] if k}
            for k in keys:
                contacts_by_org.setdefault(k, []).append(c)

        items = []
        for org_row in rows:
            org = org_row.organization
            org_contacts = contacts_by_org.get(org.lower(), [])
            if county and not org_contacts:
                # no contacts in the requested county for this org; skip it
                continue
            items.append({
                'tag': org_row.tag or 'Other',
                'organization': org,
                'contact_count': len(org_contacts),
                'latest_updated': org_row.updated,
                'contacts': [{
                    'id': c.id,
                    'name': f"{c.first_name or ''} {c.last_name or ''}".strip(),
                    'title': c.title or '',
                    'email': c.email or '',
                    'phone_cell': c.phone_cell or '',
                    'phone_office': c.phone_office or '',
                } for c in org_contacts],
                'notes': org_row.notes or ''
            })

        # sort by last-touched date desc (untouched orgs sort last)
        items.sort(key=lambda it: it['latest_updated'] or date(1970, 1, 1), reverse=True)

        total = len(items)
        start = (page - 1) * limit
        page_items = items[start:start + limit]
        for it in page_items:
            it['latest_updated'] = it['latest_updated'].isoformat() if it['latest_updated'] else None

        return jsonify({'page': page, 'limit': limit, 'total': total, 'organizations': page_items})

    @app.route('/api/sections', methods=['POST'])
    def create_section():
        data = request.get_json() or {}
        organization = (data.get('organization') or '').strip()
        tag = (data.get('tag') or '').strip()
        if not organization:
            return jsonify({'error': 'organization name is required'}), 400
        existing = OutreachOrg.query.filter(
            func.lower(OutreachOrg.organization) == organization.lower(),
            func.lower(OutreachOrg.tag) == tag.lower(),
        ).first()
        if existing:
            return jsonify({'error': 'that organization already exists in this category', 'id': existing.id}), 409
        updated = None
        if data.get('updated'):
            try:
                updated = date.fromisoformat(data['updated'])
            except ValueError:
                return jsonify({'error': 'invalid updated date'}), 400
        o = OutreachOrg(
            tag=tag or 'Other',
            organization=organization,
            updated=updated,
            notes=(data.get('notes') or '').strip() or None,
        )
        db.session.add(o)
        db.session.commit()
        log_audit('organization_created', 'organization', o.id, o.organization)
        return jsonify(o.to_dict()), 201

    # --- Groups: hand-picked contact lists (e.g. "2026 Gala Invitees") ---
    @app.route('/api/groups', methods=['GET'])
    def list_groups():
        q = request.args.get('q', type=str)
        page = request.args.get('page', default=1, type=int)
        limit = request.args.get('limit', default=25, type=int)
        query = Group.query
        if q:
            like = f"%{q}%"
            query = query.filter(or_(Group.name.ilike(like), Group.description.ilike(like)))
        query = query.order_by(func.lower(Group.name))
        total = query.count()
        groups = query.offset((page - 1) * limit).limit(limit).all()
        return jsonify({'page': page, 'limit': limit, 'total': total, 'groups': [g.to_dict() for g in groups]})

    @app.route('/api/groups', methods=['POST'])
    def create_group():
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'campaign name is required'}), 400
        existing = Group.query.filter(func.lower(Group.name) == name.lower()).first()
        if existing:
            return jsonify({'error': 'a campaign with that name already exists', 'id': existing.id}), 409
        g = Group(
            name=name,
            description=(data.get('description') or '').strip() or None,
            contact_ids=[int(i) for i in (data.get('contact_ids') or [])],
            created_by_id=current_user.id,
        )
        db.session.add(g)
        db.session.commit()
        log_audit('group_created', 'group', g.id, g.name)
        return jsonify(g.to_dict()), 201

    @app.route('/api/groups/<int:group_id>', methods=['GET'])
    def get_group(group_id):
        g = Group.query.get_or_404(group_id)
        contact_ids = g.contact_ids or []
        contacts = Contact.query.filter(Contact.id.in_(contact_ids)).order_by(func.lower(Contact.first_name), func.lower(Contact.last_name)).all() if contact_ids else []
        d = g.to_dict()
        d['contacts'] = contacts_schema.dump(contacts)
        return jsonify(d)

    @app.route('/api/groups/<int:group_id>', methods=['PUT'])
    def update_group(group_id):
        g = Group.query.get_or_404(group_id)
        data = request.get_json() or {}
        if 'name' in data:
            name = (data.get('name') or '').strip()
            if not name:
                return jsonify({'error': 'campaign name is required'}), 400
            dupe = Group.query.filter(func.lower(Group.name) == name.lower(), Group.id != g.id).first()
            if dupe:
                return jsonify({'error': 'a campaign with that name already exists', 'id': dupe.id}), 409
            g.name = name
        if 'description' in data:
            g.description = (data.get('description') or '').strip() or None
        db.session.commit()
        log_audit('group_updated', 'group', g.id, g.name)
        return jsonify(g.to_dict())

    @app.route('/api/groups/<int:group_id>', methods=['DELETE'])
    def delete_group(group_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        g = Group.query.get_or_404(group_id)
        label = g.name
        db.session.delete(g)
        db.session.commit()
        log_audit('group_deleted', 'group', group_id, label)
        return jsonify({'deleted': True})

    @app.route('/api/groups/<int:group_id>/contacts', methods=['POST'])
    def add_group_contact(group_id):
        # Accepts either a single `contact_id` (the original one-at-a-time
        # add-member picker) or a `contact_ids` list (bulk "select contacts,
        # add them all to a group" action from the contacts table).
        g = Group.query.get_or_404(group_id)
        data = request.get_json() or {}
        new_ids = list(data.get('contact_ids') or [])
        if data.get('contact_id') is not None:
            new_ids.append(data.get('contact_id'))
        if not new_ids:
            return jsonify({'error': 'contact_id or contact_ids is required'}), 400
        valid_ids = {c.id for c in Contact.query.filter(Contact.id.in_(new_ids)).all()}
        if not valid_ids:
            return jsonify({'error': 'no matching contacts found'}), 404
        ids = list(g.contact_ids or [])
        changed = False
        for cid in valid_ids:
            if cid not in ids:
                ids.append(cid)
                changed = True
        if changed:
            g.contact_ids = ids
            db.session.commit()
        return jsonify(g.to_dict())

    @app.route('/api/groups/<int:group_id>/contacts/<int:contact_id>', methods=['DELETE'])
    def remove_group_contact(group_id, contact_id):
        g = Group.query.get_or_404(group_id)
        ids = [i for i in (g.contact_ids or []) if i != contact_id]
        g.contact_ids = ids
        db.session.commit()
        return jsonify(g.to_dict())

    # --- Archived Constant Contact groups — read-only, sourced from the
    # "Archived Constant Contact" import column rather than a real Group
    # row, so there's no create/edit/delete/add-member here, just a list
    # and a per-group member view. Groups are looked up by an ID derived
    # from the name, not the name itself: names contain "|", "&", "/" and
    # quotes, and on Vercel the URL path reaches Flask still percent-encoded,
    # so a name in the path never matched ("2020%20Influencers"). ---
    def archived_group_id(name):
        return hashlib.sha1(name.encode('utf-8')).hexdigest()[:16]

    def archived_group_summaries():
        rows = db.session.query(Contact.archived_constant_contact).filter(
            Contact.deleted_at.is_(None),
            Contact.archived_constant_contact.isnot(None),
        ).all()
        counts = {}
        for (names,) in rows:
            for name in (names or []):
                counts[name] = counts.get(name, 0) + 1
        groups = [{'id': archived_group_id(name), 'name': name, 'contact_count': count}
                  for name, count in counts.items()]
        groups.sort(key=lambda g: g['name'].lower())
        return groups

    # Admin-only, like the delete below: staff don't see the archived lists.
    @app.route('/api/archived-groups', methods=['GET'])
    def list_archived_groups():
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        return jsonify(archived_group_summaries())

    def _group_page(*, name, contacts, **extra):
        # Shared by real groups and archived lists: same layout as the
        # organization page (header, stat tiles, contact cards, sidebar).
        orgs = {}
        for c in contacts:
            if c.organization:
                orgs[c.organization] = orgs.get(c.organization, 0) + 1
        return render_template('group_detail.html',
            name=name,
            contacts=contacts,
            orgs=sorted(orgs.items(), key=lambda kv: (-kv[1], kv[0].lower())),
            avg_score=round(sum(c._score() for c in contacts) / len(contacts)) if contacts else 0,
            can_export=current_user.is_admin or current_user.can_export_contacts,
            # For the "Copy to Group / Organization" checklist.
            copy_people=[{
                'id': c.id,
                'name': ' '.join(p for p in (c.first_name, c.last_name) if p) or c.email or '(no name)',
                'detail': ' · '.join(p for p in (c.title, c.organization) if p),
            } for c in contacts],
            **extra,
        )

    @app.route('/groups/<int:group_id>')
    @login_required
    def group_detail_page(group_id):
        g = Group.query.get_or_404(group_id)
        ids = g.contact_ids or []
        contacts = Contact.query.filter(Contact.id.in_(ids), Contact.deleted_at.is_(None)) \
            .order_by(func.lower(Contact.last_name), func.lower(Contact.first_name)).all() if ids else []
        return _group_page(name=g.name, contacts=contacts, group=g, archived_id=None)

    @app.route('/archived-groups/<group_id>')
    @login_required
    def archived_group_page(group_id):
        if not current_user.is_admin:
            abort(403)
        name, contacts = None, []
        for c in Contact.query.filter(Contact.deleted_at.is_(None),
                                      Contact.archived_constant_contact.isnot(None)).all():
            for n in (c.archived_constant_contact or []):
                if archived_group_id(n) == group_id:
                    name = n
                    contacts.append(c)
                    break
        if name is None:
            abort(404)
        contacts.sort(key=lambda c: ((c.last_name or '').lower(), (c.first_name or '').lower()))
        return _group_page(name=name, contacts=contacts, group=None, archived_id=group_id)

    @app.route('/groups-directory')
    @login_required
    def groups_directory():
        # Card-grid page for groups, styled like /community-directory. Each
        # card opens the group's own page (/groups/<id>, /archived-groups/<id>).
        groups = Group.query.order_by(func.lower(Group.name)).all()
        members = set()
        for g in groups:
            members.update(g.contact_ids or [])
        archived = archived_group_summaries() if current_user.is_admin else []
        return render_template('groups_directory.html',
            groups=groups,
            archived=archived,
            member_total=len(members),
        )

    @app.route('/api/archived-groups/<group_id>', methods=['GET'])
    def get_archived_group(group_id):
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        contacts = Contact.query.filter(
            Contact.deleted_at.is_(None),
            Contact.archived_constant_contact.isnot(None),
        ).all()
        name, matched = None, []
        for c in contacts:
            for n in (c.archived_constant_contact or []):
                if archived_group_id(n) == group_id:
                    name = n
                    matched.append(c)
                    break
        if name is None:
            return jsonify({'error': 'campaign not found'}), 404
        matched.sort(key=lambda c: ((c.first_name or '').lower(), (c.last_name or '').lower()))
        return jsonify({'id': group_id, 'name': name, 'contact_count': len(matched),
                        'contacts': contacts_schema.dump(matched)})

    @app.route('/api/archived-groups/<group_id>', methods=['DELETE'])
    def delete_archived_group(group_id):
        # "Deleting" an archived group removes its name from every contact's
        # archived_constant_contact list (trashed contacts included, so it
        # doesn't reappear on restore). The contacts themselves stay.
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        name, changed = None, 0
        for c in Contact.query.filter(Contact.archived_constant_contact.isnot(None)).all():
            names = c.archived_constant_contact or []
            kept = [n for n in names if archived_group_id(n) != group_id]
            if len(kept) != len(names):
                name = next(n for n in names if archived_group_id(n) == group_id)
                c.archived_constant_contact = kept  # new list, so SQLAlchemy sees the change
                changed += 1
        if name is None:
            return jsonify({'error': 'campaign not found'}), 404
        db.session.commit()
        log_audit('archived_group_deleted', 'archived_group', None, name, {'contacts_updated': changed})
        return jsonify({'deleted': True, 'name': name, 'contacts_updated': changed})

    # --- Background file upload & import pipeline — Kadin Lee-Smith ---
    @app.route('/api/upload', methods=['POST'])
    def upload():
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        if 'file' not in request.files:
            return jsonify({'error': 'file is required (form field `file`)'}), 400
        f = request.files['file']
        file_bytes = f.read()
        filename = f.filename
        archive_missing = request.form.get('archive_missing') == '1'
        # "Add to" choices from the import dialog. add_contacts defaults to on
        # so a client that doesn't send it gets the normal import.
        form = request.form
        opts = {'add_to_crm': form.get('add_contacts', '1') == '1', 'user_id': current_user.id}
        if form.get('add_group') == '1':
            gid = (form.get('group_id') or '').strip()
            if gid:
                if not gid.isdigit() or db.session.get(Group, int(gid)) is None:
                    return jsonify({'error': 'selected campaign not found'}), 400
                opts['group_id'] = int(gid)
            elif (form.get('group_name') or '').strip():
                opts['group_name'] = form['group_name'].strip()[:256]
            else:
                return jsonify({'error': 'pick a campaign or enter a name for a new one'}), 400
        if form.get('add_org') == '1':
            org = (form.get('organization') or '').strip()[:256]
            if not org:
                return jsonify({'error': 'pick an organization or enter a name for a new one'}), 400
            opts['organization'] = org
            opts['org_category'] = (form.get('org_category') or '').strip()[:128] or None
        if not (opts['add_to_crm'] or 'group_id' in opts or 'group_name' in opts or 'organization' in opts):
            return jsonify({'error': 'choose at least one place to add the contacts'}), 400
        task_id = str(uuid_mod.uuid4())
        _upload_tasks[task_id] = {'status': 'running', 'progress': 0, 'result': None, 'error': None}
        # Vercel freezes the function once the response is sent (killing any
        # background thread) and status polls can land on a different
        # instance, so run the import inside the request and return the
        # result directly -- admin.js's doUpload() already handles a response
        # with no task_id.
        if os.environ.get('VERCEL'):
            _run_import_task(app, task_id, file_bytes, filename, archive_missing, opts)
            task = _upload_tasks.pop(task_id)
            if task['status'] == 'error':
                return jsonify({'error': task['error']}), 500
            return jsonify(task['result'])
        t = threading.Thread(
            target=_run_import_task,
            args=(app, task_id, file_bytes, filename, archive_missing, opts),
            daemon=True,
        )
        t.start()
        return jsonify({'task_id': task_id})

    @app.route('/api/upload/status/<task_id>')
    @login_required
    def upload_task_status(task_id):
        task = _upload_tasks.get(task_id)
        if not task:
            return jsonify({'error': 'task not found'}), 404
        return jsonify(task)

    @app.route('/api/upload/targets')
    @login_required
    def upload_targets():
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        return jsonify(_copy_targets())

    @app.route('/api/copy-targets')
    @login_required
    def copy_targets():
        # Same pickers for the "Copy to Group / Organization" dialog, which
        # every signed-in user can use (anyone can already edit contacts
        # and groups).
        return jsonify(_copy_targets())

    @app.route('/api/organizations/add-contacts', methods=['POST'])
    @login_required
    def add_contacts_to_organization():
        # Puts contacts into an Organizations-page org. A council district
        # org sets the contact's District (their company stays); any other
        # org becomes the contact's Company. A new org needs a category.
        data = request.get_json(silent=True) or {}
        name = (data.get('organization') or '').strip()
        ids = [i for i in (data.get('contact_ids') or []) if isinstance(i, int)]
        if not name:
            return jsonify({'error': 'Choose an organization.'}), 400
        if not ids:
            return jsonify({'error': 'Choose at least one contact.'}), 400
        district = normalize_district(name)
        created = False
        if district:
            name = district
        else:
            existing = OutreachOrg.query.filter(func.lower(OutreachOrg.organization) == name.lower()).first()
            if existing:
                name = existing.organization
            else:
                category = (data.get('category') or '').strip()
                if not category:
                    return jsonify({'error': 'Choose a category for the new organization.'}), 400
                db.session.add(OutreachOrg(tag=category, organization=name))
                created = True
        contacts = Contact.query.filter(Contact.id.in_(ids), Contact.deleted_at.is_(None)).all()
        if not contacts:
            return jsonify({'error': 'No matching contacts found.'}), 404
        updated = 0
        for c in contacts:
            if district:
                current = split_districts(c.district)
                if name.lower() not in {d.lower() for d in current}:
                    c.district = ', '.join(current + [name])   # added alongside any other districts
                    updated += 1
            elif c.organization != name:
                c.organization = name
                updated += 1
        db.session.commit()
        log_audit('contacts_added_to_organization', 'organization', entity_label=name,
                  details={'contacts': len(contacts), 'changed': updated, 'organization_created': created,
                           'field': 'district' if district else 'company'})
        return jsonify({'organization': name, 'organization_created': created,
                        'contacts': len(contacts), 'updated': updated,
                        'field': 'district' if district else 'company'})

    def _copy_targets():
        # Everything the "Add to" pickers need, unpaginated: every group,
        # the Organizations-page directory (OutreachOrg only -- not the
        # free-text company names on contacts) with each org's category,
        # and the categories offered for a new org.
        groups = [{'id': g.id, 'name': g.name, 'contact_count': len(g.contact_ids or [])}
                  for g in Group.query.order_by(func.lower(Group.name)).all()]
        orgs, seen = [], set()
        for o in OutreachOrg.query.order_by(func.lower(OutreachOrg.organization)).all():
            name = (o.organization or '').strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                orgs.append({'name': name, 'category': (o.tag or '').strip() or 'Uncategorized'})
        categories = ordered_org_categories(t for (t,) in db.session.query(OutreachOrg.tag).distinct().all())
        return {
            'groups': groups,
            'organizations': orgs,
            'org_categories': categories,
            'districts': filter_options.district_values(),
        }

    @app.route('/api/upload/preview', methods=['POST'])
    @login_required
    def upload_preview():
        if not current_user.is_admin:
            return jsonify({'error': 'admin only'}), 403
        if 'file' not in request.files:
            return jsonify({'error': 'file required'}), 400
        f = request.files['file']
        try:
            sheets = read_uploaded_file(f)
        except Exception as e:
            return jsonify({'error': str(e)}), 400

        from utils import clean_dataframe
        new_contacts, updated_contacts = [], []

        db.session.flush()
        all_existing = Contact.query.filter(Contact.deleted_at.is_(None)).all()
        by_email = {c.email.strip().lower(): c for c in all_existing if c.email}
        by_nameorg = {
            ((c.first_name or '').lower(), (c.last_name or '').lower(), (c.organization or '').lower()): c
            for c in all_existing if not c.email
        }

        FIELD_MAP = {
            'first_name': 'first_name', 'last_name': 'last_name', 'email': 'email',
            'organization': 'organization', 'title': 'title', 'tag': 'tag',
            'phone_office': 'phone_office', 'phone_cell': 'phone_cell',
            'county': 'county', 'notes': 'notes',
        }

        for df in sheets.values():
            if df is None or df.empty or not looks_like_contacts_sheet(df):
                continue
            for row in clean_dataframe(df):
                email = (row.get('email') or '').strip()
                fn = (row.get('first_name') or '').lower()
                ln = (row.get('last_name') or '').lower()
                org = (row.get('organization') or '').lower()
                existing = by_email.get(email.lower()) if email else by_nameorg.get((fn, ln, org))
                if existing is None:
                    new_contacts.append({
                        'name': f"{row.get('first_name','')} {row.get('last_name','')}".strip() or email or '(unnamed)',
                        'email': email or None,
                        'organization': row.get('organization'),
                        'tag': row.get('tag'),
                    })
                else:
                    changes = {}
                    for row_key, col in FIELD_MAP.items():
                        new_val = (row.get(row_key) or '').strip() or None
                        old_val = getattr(existing, col, None)
                        if new_val and new_val != old_val:
                            changes[col] = {'old': old_val, 'new': new_val}
                    if changes:
                        updated_contacts.append({
                            'id': existing.id,
                            'name': f"{existing.first_name or ''} {existing.last_name or ''}".strip() or existing.email,
                            'changes': changes,
                        })

        return jsonify({
            'new_count': len(new_contacts),
            'updated_count': len(updated_contacts),
            'new': new_contacts[:50],
            'updated': updated_contacts[:50],
        })

    @app.route('/api/export', methods=['GET'])
    @login_required
    def export():
        denied = _check_permission('can_export_contacts')
        if denied: return denied
        q = request.args.get('q', type=str)
        tag = parse_multi_param('tag')
        org_tag = parse_multi_param('org_tag')
        organization = parse_multi_param('organization')
        industry = parse_multi_param('industry')
        district = parse_multi_param('district')
        county = parse_multi_param('county')
        followup = request.args.get('followup', type=str)
        favorites_only = request.args.get('favorites_only', type=str) in ('1', 'true', 'True')
        contact_id = request.args.get('id', type=int)
        group_id = request.args.get('group_id', type=int)
        rows = filtered_contacts_query(q=q, tag=tag, org_tag=org_tag, organization=organization, industry=industry, county=county, contact_id=contact_id, group_id=group_id, followup=followup, favorites_only=favorites_only, district=district).order_by(func.lower(Contact.first_name), func.lower(Contact.last_name)).all()

        # stream CSV
        si = io.StringIO()
        writer = csv.writer(si)
        header = ['id','tag','organization','first_name','last_name','title','phone_office','phone_cell','email','added','active','lists','county','notes','data_complete']
        writer.writerow(header)
        for r in rows:
            writer.writerow([
                r.id, r.tag, r.organization, r.first_name, r.last_name, r.title,
                r.phone_office, r.phone_cell, r.email, r.added.isoformat() if r.added else '',
                r.active, (','.join(r.lists) if r.lists else ''), r.county, r.notes, int(bool(r.data_complete))
            ])
        si.seek(0)
        return send_file(io.BytesIO(si.getvalue().encode('utf-8')), mimetype='text/csv', as_attachment=True, download_name='contacts_export.csv')

    @app.route('/api/export/emails', methods=['GET'])
    @login_required
    def export_emails():
        denied = _check_permission('can_export_contacts')
        if denied: return denied
        """Flat, de-duplicated list of email addresses for the current filter,
        meant for pasting into the BCC field of a mass email."""
        q = request.args.get('q', type=str)
        tag = parse_multi_param('tag')
        org_tag = parse_multi_param('org_tag')
        organization = parse_multi_param('organization')
        industry = parse_multi_param('industry')
        district = parse_multi_param('district')
        county = parse_multi_param('county')
        followup = request.args.get('followup', type=str)
        favorites_only = request.args.get('favorites_only', type=str) in ('1', 'true', 'True')
        group_id = request.args.get('group_id', type=int)
        rows = filtered_contacts_query(q=q, tag=tag, org_tag=org_tag, organization=organization, industry=industry, county=county, group_id=group_id, followup=followup, favorites_only=favorites_only, district=district).all()

        emails = []
        seen = set()
        for r in rows:
            if not r.email:
                continue
            # some legacy records store multiple addresses separated by '|'
            for part in r.email.split('|'):
                addr = part.strip()
                if addr and addr.lower() not in seen:
                    seen.add(addr.lower())
                    emails.append(addr)

        return jsonify({'count': len(emails), 'emails': emails, 'joined': ', '.join(emails)})

    @app.route('/api/export/docx', methods=['GET'])
    @login_required
    def export_docx():
        denied = _check_permission('can_export_contacts')
        if denied: return denied
        from docx import Document

        q = request.args.get('q', type=str)
        tag = parse_multi_param('tag')
        org_tag = parse_multi_param('org_tag')
        organization = parse_multi_param('organization')
        industry = parse_multi_param('industry')
        district = parse_multi_param('district')
        county = parse_multi_param('county')
        followup = request.args.get('followup', type=str)
        favorites_only = request.args.get('favorites_only', type=str) in ('1', 'true', 'True')
        group_id = request.args.get('group_id', type=int)
        rows = filtered_contacts_query(q=q, tag=tag, org_tag=org_tag, organization=organization, industry=industry, county=county, group_id=group_id, followup=followup, favorites_only=favorites_only, district=district).order_by(Contact.organization, Contact.last_name).all()

        group = Group.query.get(group_id) if group_id else None
        doc = Document()
        title = group.name if group else (', '.join(tag) if tag else (', '.join(org_tag) if org_tag else 'Contacts'))
        doc.add_heading(title, level=1)
        doc.add_paragraph(f'{len(rows)} contact(s)')

        table = doc.add_table(rows=1, cols=5)
        table.style = 'Light Grid Accent 1'
        hdr = table.rows[0].cells
        hdr[0].text, hdr[1].text, hdr[2].text, hdr[3].text, hdr[4].text = 'Name', 'Title', 'Organization', 'Email', 'Phone'
        for r in rows:
            cells = table.add_row().cells
            cells[0].text = f"{r.first_name or ''} {r.last_name or ''}".strip()
            cells[1].text = r.title or ''
            cells[2].text = r.organization or ''
            cells[3].text = r.email or ''
            cells[4].text = r.phone_office or r.phone_cell or ''

        buf = io.BytesIO()
        doc.save(buf)
        buf.seek(0)
        safe_name = title.replace('/', '-').replace(' ', '_')
        return send_file(buf, mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                          as_attachment=True, download_name=f'{safe_name}_export.docx')

    # --- AI email drafting (Groq/LLaMA) — Kadin Lee-Smith ---
    @app.route('/api/draft-email', methods=['POST'])
    @login_required
    def draft_email():
        denied = _check_permission('can_draft_email')
        if denied: return denied
        from groq import Groq

        data = request.get_json(silent=True) or {}
        prompt = (data.get('prompt') or '').strip()
        if not prompt:
            return jsonify({'error': 'Describe the email you want to draft.'}), 400

        api_key = os.environ.get('GROQ_API_KEY')
        if not api_key:
            return jsonify({'error': 'GROQ_API_KEY is not configured on the server.'}), 500

        q = data.get('q')
        tag = data.get('tag')
        org_tag = data.get('org_tag')
        county = data.get('county')
        followup = data.get('followup')
        favorites_only = bool(data.get('favorites_only'))
        rows = filtered_contacts_query(q=q, tag=tag, org_tag=org_tag, county=county, followup=followup, favorites_only=favorites_only).all()
        orgs = sorted({r.organization for r in rows if r.organization})

        context_lines = [f"{len(rows)} recipient(s) in this group."]
        if tag:
            context_lines.append(f'Category/tag filter: {tag}.')
        if org_tag:
            context_lines.append(f'Organization category filter: {org_tag}.')
        if county:
            context_lines.append(f'County filter: {county}.')
        if q:
            context_lines.append(f'Search filter: "{q}".')
        if followup == 'never':
            context_lines.append("This group has never been contacted before -- this would be a first outreach, not a check-in.")
        elif followup:
            context_lines.append(f"This group hasn't been contacted in {followup}+ days -- consider a warmer, re-engaging tone rather than a routine update.")
        if orgs:
            sample = ', '.join(orgs[:8])
            context_lines.append(f'Sample organizations: {sample}{"..." if len(orgs) > 8 else "."}')

        case_study_block = ''
        case_study_id = data.get('case_study_id')
        if case_study_id:
            case_study = CaseStudy.query.get(case_study_id)
            if case_study:
                cs_lines = [f"Title: {case_study.title}"]
                if case_study.client:
                    cs_lines.append(f"Client: {case_study.client}")
                if case_study.sector:
                    cs_lines.append(f"Sector: {case_study.sector}")
                cs_text = '\n'.join(filter(None, [case_study.challenges, case_study.solution, case_study.results])) or case_study.extracted_text or ''
                if cs_text:
                    cs_lines.append(cs_text[:3000])
                case_study_block = (
                    "\n\nRelevant past case study you may draw on as a proof point if it "
                    "fits naturally -- use only what's given below, don't invent extra "
                    "detail beyond it:\n" + "\n".join(cs_lines)
                )

        system = (
            "You draft outreach emails for our organization, sent to community contacts "
            "(elected officials, organizations, clergy, chambers of commerce, etc). Write "
            "a complete, professional but warm email with a subject line and body, tailored "
            "to the recipient group described. Use \"[Name]\" as a placeholder for the "
            "individual recipient's name. Do not invent specific facts (dates, addresses, "
            "times) the user didn't provide -- use a placeholder like [DATE] or [LOCATION] "
            "instead. Output only the subject line and email body, no commentary."
        )
        user_message = "Recipient group:\n" + "\n".join(context_lines) + case_study_block + f"\n\nEmail request: {prompt}"

        try:
            client = Groq(api_key=api_key)
            response = client.chat.completions.create(
                model='llama-3.3-70b-versatile',
                max_tokens=1024,
                messages=[
                    {'role': 'system', 'content': system},
                    {'role': 'user', 'content': user_message},
                ],
            )
        except Exception as e:
            return jsonify({'error': str(e)}), 502

        draft = response.choices[0].message.content
        return jsonify({'draft': draft, 'recipient_count': len(rows)})

    # --- AI flyer image generator using Pillow — Kadin Lee-Smith ---
    @app.route('/api/flyer-bg-preview')
    def flyer_bg_preview():
        """Returns a small PNG thumbnail of a background style + color combination."""
        from PIL import Image, ImageDraw
        style  = request.args.get('style', 'diagonal')
        color  = request.args.get('color', 'maroon')
        w, h   = 160, 200
        _palettes = {
            'maroon':   {'top': (80, 10, 18),   'bottom': (18, 6, 8),    'accent': (160, 130, 70)},
            'burgundy': {'top': (90, 20, 48),   'bottom': (25, 3, 15),   'accent': (200, 150, 100)},
            'navy':     {'top': (10, 25, 80),   'bottom': (5, 5, 30),    'accent': (100, 160, 220)},
            'royal':    {'top': (26, 10, 110),  'bottom': (8, 3, 24),    'accent': (160, 126, 230)},
            'forest':   {'top': (15, 60, 30),   'bottom': (5, 18, 10),   'accent': (120, 180, 80)},
            'teal':     {'top': (10, 74, 70),   'bottom': (2, 20, 18),   'accent': (80, 200, 180)},
            'charcoal': {'top': (50, 50, 55),   'bottom': (15, 15, 18),  'accent': (180, 160, 120)},
            'slate':    {'top': (30, 46, 70),   'bottom': (8, 14, 24),   'accent': (100, 150, 200)},
            'copper':   {'top': (90, 40, 16),   'bottom': (30, 10, 4),   'accent': (200, 120, 70)},
            'plum':     {'top': (70, 16, 60),   'bottom': (20, 4, 16),   'accent': (200, 120, 180)},
        }
        palette     = _palettes.get(color, _palettes['maroon'])
        color_top   = palette['top']
        color_bot   = palette['bottom']
        color_acc   = palette['accent']
        img = Image.new('RGB', (w, h))
        px  = img.load()
        drw = ImageDraw.Draw(img, 'RGBA')

        if style == 'radial':
            cx, cy = w // 2, h // 2
            mx = ((cx**2 + cy**2) ** 0.5)
            for y in range(h):
                for x in range(w):
                    t = min(((x-cx)**2+(y-cy)**2)**0.5 / mx, 1.0)
                    px[x,y] = tuple(int(color_top[i]+(color_bot[i]-color_top[i])*t) for i in range(3))
            for r in range(int(min(w,h)*0.45), int(min(w,h)*0.30), -1):
                a = int(25*(r-min(w,h)*0.30)/(min(w,h)*0.15))
                drw.ellipse([cx-r,cy-r,cx+r,cy+r], outline=(*color_acc, max(0,a)), width=1)

        elif style == 'split':
            for y in range(h):
                for x in range(w):
                    px[x,y] = color_top if (x/w + y/h) < 1.0 else color_bot
            drw.line([(0,h),(w,0)], fill=(*color_acc,140), width=3)
            drw.ellipse([int(w*0.5),int(-h*0.1),int(w*1.15),int(h*0.5)], fill=(*color_acc,25))

        elif style == 'geometric':
            for y in range(h):
                for x in range(w):
                    px[x,y] = color_bot
            drw.polygon([(0,0),(int(w*0.65),0),(0,int(h*0.55))], fill=color_top)
            drw.rectangle([0,int(h*0.52),w,int(h*0.57)], fill=(*color_acc,190))
            for i in range(5):
                ox = int(w*0.62)+i*14
                drw.line([(ox,0),(ox+int(h*0.6),int(h*0.6))], fill=(*color_acc,50), width=2)

        elif style == 'horizontal':
            band = h // 3
            cols = [color_bot, color_top, color_bot]
            for y in range(h):
                c = cols[min(y//band,2)]
                for x in range(w):
                    px[x,y] = c
            drw.rectangle([0,band-2,w,band+2], fill=(*color_acc,210))
            drw.rectangle([0,band*2-2,w,band*2+2], fill=(*color_acc,210))
            for dy in range(band+12, band*2, 18):
                for dx in range(10, w, 18):
                    drw.ellipse([dx-2,dy-2,dx+2,dy+2], fill=(*color_acc,70))

        elif style == 'corner':
            for y in range(h):
                for x in range(w):
                    px[x,y] = color_bot
            rb = int(min(w,h)*0.85)
            drw.ellipse([w-rb,h-rb,w+rb,h+rb], fill=color_top)
            rm = int(min(w,h)*0.50)
            drw.ellipse([w-rm,h-rm,w+rm,h+rm], fill=(*color_acc,40))
            rs = int(min(w,h)*0.62)
            drw.ellipse([w-rs,h-rs,w+rs,h+rs], outline=(*color_acc,90), width=2)

        else:  # diagonal
            for y in range(h):
                for x in range(w):
                    t = x/w*0.35 + y/h*0.65
                    px[x,y] = tuple(int(color_top[i]+(color_bot[i]-color_top[i])*t) for i in range(3))
            cx2, cy2 = int(w*0.82), int(h*0.18)
            for r in range(int(min(w,h)*0.40), int(min(w,h)*0.28), -1):
                a = int(22*(r-min(w,h)*0.28)/(min(w,h)*0.12))
                drw.ellipse([cx2-r,cy2-r,cx2+r,cy2+r], outline=(*color_acc, max(0,a)), width=1)

        buf = io.BytesIO()
        img.save(buf, format='PNG')
        buf.seek(0)
        return send_file(buf, mimetype='image/png')

    @app.route('/api/generate-flyer', methods=['POST'])
    def generate_flyer():
        import json
        import base64
        from groq import Groq
        from PIL import Image, ImageDraw, ImageFont

        data = request.get_json(silent=True) or {}
        prompt = (data.get('prompt') or '').strip()
        fmt = data.get('format') if data.get('format') in ('square', 'portrait') else 'square'
        color_scheme  = data.get('color_scheme', 'maroon')
        bg_style      = data.get('bg_style', 'diagonal')
        logo_position = data.get('logo_position', 'top-left')
        text_layout   = data.get('text_layout', 'bottom-banner')
        if not prompt:
            return jsonify({'error': 'Describe what the post or flyer is about.'}), 400

        groq_key = os.environ.get('GROQ_API_KEY')
        if not groq_key:
            return jsonify({'error': 'GROQ_API_KEY is not configured on the server.'}), 500

        width, height = (1024, 1536) if fmt == 'portrait' else (1024, 1024)

        # Color palette definitions: each scheme has a top color, bottom color, and accent
        _palettes = {
            'maroon':   {'top': (80, 10, 18),   'bottom': (18, 6, 8),    'accent': (160, 130, 70)},
            'burgundy': {'top': (90, 20, 48),   'bottom': (25, 3, 15),   'accent': (200, 150, 100)},
            'navy':     {'top': (10, 25, 80),   'bottom': (5, 5, 30),    'accent': (100, 160, 220)},
            'royal':    {'top': (26, 10, 110),  'bottom': (8, 3, 24),    'accent': (160, 126, 230)},
            'forest':   {'top': (15, 60, 30),   'bottom': (5, 18, 10),   'accent': (120, 180, 80)},
            'teal':     {'top': (10, 74, 70),   'bottom': (2, 20, 18),   'accent': (80, 200, 180)},
            'charcoal': {'top': (50, 50, 55),   'bottom': (15, 15, 18),  'accent': (180, 160, 120)},
            'slate':    {'top': (30, 46, 70),   'bottom': (8, 14, 24),   'accent': (100, 150, 200)},
            'copper':   {'top': (90, 40, 16),   'bottom': (30, 10, 4),   'accent': (200, 120, 70)},
            'plum':     {'top': (70, 16, 60),   'bottom': (20, 4, 16),   'accent': (200, 120, 180)},
        }
        palette = _palettes.get(color_scheme, _palettes['maroon'])

        copy_system = (
            "You write short marketing copy for a single social media post or printed "
            "flyer image for our organization, a community/government-relations firm. "
            'Respond with ONLY valid JSON, no commentary or markdown fences, in this '
            'exact shape: {"headline": "...", "body": "..."}. The headline must be 3-7 '
            "words, punchy, no ending period. The body must be 1-2 short sentences, 25 "
            "words or fewer. Do not invent specific dates, addresses, or prices the user "
            "didn't provide -- use a placeholder like [DATE] if one seems needed."
        )
        raw_text = ''
        try:
            client = Groq(api_key=groq_key)
            copy_response = client.chat.completions.create(
                model='llama-3.3-70b-versatile',
                max_tokens=200,
                messages=[
                    {'role': 'system', 'content': copy_system},
                    {'role': 'user', 'content': prompt},
                ],
            )
            raw_text = copy_response.choices[0].message.content.strip()
            if raw_text.startswith('```'):
                raw_text = raw_text.strip('`')
                if raw_text.startswith('json'):
                    raw_text = raw_text[4:]
            parsed = json.loads(raw_text)
            headline = (parsed.get('headline') or '').strip() or 'CRM Platform'
            body = (parsed.get('body') or '').strip()
        except Exception as e:
            return jsonify({'error': f'Groq API error: {e}'}), 502
        except Exception:
            headline = raw_text[:60] or 'CRM Platform'
            body = ''

        # Build a clean background using the chosen palette and style.
        # All drawing is done with Pillow — no AI, no network call, no artifacts.
        color_top    = palette['top']
        color_bottom = palette['bottom']
        color_accent = palette['accent']

        base_img = Image.new('RGBA', (width, height))
        px = base_img.load()
        draw_bg = ImageDraw.Draw(base_img, 'RGBA')

        if bg_style == 'radial':
            # Spotlight: bright in the center, dark at the edges
            cx, cy = width // 2, height // 2
            max_dist = ((cx ** 2 + cy ** 2) ** 0.5)
            for y in range(height):
                for x in range(width):
                    dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
                    t = min(dist / max_dist, 1.0)
                    r = int(color_top[0] + (color_bottom[0] - color_top[0]) * t)
                    g = int(color_top[1] + (color_bottom[1] - color_top[1]) * t)
                    b = int(color_top[2] + (color_bottom[2] - color_top[2]) * t)
                    px[x, y] = (r, g, b, 255)
            # Soft accent glow ring at center
            for radius in range(int(min(width, height) * 0.45), int(min(width, height) * 0.35), -1):
                alpha = int(20 * (radius - min(width, height) * 0.35) / (min(width, height) * 0.10))
                draw_bg.ellipse([cx - radius, cy - radius, cx + radius, cy + radius],
                                outline=(*color_accent, max(0, alpha)), width=1)

        elif bg_style == 'split':
            # Bold diagonal split: top-right is accent-tinted, bottom-left is base dark
            for y in range(height):
                for x in range(width):
                    # Points above the diagonal line use the lighter top color
                    above = (x / width + y / height) < 1.0
                    c = color_top if above else color_bottom
                    px[x, y] = (*c, 255)
            # Accent line along the split
            draw_bg.line([(0, height), (width, 0)], fill=(*color_accent, 120), width=6)
            # Large accent circle in the lighter half
            draw_bg.ellipse([int(width * 0.55), int(-height * 0.1),
                             int(width * 1.1), int(height * 0.45)],
                            fill=(*color_accent, 18))

        elif bg_style == 'geometric':
            # Solid dark base with overlapping geometric shapes
            for y in range(height):
                for x in range(width):
                    px[x, y] = (*color_bottom, 255)
            # Large triangle top-left
            draw_bg.polygon([(0, 0), (int(width * 0.6), 0), (0, int(height * 0.55))],
                            fill=(*color_top, 255))
            # Accent rectangle bar
            draw_bg.rectangle([0, int(height * 0.52), width, int(height * 0.57)],
                              fill=(*color_accent, 180))
            # Accent diagonal lines (right side)
            for i in range(6):
                ox = int(width * 0.65) + i * 18
                draw_bg.line([(ox, 0), (ox + int(height * 0.6), int(height * 0.6))],
                             fill=(*color_accent, 40), width=3)

        elif bg_style == 'horizontal':
            # Three horizontal bands: dark / slightly lighter / dark
            band = height // 3
            colors = [color_bottom, color_top, color_bottom]
            for y in range(height):
                c = colors[min(y // band, 2)]
                for x in range(width):
                    px[x, y] = (*c, 255)
            # Accent divider lines between bands
            draw_bg.rectangle([0, band - 3, width, band + 3], fill=(*color_accent, 200))
            draw_bg.rectangle([0, band * 2 - 3, width, band * 2 + 3], fill=(*color_accent, 200))
            # Subtle dot grid in the middle band
            for dy in range(band + 20, band * 2, 28):
                for dx in range(20, width, 28):
                    draw_bg.ellipse([dx - 2, dy - 2, dx + 2, dy + 2],
                                    fill=(*color_accent, 60))

        elif bg_style == 'corner':
            # Dark base with a large filled accent quarter-circle in one corner
            for y in range(height):
                for x in range(width):
                    px[x, y] = (*color_bottom, 255)
            # Large soft accent circle anchored to bottom-right corner
            r_big = int(min(width, height) * 0.75)
            draw_bg.ellipse([width - r_big, height - r_big, width + r_big, height + r_big],
                            fill=(*color_top, 255))
            # Smaller accent ring
            r_mid = int(min(width, height) * 0.45)
            draw_bg.ellipse([width - r_mid, height - r_mid, width + r_mid, height + r_mid],
                            fill=(*color_accent, 35))
            # Thin accent outline ring
            r_sm = int(min(width, height) * 0.55)
            draw_bg.ellipse([width - r_sm, height - r_sm, width + r_sm, height + r_sm],
                            outline=(*color_accent, 80), width=3)

        else:  # diagonal (default)
            # Classic diagonal gradient top-left → bottom-right with circle accents
            for y in range(height):
                for x in range(width):
                    t = (x / width * 0.35 + y / height * 0.65)
                    r = int(color_top[0] + (color_bottom[0] - color_top[0]) * t)
                    g = int(color_top[1] + (color_bottom[1] - color_top[1]) * t)
                    b = int(color_top[2] + (color_bottom[2] - color_top[2]) * t)
                    px[x, y] = (r, g, b, 255)
            cx, cy = int(width * 0.82), int(height * 0.18)
            for radius in range(int(min(width, height) * 0.38), int(min(width, height) * 0.28), -1):
                alpha = int(18 * (1 - (radius - min(width, height) * 0.28) / (min(width, height) * 0.10)))
                draw_bg.ellipse([cx - radius, cy - radius, cx + radius, cy + radius],
                                outline=(*color_accent, max(0, alpha)), width=1)
            cx2, cy2 = int(width * 0.15), int(height * 0.80)
            for radius in range(int(min(width, height) * 0.28), int(min(width, height) * 0.18), -1):
                alpha = int(12 * (1 - (radius - min(width, height) * 0.18) / (min(width, height) * 0.10)))
                draw_bg.ellipse([cx2 - radius, cy2 - radius, cx2 + radius, cy2 + radius],
                                outline=(*color_accent, max(0, alpha)), width=1)

        raw_buf = io.BytesIO()
        base_img.convert('RGB').save(raw_buf, format='PNG')
        raw_b64 = base64.b64encode(raw_buf.getvalue()).decode('ascii')
        overlay = Image.new('RGBA', base_img.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        fonts_dir = os.path.join(os.path.dirname(__file__), 'static', 'fonts')
        headline_font = ImageFont.truetype(
            os.path.join(fonts_dir, 'ArchivoBlack-Regular.ttf'),
            56 if fmt == 'portrait' else 48,
        )
        body_font = ImageFont.truetype(os.path.join(fonts_dir, 'Inter-Variable.ttf'), 28)
        try:
            body_font.set_variation_by_name('Regular')
        except Exception:
            pass

        margin = 60

        def wrap_text(text, font, max_w):
            lines, cur = [], ''
            for word in text.split():
                trial = (cur + ' ' + word).strip()
                if draw.textlength(trial, font=font) <= max_w:
                    cur = trial
                else:
                    if cur:
                        lines.append(cur)
                    cur = word
            if cur:
                lines.append(cur)
            return lines

        # ── Text layout ──────────────────────────────────────────────────
        line_gap = 10
        if text_layout == 'centered':
            # Text block centered vertically and horizontally on the image
            max_width = width - margin * 2
            headline_lines = wrap_text(headline, headline_font, max_width)
            body_lines = wrap_text(body, body_font, max_width) if body else []
            headline_h = len(headline_lines) * (headline_font.size + line_gap)
            body_h = len(body_lines) * (body_font.size + 8) if body_lines else 0
            total_h = headline_h + (16 if body_lines else 0) + body_h
            # Semi-transparent dark panel behind the text for readability
            pad = 30
            panel_top = height // 2 - total_h // 2 - pad
            panel_bot = height // 2 + total_h // 2 + pad
            draw.rectangle([margin - pad, panel_top, width - margin + pad, panel_bot], fill=(0, 0, 0, 160))
            y = panel_top + pad
            for line in headline_lines:
                x = (width - draw.textlength(line, font=headline_font)) // 2
                draw.text((x, y), line, font=headline_font, fill=(255, 255, 255, 255))
                y += headline_font.size + line_gap
            y += 8
            for line in body_lines:
                x = (width - draw.textlength(line, font=body_font)) // 2
                draw.text((x, y), line, font=body_font, fill=(230, 230, 230, 255))
                y += body_font.size + 8

        elif text_layout == 'left-panel':
            # Vertical semi-transparent panel on the left third of the image
            panel_w = int(width * 0.42)
            draw.rectangle([0, 0, panel_w, height], fill=(0, 0, 0, 180))
            max_width = panel_w - margin - 20
            headline_lines = wrap_text(headline, headline_font, max_width)
            body_lines = wrap_text(body, body_font, max_width) if body else []
            headline_h = len(headline_lines) * (headline_font.size + line_gap)
            body_h = len(body_lines) * (body_font.size + 8) if body_lines else 0
            total_h = headline_h + (16 if body_lines else 0) + body_h
            y = (height - total_h) // 2
            for line in headline_lines:
                draw.text((margin, y), line, font=headline_font, fill=(255, 255, 255, 255))
                y += headline_font.size + line_gap
            y += 8
            for line in body_lines:
                draw.text((margin, y), line, font=body_font, fill=(230, 230, 230, 255))
                y += body_font.size + 8

        else:  # bottom-banner (default)
            max_width = width - margin * 2
            headline_lines = wrap_text(headline, headline_font, max_width)
            body_lines = wrap_text(body, body_font, max_width) if body else []
            headline_h = len(headline_lines) * (headline_font.size + line_gap)
            body_h = len(body_lines) * (body_font.size + 8) if body_lines else 0
            band_height = min(height, headline_h + body_h + 80)
            band_top = height - band_height
            draw.rectangle([0, band_top, width, height], fill=(0, 0, 0, 175))
            y = band_top + 36
            for line in headline_lines:
                draw.text((margin, y), line, font=headline_font, fill=(255, 255, 255, 255))
                y += headline_font.size + line_gap
            y += 8
            for line in body_lines:
                draw.text((margin, y), line, font=body_font, fill=(240, 240, 240, 255))
                y += body_font.size + 8

        # ── Logo placement ───────────────────────────────────────────────
        logo_path = os.path.join(os.path.dirname(__file__), 'static', 'img', 'logo.png')
        try:
            logo = Image.open(logo_path).convert('RGBA')
            logo_max_w = int(width * 0.28)
            logo_ratio = logo_max_w / logo.width
            logo_w = logo_max_w
            logo_h = int(logo.height * logo_ratio)
            logo = logo.resize((logo_w, logo_h), Image.LANCZOS)
            # Recolor all visible logo pixels to white so it shows clearly on dark backgrounds
            r, g, b, a = logo.split()
            white_logo = Image.merge('RGBA', (
                a.point(lambda x: 255 if x > 0 else 0),  # R channel = 255 where visible
                a.point(lambda x: 255 if x > 0 else 0),  # G channel = 255 where visible
                a.point(lambda x: 255 if x > 0 else 0),  # B channel = 255 where visible
                a,                                         # keep original alpha (transparency)
            ))
            if logo_position == 'top-center':
                logo_x = (width - logo_w) // 2
            elif logo_position == 'top-right':
                logo_x = width - logo_w - margin
            else:  # top-left (default)
                logo_x = margin
            overlay.paste(white_logo, (logo_x, margin), white_logo)
        except Exception:
            pass

        final = Image.alpha_composite(base_img, overlay).convert('RGB')
        buf = io.BytesIO()
        final.save(buf, format='PNG')
        final_b64 = base64.b64encode(buf.getvalue()).decode('ascii')

        return jsonify({
            'image': f'data:image/png;base64,{final_b64}',
            'raw_background': f'data:image/png;base64,{raw_b64}',
            'headline': headline,
            'body': body,
            'format': fmt,
        })

    # ------------------------------------------------------------------ #
    # Send Campaign                                                        #
    # ------------------------------------------------------------------ #

    def _text_to_html(text):
        """Plain-text body → minimal HTML paragraphs suitable for email."""
        paragraphs = text.split('\n\n')
        parts = []
        for p in paragraphs:
            p = p.strip()
            if p:
                parts.append(
                    f'<p style="margin:0 0 12px;line-height:1.6;">{p.replace(chr(10),"<br>")}</p>'
                )
        return (
            '<div style="font-family:Arial,Helvetica,sans-serif;max-width:600px;'
            'margin:0 auto;padding:16px;">'
            + ''.join(parts)
            + '</div>'
        )

    # ------------------------------------------------------------------ #
    # Tasks — written by Kadin Lee-Smith                                  #
    # ------------------------------------------------------------------ #

    def _task_urgency(task, today):
        if task.due_date is None:
            return 'no_date'
        if task.due_date < today:
            return 'overdue'
        if task.due_date == today:
            return 'today'
        return 'upcoming'

    @app.route('/api/tasks/count', methods=['GET'])
    def task_count():
        today = date.today()
        count = Task.query.filter(
            Task.created_by_id == current_user.id,
            Task.completed == False,
            Task.due_date != None,
            Task.due_date <= today,
        ).count()
        return jsonify({'count': count})

    @app.route('/api/tasks', methods=['GET'])
    def list_tasks():
        today = date.today()
        show_completed = request.args.get('completed', 'false').lower() == 'true'
        query = Task.query.filter_by(completed=show_completed, created_by_id=current_user.id)

        if show_completed:
            tasks = query.order_by(Task.completed_at.desc()).all()
        else:
            tasks = query.all()

            def sort_key(t):
                urgency = _task_urgency(t, today)
                order = {'overdue': 0, 'today': 1, 'upcoming': 2, 'no_date': 3}
                d = t.due_date or date.max
                return (order[urgency], d)

            tasks.sort(key=sort_key)

        result = []
        for t in tasks:
            d = t.to_dict()
            d['urgency'] = _task_urgency(t, today) if not t.completed else 'done'
            result.append(d)
        return jsonify({'tasks': result})

    @app.route('/api/contacts/<int:contact_id>/tasks', methods=['GET'])
    def contact_tasks(contact_id):
        Contact.query.get_or_404(contact_id)
        today = date.today()
        tasks = Task.query.filter_by(contact_id=contact_id).order_by(
            Task.completed.asc(), Task.due_date.asc()
        ).all()
        result = []
        for t in tasks:
            d = t.to_dict()
            d['urgency'] = _task_urgency(t, today) if not t.completed else 'done'
            result.append(d)
        return jsonify({'tasks': result})

    @app.route('/api/tasks', methods=['POST'])
    def create_task():
        data = request.get_json() or {}
        title = (data.get('title') or '').strip()
        if not title:
            return jsonify({'error': 'title required'}), 400
        due_date = None
        if data.get('due_date'):
            try:
                due_date = date.fromisoformat(data['due_date'])
            except ValueError:
                return jsonify({'error': 'invalid due_date'}), 400
        task = Task(
            contact_id=data.get('contact_id') or None,
            title=title,
            due_date=due_date,
            notes=(data.get('notes') or '').strip() or None,
            created_by_id=current_user.id,
        )
        db.session.add(task)
        db.session.commit()
        d = task.to_dict()
        today = date.today()
        d['urgency'] = _task_urgency(task, today)
        return jsonify(d), 201

    @app.route('/api/tasks/<int:task_id>', methods=['PATCH'])
    def update_task(task_id):
        task = Task.query.get_or_404(task_id)
        data = request.get_json() or {}
        if 'completed' in data:
            task.completed = bool(data['completed'])
            task.completed_at = datetime.utcnow() if task.completed else None
        if 'title' in data:
            title = (data['title'] or '').strip()
            if title:
                task.title = title
        if 'due_date' in data:
            if data['due_date']:
                try:
                    task.due_date = date.fromisoformat(data['due_date'])
                except ValueError:
                    return jsonify({'error': 'invalid due_date'}), 400
            else:
                task.due_date = None
        if 'notes' in data:
            task.notes = (data['notes'] or '').strip() or None
        db.session.commit()
        d = task.to_dict()
        today = date.today()
        d['urgency'] = _task_urgency(task, today) if not task.completed else 'done'
        return jsonify(d)

    @app.route('/api/tasks/<int:task_id>', methods=['DELETE'])
    def delete_task(task_id):
        task = Task.query.get_or_404(task_id)
        db.session.delete(task)
        db.session.commit()
        return '', 204

    # Pipeline                                                               #

    PIPELINE_STAGES = ['Lead', 'Engaged', 'Proposal', 'Client', 'Inactive']

    @app.route('/api/pipeline', methods=['GET'])
    @login_required
    def get_pipeline():
        contacts = Contact.query.filter(
            Contact.pipeline_stage.isnot(None)
        ).order_by(Contact.first_name, Contact.last_name).all()
        grouped = {s: [] for s in PIPELINE_STAGES}
        for c in contacts:
            stage = c.pipeline_stage
            if stage in grouped:
                grouped[stage].append({
                    'id': c.id,
                    'name': ' '.join(p for p in [c.first_name or '', c.last_name or ''] if p).strip() or c.organization or '(no name)',
                    'organization': c.organization,
                    'tag': c.tag,
                    'email': c.email,
                    'pipeline_stage': stage,
                })
        return jsonify({'stages': PIPELINE_STAGES, 'contacts': grouped})

    @app.route('/api/pipeline/<int:contact_id>', methods=['PATCH'])
    @login_required
    def update_pipeline_stage(contact_id):
        c = Contact.query.get_or_404(contact_id)
        data = request.get_json(force=True)
        stage = data.get('pipeline_stage')
        if stage is not None and stage not in PIPELINE_STAGES and stage != '':
            return jsonify({'error': 'invalid stage'}), 400
        c.pipeline_stage = stage if stage else None
        db.session.commit()
        log_audit('pipeline_stage_changed', 'contact', c.id,
                  f"{c.first_name or ''} {c.last_name or ''}".strip() or c.organization,
                  {'stage': stage})
        return jsonify({'ok': True, 'pipeline_stage': c.pipeline_stage})

    return app


# =============================================================================
# End of application — authored by Kadin Lee-Smith
# Built from scratch: Flask, SQLAlchemy, PostgreSQL, Jinja2, JavaScript
# =============================================================================
if __name__ == '__main__':
    app = create_app()
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5001)), threaded=True)
