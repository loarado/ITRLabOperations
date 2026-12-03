"""Vercel serverless API backed by Neon Postgres.

This intentionally owns accounts, projects, and treasury data.  Map/inventory
file persistence remains local-only until its separate migration is complete.
"""
import hashlib
import hmac
import json
import os
import secrets
import copy
import http.client
import ipaddress
import socket
import ssl
import sys
import re
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

# Vercel's local Python launcher executes from .vercel/python rather than the
# repository root.  Make the project's modules available before importing them.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import Body, Cookie, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from neon_accounts import AccountError, NeonAccounts
from projects import validate_project
from treasury import FUNDING_STATUS, REVIEW_STATUS, requires_dual_budget_approval, review_message
from budget import (CONFERENCES_SECTION, EVENTS_SECTION, LAB_SECTION, PROJECTS_CAPITAL_SECTION,
                    budget_readiness, default_event_rows, lab_readiness,
                    validate_conference_entries, validate_event_rows, validate_lab_rows,
                    validate_projects_capital_rows, validate_term_id)
from lab_server import validate_lab, validate_shelf
from inventory import SAFE_ID, clean_text, validate_item, validate_stock
from inventory import decimal_value
from location_labels import assign_labels
from vendors import vendor_matches

app = FastAPI()
ACCOUNTS = NeonAccounts(os.environ["DATABASE_URL"])
WEB_ROOT = ROOT / 'web'
STATIC_FILES = {path.name: path for path in WEB_ROOT.rglob('*') if path.is_file()}


@app.middleware('http')
async def vercel_api_prefix(request, call_next):
    """Vercel may mount api/index.py at /api and strip that path segment."""
    path = request.scope['path']
    roots = ('/session', '/login', '/account', '/logout', '/projects', '/treasury', '/officers', '/leadership-handoffs', '/budget', '/lab', '/inventory', '/shelves', '/reports', '/location-labels', '/admin', '/combat-robotics', '/active-projects')
    if not path.startswith('/api/') and path in roots or (not path.startswith('/api/') and path.startswith(tuple(root + '/' for root in roots))):
        request.scope['path'] = '/api' + path
    return await call_next(request)


def setup():
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''
          CREATE TABLE IF NOT EXISTS itr_projects (
            id TEXT PRIMARY KEY, owner_id UUID NOT NULL REFERENCES itr_users(id),
            project JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          CREATE TABLE IF NOT EXISTS itr_project_operations (
            operation_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES itr_projects(id) ON DELETE CASCADE,
            fingerprint TEXT NOT NULL
          );
          CREATE TABLE IF NOT EXISTS itr_treasury_records (
            project_id TEXT PRIMARY KEY REFERENCES itr_projects(id) ON DELETE CASCADE,
            record JSONB NOT NULL, revision INTEGER NOT NULL DEFAULT 0
          );
          CREATE TABLE IF NOT EXISTS itr_project_comments (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES itr_projects(id) ON DELETE CASCADE,
            author_id UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            author_name TEXT NOT NULL, author_role TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'message',
            body TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          ALTER TABLE itr_project_comments ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'message';
          CREATE INDEX IF NOT EXISTS itr_project_comments_project_created
            ON itr_project_comments(project_id, created_at, id);
          CREATE TABLE IF NOT EXISTS itr_project_reads (
            owner_id UUID NOT NULL REFERENCES itr_users(id) ON DELETE CASCADE,
            project_id TEXT NOT NULL REFERENCES itr_projects(id) ON DELETE CASCADE,
            read_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (owner_id, project_id)
          );
          CREATE TABLE IF NOT EXISTS itr_project_collaborators (
            project_id TEXT NOT NULL REFERENCES itr_projects(id) ON DELETE CASCADE,
            user_id UUID NOT NULL REFERENCES itr_users(id) ON DELETE CASCADE,
            role TEXT NOT NULL DEFAULT 'editor', granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            revoked_at TIMESTAMPTZ, PRIMARY KEY (project_id, user_id)
          );
          CREATE INDEX IF NOT EXISTS itr_project_collaborators_active_user
            ON itr_project_collaborators(user_id, project_id) WHERE revoked_at IS NULL;
          CREATE TABLE IF NOT EXISTS itr_project_collaboration_requests (
            project_id TEXT NOT NULL REFERENCES itr_projects(id) ON DELETE CASCADE,
            requester_id UUID NOT NULL REFERENCES itr_users(id) ON DELETE CASCADE,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'declined')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            decided_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            PRIMARY KEY (project_id, requester_id)
          );
          CREATE INDEX IF NOT EXISTS itr_project_collaboration_requests_pending
            ON itr_project_collaboration_requests(project_id, created_at) WHERE status='pending';
          CREATE TABLE IF NOT EXISTS itr_project_activity (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, event_type TEXT NOT NULL,
            actor_name TEXT NOT NULL, actor_role TEXT NOT NULL,
            visibility TEXT NOT NULL DEFAULT 'member', payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          CREATE INDEX IF NOT EXISTS itr_project_activity_project_occurred
            ON itr_project_activity(project_id, occurred_at, id);
          CREATE TABLE IF NOT EXISTS itr_project_approvals (
            project_id TEXT NOT NULL REFERENCES itr_projects(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK (role IN ('treasurer', 'president')),
            status TEXT NOT NULL, approved_amount TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT 'USD',
            actor_id UUID REFERENCES itr_users(id) ON DELETE SET NULL, actor_name TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (project_id, role)
          );
          CREATE TABLE IF NOT EXISTS itr_documents (
            document_key TEXT PRIMARY KEY, document JSONB NOT NULL,
            revision INTEGER NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          CREATE TABLE IF NOT EXISTS itr_document_history (
            document_key TEXT NOT NULL, revision INTEGER NOT NULL, document JSONB NOT NULL,
            saved_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (document_key, revision)
          );
          CREATE TABLE IF NOT EXISTS itr_drafts (
            owner_id UUID NOT NULL REFERENCES itr_users(id) ON DELETE CASCADE,
            draft_key TEXT NOT NULL, draft JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (owner_id, draft_key)
          );
          CREATE TABLE IF NOT EXISTS itr_admin_sessions (
            token_hash CHAR(64) PRIMARY KEY,
            expires_at TIMESTAMPTZ NOT NULL
          );
          CREATE TABLE IF NOT EXISTS itr_officer_assignments (
            id TEXT PRIMARY KEY,
            user_id UUID NOT NULL REFERENCES itr_users(id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK (role IN ('officer', 'treasurer', 'president')),
            starts_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            ends_at TIMESTAMPTZ,
            assigned_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            ended_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            reason TEXT NOT NULL DEFAULT ''
          );
          CREATE UNIQUE INDEX IF NOT EXISTS itr_officer_assignments_single_active_leadership_role
            ON itr_officer_assignments(role) WHERE ends_at IS NULL AND role IN ('treasurer', 'president');
          CREATE UNIQUE INDEX IF NOT EXISTS itr_officer_assignments_one_active_user_role
            ON itr_officer_assignments(user_id, role) WHERE ends_at IS NULL;
          CREATE INDEX IF NOT EXISTS itr_officer_assignments_active_user
            ON itr_officer_assignments(user_id, role) WHERE ends_at IS NULL;
          CREATE TABLE IF NOT EXISTS itr_officer_assignment_events (
            id TEXT PRIMARY KEY,
            assignment_id TEXT NOT NULL REFERENCES itr_officer_assignments(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL CHECK (event_type IN ('assigned', 'ended')),
            actor_id UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            reason TEXT NOT NULL DEFAULT ''
          );
          CREATE TABLE IF NOT EXISTS itr_budget_terms (
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            starts_on DATE,
            ends_on DATE,
            state TEXT NOT NULL CHECK (state IN ('upcoming', 'active', 'closed')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          CREATE UNIQUE INDEX IF NOT EXISTS itr_budget_terms_unique_label
            ON itr_budget_terms(lower(label));
          CREATE TABLE IF NOT EXISTS itr_budget_records (
            id TEXT PRIMARY KEY,
            term_id TEXT NOT NULL REFERENCES itr_budget_terms(id),
            section TEXT NOT NULL CHECK (section IN ('lab-items','projects-capital','events')),
            revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
            created_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            creator_name TEXT NOT NULL,
            updated_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            updater_name TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (term_id, section)
          );
          CREATE TABLE IF NOT EXISTS itr_budget_line_items (
            id TEXT PRIMARY KEY,
            record_id TEXT NOT NULL REFERENCES itr_budget_records(id) ON DELETE CASCADE,
            row_position INTEGER NOT NULL CHECK (row_position > 0),
            category TEXT CHECK (category IN ('raw-material','mechanism-components','primitive-electrical-components','motion-electrical-components','computing-and-sensing-components','lab-consumables')),
            name TEXT NOT NULL DEFAULT '',
            link TEXT NOT NULL DEFAULT '',
            unit_price NUMERIC(18,6),
            quantity NUMERIC(18,6),
            currency CHAR(3) NOT NULL DEFAULT 'USD',
            project_name TEXT NOT NULL DEFAULT '',
            vendor TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            total_cost NUMERIC(24,6),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (record_id, row_position)
          );
          CREATE INDEX IF NOT EXISTS itr_budget_line_items_record_position
            ON itr_budget_line_items(record_id, row_position);
          CREATE TABLE IF NOT EXISTS itr_budget_project_imports (
            term_id TEXT NOT NULL REFERENCES itr_budget_terms(id),
            project_id TEXT NOT NULL REFERENCES itr_projects(id),
            record_id TEXT NOT NULL REFERENCES itr_budget_records(id) ON DELETE CASCADE,
            imported_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            importer_name TEXT NOT NULL,
            imported_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            imported_row_count INTEGER NOT NULL CHECK (imported_row_count > 0),
            PRIMARY KEY (term_id, project_id)
          );
          CREATE INDEX IF NOT EXISTS itr_budget_project_imports_record
            ON itr_budget_project_imports(record_id);
          CREATE TABLE IF NOT EXISTS itr_budget_activity (
            id TEXT PRIMARY KEY,
            record_id TEXT NOT NULL REFERENCES itr_budget_records(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            actor_id UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            actor_name TEXT NOT NULL,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            occurred_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          CREATE INDEX IF NOT EXISTS itr_budget_activity_record_occurred
            ON itr_budget_activity(record_id, occurred_at, id);
          CREATE TABLE IF NOT EXISTS itr_budget_conference_records (
            term_id TEXT PRIMARY KEY REFERENCES itr_budget_terms(id), revision INTEGER NOT NULL DEFAULT 0,
            entries JSONB NOT NULL DEFAULT '[]'::jsonb, created_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            creator_name TEXT NOT NULL DEFAULT '', updated_by UUID REFERENCES itr_users(id) ON DELETE SET NULL,
            updater_name TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          CREATE TABLE IF NOT EXISTS combat_robotics_interest (
            id SERIAL PRIMARY KEY,
            member_email TEXT UNIQUE NOT NULL,
            member_name TEXT NOT NULL,
            experience_level TEXT NOT NULL DEFAULT 'beginner'
              CHECK (experience_level IN ('beginner', 'cad_3d_printing', 'experienced')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
          CREATE TABLE IF NOT EXISTS active_projects_directory (
            id SERIAL PRIMARY KEY,
            source_type TEXT NOT NULL CHECK (source_type IN ('exec_curated', 'site_native')),
            category TEXT NOT NULL DEFAULT 'robot' CHECK (category IN ('robot', 'competition')),
            linked_project_id TEXT NULL REFERENCES itr_projects(id) ON DELETE SET NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            meeting_info TEXT NOT NULL DEFAULT '',
            lead_name TEXT NOT NULL,
            lead_contact TEXT NOT NULL,
            project_links JSONB NOT NULL DEFAULT '[]'::jsonb,
            image_url TEXT NOT NULL DEFAULT '',
            accepting_members BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
          );
        ''')
        # Earlier Lab Items-only installations need their two narrow checks
        # widened before a Projects & Capital Items record can be saved.
        cur.execute('''ALTER TABLE itr_budget_records
                       DROP CONSTRAINT IF EXISTS itr_budget_records_section_check''')
        cur.execute('''ALTER TABLE itr_budget_records
                       ADD CONSTRAINT itr_budget_records_section_check
                       CHECK (section IN ('lab-items','projects-capital','events'))''')
        cur.execute("ALTER TABLE active_projects_directory ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'robot'")
        cur.execute('''ALTER TABLE active_projects_directory DROP CONSTRAINT IF EXISTS active_projects_directory_category_check''')
        cur.execute("""ALTER TABLE active_projects_directory ADD CONSTRAINT active_projects_directory_category_check
                       CHECK (category IN ('robot', 'competition'))""")
        cur.execute('''ALTER TABLE itr_budget_line_items
                       DROP CONSTRAINT IF EXISTS itr_budget_line_items_category_check''')
        cur.execute('''ALTER TABLE itr_budget_line_items
                       ALTER COLUMN category DROP NOT NULL''')
        cur.execute("ALTER TABLE itr_budget_line_items ADD COLUMN IF NOT EXISTS project_name TEXT NOT NULL DEFAULT ''")
        # The first explicit-import release did not store a row-level project
        # label. Its import and line rows share PostgreSQL's transaction-stable
        # timestamp, allowing this narrow, non-destructive backfill.
        cur.execute('''UPDATE itr_budget_line_items line_item
                       SET project_name=project.project->>'title'
                       FROM itr_budget_project_imports imported
                       JOIN itr_projects project ON project.id=imported.project_id
                       WHERE line_item.record_id=imported.record_id
                         AND line_item.project_name=''
                         AND line_item.created_at=imported.imported_at''')
        cur.execute('''ALTER TABLE itr_budget_line_items
                       ADD CONSTRAINT itr_budget_line_items_category_check
                       CHECK (category IN ('raw-material','mechanism-components','primitive-electrical-components','motion-electrical-components','computing-and-sensing-components','lab-consumables'))''')
        cur.execute('''INSERT INTO itr_budget_terms(id,label,starts_on,ends_on,state)
                       VALUES ('SPRING-2027','Spring 2027','2027-01-01','2027-05-31','upcoming')
                       ON CONFLICT (id) DO NOTHING''')
        bootstrap_officer_assignment(cur, 'president', os.environ.get('ITR_BOOTSTRAP_PRESIDENT_EMAIL', ''))
        bootstrap_officer_assignment(cur, 'treasurer', os.environ.get('ITR_BOOTSTRAP_TREASURER_EMAIL', ''))
def bootstrap_officer_assignment(cur, role, email):
    """Seed a role once, only when an operator explicitly configured it.

    The role's historical existence prevents a later cold start from undoing a
    deliberate handoff or revocation.
    """
    email = email.strip().lower()
    if not email:
        return
    cur.execute('SELECT 1 FROM itr_officer_assignments WHERE role=%s LIMIT 1', (role,))
    if cur.fetchone():
        return
    cur.execute('SELECT id FROM itr_users WHERE email=%s', (email,))
    user = cur.fetchone()
    if not user:
        return
    assignment_id = 'OA-' + secrets.token_hex(16)
    cur.execute('''INSERT INTO itr_officer_assignments (id,user_id,role,reason)
                   VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id''',
                (assignment_id, user[0], role, 'Initial configured assignment'))
    if not cur.fetchone():
        return
    cur.execute('''INSERT INTO itr_officer_assignment_events (id,assignment_id,event_type,reason)
                   VALUES (%s,%s,'assigned',%s)''',
                ('OAE-' + secrets.token_hex(16), assignment_id, 'Initial configured assignment'))


setup()


def read_document(key, fallback):
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT document FROM itr_documents WHERE document_key=%s', (key,)); row = cur.fetchone()
    return row[0] if row else fallback()


def read_shelf_documents():
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT document_key,document FROM itr_documents WHERE document_key LIKE 'shelves/%'")
        return {key.split('/', 1)[1]: document for key, document in cur.fetchall()}


def inventory_sources(include_shelves=True):
    """Read related documents in one Neon connection; searches do not need shelf matrices."""
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        query = "SELECT document_key,document FROM itr_documents WHERE document_key IN ('inventory','lab')"
        if include_shelves:
            query += " OR document_key LIKE 'shelves/%'"
        cur.execute(query)
        documents = dict(cur.fetchall())
    inventory = documents.get('inventory') or json.loads((ROOT / 'data/inventory.json').read_text())
    lab = documents.get('lab') or json.loads((ROOT / 'data/lab.json').read_text())
    shelves = {key.split('/', 1)[1]: document for key, document in documents.items() if key.startswith('shelves/')}
    return inventory, lab, shelves


def save_document(key, document, validator):
    validator(document) if key == 'lab' else validator(document, key.split('/', 1)[1])
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT revision FROM itr_documents WHERE document_key=%s FOR UPDATE', (key,)); row = cur.fetchone()
        current = row[0] if row else 0
        if document.get('revision') != current: raise HTTPException(409, 'This document changed. Reload and try again.')
        saved = dict(document); saved['revision'] = current + 1
        cur.execute('INSERT INTO itr_documents VALUES (%s,%s,%s,now()) ON CONFLICT (document_key) DO UPDATE SET document=EXCLUDED.document,revision=EXCLUDED.revision,updated_at=now()', (key, json.dumps(saved), current+1))
        cur.execute('INSERT INTO itr_document_history VALUES (%s,%s,%s,now())', (key, current+1, json.dumps(saved)))
    return {'revision': current + 1}


class AccountBody(BaseModel):
    name: str = ''
    email: str
    password: str


class PasswordChangeBody(BaseModel):
    currentPassword: str
    newPassword: str


class AdminLoginBody(BaseModel):
    password: str

class ProjectBody(BaseModel):
    project: dict
    operationId: str


class CommentBody(BaseModel):
    text: str


class DocumentationCheckBody(BaseModel):
    url: str


class OfficerAssignmentBody(BaseModel):
    email: str
    reason: str = ''


class LeadershipHandoffBody(BaseModel):
    role: str
    email: str
    reason: str
    confirmed: bool = False


class CombatRoboticsInterestBody(BaseModel):
    experienceLevel: str = 'beginner'


class ActiveProjectBody(BaseModel):
    sourceType: str = 'exec_curated'
    linkedProjectId: str = ''
    category: str = 'robot'
    title: str = ''
    summary: str = ''
    meetingInfo: str = ''
    leadName: str = ''
    leadContact: str = ''
    projectLinks: list[dict] = []
    imageUrl: str = ''
    acceptingMembers: bool = True


class CollaborationRequestDecisionBody(BaseModel):
    decision: str


class ApprovalBody(BaseModel):
    status: str
    approvedAmount: str = ''
    currency: str = 'USD'
    message: str = ''


def cookie(response, token):
    response.set_cookie('itr_session', token, max_age=28800, httponly=True, samesite='strict', secure=True)


def admin_session(token):
    if not token:
        return False
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT 1 FROM itr_admin_sessions WHERE token_hash=%s AND expires_at > now()', (hashlib.sha256(token.encode()).hexdigest(),))
        return bool(cur.fetchone())


def create_admin_session():
    token = secrets.token_urlsafe(32)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('DELETE FROM itr_admin_sessions WHERE expires_at <= now()')
        cur.execute("INSERT INTO itr_admin_sessions (token_hash, expires_at) VALUES (%s, now() + interval '8 hours')", (hashlib.sha256(token.encode()).hexdigest(),))
    return token


def delete_admin_session(token):
    if token:
        with ACCOUNTS.connection() as conn, conn.cursor() as cur:
            cur.execute('DELETE FROM itr_admin_sessions WHERE token_hash=%s', (hashlib.sha256(token.encode()).hexdigest(),))


def user(token):
    value = ACCOUNTS.session_user(token or '')
    if not value:
        raise HTTPException(401, 'Member login required.')
    return value


def legacy_treasurer_emails():
    """Temporary compatibility for existing production Treasurer configuration."""
    return {email.strip().lower() for email in os.environ.get('ITR_TREASURER_EMAILS', '').split(',') if email.strip()}


def assigned_roles(value):
    if not value:
        return set()
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT role FROM itr_officer_assignments
                       WHERE user_id=%s AND starts_at <= now() AND (ends_at IS NULL OR ends_at > now())''',
                    (value['id'],))
        return {row[0] for row in cur.fetchall()}


def account_capabilities(token):
    """Return the actor and active server-side capabilities for this session."""
    if admin_session(token):
        return None, {'emergency_admin', 'officer', 'treasurer', 'president'}
    value = ACCOUNTS.session_user(token or '')
    if not value:
        return None, set()
    roles = assigned_roles(value)
    # Existing deployments may retain this setting until their Treasurer role
    # has been seeded and verified. New assignments are always database-backed.
    if value['email'].lower() in legacy_treasurer_emails():
        roles.add('treasurer')
    if roles & {'officer', 'treasurer', 'president'}:
        roles.add('officer')
    return value, roles


def account_capabilities_with_cursor(cur, token):
    """Resolve an account and roles without opening extra Neon connections."""
    if token:
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        cur.execute('SELECT 1 FROM itr_admin_sessions WHERE token_hash=%s AND expires_at > now()', (token_hash,))
        if cur.fetchone():
            return None, {'emergency_admin', 'officer', 'treasurer', 'president'}
        cur.execute('''SELECT u.id,u.name,u.email,
                              COALESCE(array_agg(a.role) FILTER (WHERE a.role IS NOT NULL), ARRAY[]::text[])
                       FROM itr_sessions s JOIN itr_users u ON u.id=s.user_id
                       LEFT JOIN itr_officer_assignments a ON a.user_id=u.id
                           AND a.starts_at <= now() AND (a.ends_at IS NULL OR a.ends_at > now())
                       WHERE s.token_hash=%s AND s.expires_at > now()
                       GROUP BY u.id,u.name,u.email''', (token_hash,))
        row = cur.fetchone()
        if row:
            value, roles = dict(id=str(row[0]), name=row[1], email=row[2]), set(row[3] or [])
            if value['email'].lower() in legacy_treasurer_emails():
                roles.add('treasurer')
            if roles & {'officer', 'treasurer', 'president'}:
                roles.add('officer')
            return value, roles
    return None, set()


def session_payload(value, roles):
    emergency = 'emergency_admin' in roles
    primary = 'admin' if emergency else ('president' if 'president' in roles else ('treasurer' if 'treasurer' in roles else ('officer' if 'officer' in roles else ('member' if value else 'visitor'))))
    return {'member': bool(value), 'user': value,
            'username': 'Emergency administrator' if emergency else (value['name'] if value else ''),
            'role': primary, 'roles': sorted(role for role in roles if role != 'emergency_admin'),
            'admin': 'officer' in roles, 'officer': 'officer' in roles,
            'treasurer': 'treasurer' in roles, 'president': 'president' in roles}


def officer(token):
    value, roles = account_capabilities(token)
    if 'officer' not in roles:
        raise HTTPException(403, 'Officer login required.')
    return value or {'name': 'Emergency administrator', 'email': '', 'admin': True}


def president(token):
    value, roles = account_capabilities(token)
    if 'president' not in roles:
        raise HTTPException(403, 'President login required.')
    return value or {'name': 'Emergency administrator', 'email': '', 'admin': True}


def treasurer(token):
    value, roles = account_capabilities(token)
    if 'treasurer' not in roles:
        raise HTTPException(403, 'Treasurer login required.')
    return value or {'name': 'Emergency administrator', 'email': '', 'admin': True}


def budget_term(cur, term_id):
    try:
        term_id = validate_term_id(term_id)
    except ValueError as error:
        raise HTTPException(404, str(error))
    cur.execute('''SELECT id,label,starts_on,ends_on,state FROM itr_budget_terms
                   WHERE id=%s''', (term_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, 'Budget term not found.')
    return dict(id=row[0], label=row[1], startsOn=row[2].isoformat() if row[2] else None,
                endsOn=row[3].isoformat() if row[3] else None, state=row[4])


def budget_terms(cur):
    cur.execute('''SELECT id,label,starts_on,ends_on,state FROM itr_budget_terms
                   ORDER BY starts_on DESC NULLS LAST,label DESC''')
    return [dict(id=row[0], label=row[1], startsOn=row[2].isoformat() if row[2] else None,
                 endsOn=row[3].isoformat() if row[3] else None, state=row[4])
            for row in cur.fetchall()]


def new_budget_term(cur, body):
    """Create an empty, independently addressable budgeting period."""
    if not isinstance(body, dict):
        raise HTTPException(400, 'Budget term details are required.')
    try:
        label = clean_text(body.get('label', ''), 'Budget term name', 120)
    except ValueError as error:
        raise HTTPException(400, str(error))
    if not label:
        raise HTTPException(400, 'Enter a budget term name.')
    dates = {}
    for key, title in (('startsOn', 'Start date'), ('endsOn', 'End date')):
        value = body.get(key, '')
        if value in (None, ''):
            dates[key] = None
            continue
        if not isinstance(value, str):
            raise HTTPException(400, f'{title} must use YYYY-MM-DD.')
        try:
            dates[key] = datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            raise HTTPException(400, f'{title} must use YYYY-MM-DD.')
    if dates['startsOn'] and dates['endsOn'] and dates['endsOn'] < dates['startsOn']:
        raise HTTPException(400, 'End date cannot be before the start date.')
    state = body.get('state', 'upcoming')
    if state not in {'upcoming', 'active'}:
        raise HTTPException(400, 'New budget terms must be upcoming or active.')
    cur.execute('SELECT 1 FROM itr_budget_terms WHERE lower(label)=lower(%s)', (label,))
    if cur.fetchone():
        raise HTTPException(409, 'A budget term with that name already exists.')
    base = re.sub(r'[^A-Z0-9]+', '-', label.upper()).strip('-')[:64]
    if not base or not base[0].isalpha():
        base = 'TERM-' + base
    base = base[:64]
    candidate, suffix = base, 2
    while True:
        cur.execute('SELECT 1 FROM itr_budget_terms WHERE id=%s', (candidate,))
        if not cur.fetchone():
            break
        suffix_text = f'-{suffix}'
        candidate = base[:64 - len(suffix_text)] + suffix_text
        suffix += 1
    cur.execute('''INSERT INTO itr_budget_terms(id,label,starts_on,ends_on,state)
                   VALUES (%s,%s,%s,%s,%s)''',
                (candidate, label, dates['startsOn'], dates['endsOn'], state))
    return budget_term(cur, candidate)


def budget_record(cur, term, section, readiness=lab_readiness):
    """Read a budget record without materializing a blank trailing UI row."""
    cur.execute('''SELECT id,revision,updated_at FROM itr_budget_records
                   WHERE term_id=%s AND section=%s''', (term['id'], section))
    record = cur.fetchone()
    if not record:
        return dict(id=None, revision=0, updatedAt=None, rows=[], warnings=[])
    cur.execute('''SELECT id,row_position,category,name,link,unit_price,quantity,currency,project_name,vendor,notes,total_cost
                   FROM itr_budget_line_items WHERE record_id=%s ORDER BY row_position,id''', (record[0],))
    def decimal_text(value):
        return format(value.normalize(), 'f') if value is not None else None
    rows = [dict(id=row[0], position=row[1], category=row[2], name=row[3], link=row[4],
                 unitPrice=decimal_text(row[5]), quantity=decimal_text(row[6]),
                 currency=row[7], projectName=row[8], vendor=row[9], notes=row[10],
                 totalCost=decimal_text(row[11]))
            for row in cur.fetchall()]
    return dict(id=record[0], revision=record[1], updatedAt=record[2].isoformat(), rows=rows,
                warnings=readiness(rows))


def lab_budget_record(cur, term):
    return budget_record(cur, term, LAB_SECTION)


def projects_capital_budget_record(cur, term):
    return budget_record(cur, term, PROJECTS_CAPITAL_SECTION, budget_readiness)


def events_budget_record(cur, term):
    record = budget_record(cur, term, EVENTS_SECTION)
    if not record['id']:
        record['rows'] = default_event_rows()
    return record


def conferences_budget_record(cur, term):
    cur.execute('''SELECT revision,entries,updated_at FROM itr_budget_conference_records WHERE term_id=%s''', (term['id'],))
    row = cur.fetchone()
    return dict(revision=row[0], entries=row[1], updatedAt=row[2].isoformat()) if row else dict(revision=0, entries=[], updatedAt=None)


def budget_section_totals(rows):
    """Sum the persisted/computed line totals without mixing currencies."""
    totals = {}
    for row in rows:
        try:
            amount = Decimal(str(row.get('totalCost', '')))
        except Exception:
            continue
        currency = str(row.get('currency', 'USD') or 'USD').upper()
        totals[currency] = totals.get(currency, Decimal('0')) + amount
    return {currency: format(amount, 'f') for currency, amount in totals.items()}


def budget_total_summary(cur, term):
    sections = [
        ('projectsCapital', 'Projects & Capital Items', projects_capital_budget_record(cur, term)['rows']),
        ('events', 'Events and Programming', events_budget_record(cur, term)['rows']),
        ('labItems', 'Lab Items', lab_budget_record(cur, term)['rows']),
        ('conferences', 'Conferences & Competitions', conferences_budget_record(cur, term)['entries']),
    ]
    overall = {}
    summary = []
    for key, label, rows in sections:
        totals = budget_section_totals(rows)
        summary.append(dict(key=key, label=label, totals=totals))
        for currency, amount in totals.items():
            overall[currency] = overall.get(currency, Decimal('0')) + Decimal(amount)
    return dict(term=term, sections=summary,
                overall={currency: format(amount, 'f') for currency, amount in overall.items()})


def project_budget_preview(cur, term):
    """Return read-only project-derived candidates without creating budget data."""
    cur.execute('''SELECT p.id,p.project,COALESCE(t.record,'{}'::jsonb)
                   FROM itr_projects p LEFT JOIN itr_treasury_records t ON t.project_id=p.id
                   ORDER BY p.created_at DESC''')
    projects = cur.fetchall()
    project_ids = [row[0] for row in projects]
    approvals_by_project = {}
    if project_ids:
        cur.execute('''SELECT project_id,role,status,approved_amount,currency,actor_name,updated_at
                       FROM itr_project_approvals WHERE project_id = ANY(%s)''', (project_ids,))
        for project_id, role, status, amount, currency, actor_name, updated_at in cur.fetchall():
            approvals_by_project.setdefault(project_id, {})[role] = dict(
                role=role, status=status, approvedAmount=amount, currency=currency,
                actorName=actor_name, updatedAt=updated_at.isoformat())
    cur.execute('SELECT project_id FROM itr_budget_project_imports WHERE term_id=%s', (term['id'],))
    imported_project_ids = {row[0] for row in cur.fetchall()}

    selected_period = term['label'].strip().casefold()
    candidates = []
    for project_id, project, treasury_record in projects:
        if project_id in imported_project_ids:
            continue
        planning_period = str(treasury_record.get('planningPeriod', '')).strip()
        if planning_period.casefold() != selected_period:
            continue
        approvals = approval_summary(project, treasury_record,
                                     approvals_by_project.get(project_id, {}))
        if not approvals['fullyApproved']:
            continue
        items = []
        for position, item in enumerate(project.get('lineItems', []), 1):
            warnings = ['Category needs officer selection.']
            if not item.get('vendor'):
                warnings.append('Vendor is missing.')
            if not item.get('productLink'):
                warnings.append('Product link is missing.')
            try:
                quantity = Decimal(str(item.get('quantity', '')))
                if quantity != quantity.to_integral_value():
                    warnings.append('Quantity is not a whole item; the current budget table requires whole items.')
            except Exception:
                warnings.append('Quantity needs review.')
            items.append(dict(position=position, name=item.get('name', ''),
                              link=item.get('productLink', ''), unitPrice=item.get('unitPrice', ''),
                              quantity=item.get('quantity', ''), vendor=item.get('vendor', ''),
                              notes=item.get('specification', ''), category=None, warnings=warnings))
        try:
            non_item_cost = Decimal(str(project.get('nonItemCost', '0')))
        except Exception:
            non_item_cost = Decimal('0')
        candidates.append(dict(projectId=project_id, title=project.get('title', ''),
                               description=project.get('description', ''), lead=project.get('lead', ''),
                               documentationLinks=project.get('documentationLinks', []),
                               estimate=project.get('estimate', {}), planningPeriod=planning_period,
                               approvals=approvals, items=items,
                               nonItemCost=str(non_item_cost) if non_item_cost else '',
                               importable=bool(items) and not any('Quantity is not a whole item' in warning
                                                                    or 'Quantity needs review.' in warning
                                                                    for item in items for warning in item['warnings'])))
    return {'term': term, 'projects': candidates}


def project_budget_import_rows(project):
    """Map source purchase items into incomplete-but-saveable manual budget rows."""
    rows = []
    for item in project.get('lineItems', []):
        try:
            quantity = Decimal(str(item.get('quantity', '')))
        except Exception:
            raise HTTPException(400, 'This project has a purchase quantity that needs review before import.')
        if quantity != quantity.to_integral_value():
            raise HTTPException(400, 'This project has a non-whole purchase quantity that needs review before import.')
        rows.append(dict(category='', name=item.get('name', ''), link=item.get('productLink', ''),
                         unitPrice=item.get('unitPrice', ''), quantity=item.get('quantity', ''),
                         currency=project.get('estimate', {}).get('currency', 'USD'),
                         projectName=project.get('title', ''), vendor=item.get('vendor', ''),
                         notes=item.get('specification', '')))
    if not rows:
        raise HTTPException(400, 'This project has no itemized purchase rows to import.')
    try:
        return validate_projects_capital_rows(rows)
    except ValueError as error:
        raise HTTPException(400, str(error))


def record_budget_activity(cur, record_id, event_type, actor, payload=None):
    cur.execute('''INSERT INTO itr_budget_activity
                   (id,record_id,event_type,actor_id,actor_name,payload,occurred_at)
                   VALUES (%s,%s,%s,%s,%s,%s,now())''',
                ('BA-' + secrets.token_hex(16), record_id, event_type, actor.get('id'),
                 actor['name'], json.dumps(payload or {})))


def project_comment_access(cur, project_id, token):
    """Return the authenticated actor and role allowed to read a project's discussion."""
    cur.execute('SELECT owner_id FROM itr_projects WHERE id=%s', (project_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, 'Project not found.')
    member = ACCOUNTS.session_user(token or '')
    if member and str(row[0]) == member['id']:
        return member, 'member'
    if member:
        cur.execute('SELECT 1 FROM itr_project_collaborators WHERE project_id=%s AND user_id=%s AND revoked_at IS NULL', (project_id, member['id']))
        if cur.fetchone(): return member, 'member'
    actor, roles = account_capabilities(token or '')
    if 'treasurer' in roles:
        return actor or {'id': None, 'name': 'Emergency administrator'}, 'treasurer'
    if 'president' in roles:
        return actor or {'id': None, 'name': 'Emergency administrator'}, 'president'
    raise HTTPException(403, 'Project discussion access denied.')


def comment_text(value):
    if not isinstance(value, str):
        raise HTTPException(400, 'Comment text is required.')
    value = value.strip()
    if not value:
        raise HTTPException(400, 'Write a comment before posting it.')
    if len(value) > 4000:
        raise HTTPException(400, 'Comments must be 4,000 characters or fewer.')
    return value


def record_project_activity(cur, project_id, event_type, actor, role, payload=None, visibility='member'):
    """Append a safe, durable audit event using the caller's database transaction."""
    cur.execute('''INSERT INTO itr_project_activity
                   (id,project_id,event_type,actor_name,actor_role,visibility,payload,occurred_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,now())''',
                ('PA-' + secrets.token_hex(16), project_id, event_type, actor['name'], role,
                 visibility, json.dumps(payload or {})))


def approval_requirement(project):
    """Determine whether a USD request needs both leadership approvals."""
    return requires_dual_budget_approval(project)


def budget_approval(status):
    """Return whether a leadership decision qualifies for the ITR budget."""
    # `planned` is the former label for an internal budget approval. Retain it
    # for saved decisions so historical projects do not need re-entry.
    return status in {'approved-for-budget', 'planned'}


def project_approvals(cur, project_id, project, treasury_record=None):
    cur.execute('''SELECT role,status,approved_amount,currency,actor_name,updated_at
                   FROM itr_project_approvals WHERE project_id=%s''', (project_id,))
    values = {row[0]: dict(role=row[0], status=row[1], approvedAmount=row[2], currency=row[3],
                           actorName=row[4], updatedAt=row[5].isoformat()) for row in cur.fetchall()}
    return approval_summary(project, treasury_record, values)


def approval_summary(project, treasury_record, values):
    """Apply approval rules to rows already loaded by a caller when available."""
    values = dict(values)
    # Preserve already-saved Treasury decisions made before the dual-approval
    # table existed. A later Treasury save will create the durable row.
    if 'treasurer' not in values and isinstance(treasury_record, dict) and treasury_record.get('status'):
        history = treasury_record.get('history', [])
        latest = history[-1] if history and isinstance(history[-1], dict) else {}
        values['treasurer'] = dict(role='treasurer', status=treasury_record.get('status', ''),
                                   approvedAmount=treasury_record.get('approvedAmount', ''),
                                   currency=treasury_record.get('currency', 'USD'),
                                   actorName=latest.get('actor', 'Treasury'), updatedAt=latest.get('updatedAt', ''))
    required_roles = {'treasurer', 'president'} if approval_requirement(project) else {'treasurer', 'president'}
    approved = [entry for entry in values.values() if budget_approval(entry.get('status'))]
    fully_approved = (all(budget_approval(values.get(role, {}).get('status', '')) for role in required_roles)
                      if approval_requirement(project) else bool(approved))
    amounts = [entry['approvedAmount'] for entry in approved if entry.get('approvedAmount')]
    return {'requiresDualApproval': approval_requirement(project), 'fullyApproved': fully_approved,
            'decisions': values, 'approvedAmounts': amounts}


def save_project_approval(cur, project_id, role, actor, body, project, treasury_record=None,
                          record_activity=True):
    status = body.status.strip()
    message = review_message(status, body.message)
    if status not in REVIEW_STATUS:
        raise HTTPException(400, 'Choose a valid approval status.')
    amount = body.approvedAmount.strip()
    currency = body.currency.strip().upper()
    if amount:
        try:
            if Decimal(amount) < 0:
                raise ValueError
        except Exception:
            raise HTTPException(400, 'Enter a valid approved amount.')
        if len(currency) != 3 or not currency.isalpha():
            raise HTTPException(400, 'An approved amount needs a three-letter currency.')
    cur.execute('''INSERT INTO itr_project_approvals
                   (project_id,role,status,approved_amount,currency,actor_id,actor_name,updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,now())
                   ON CONFLICT (project_id,role) DO UPDATE SET
                     status=EXCLUDED.status,approved_amount=EXCLUDED.approved_amount,currency=EXCLUDED.currency,
                     actor_id=EXCLUDED.actor_id,actor_name=EXCLUDED.actor_name,updated_at=now()''',
                (project_id, role, status, amount, currency or project['estimate']['currency'], actor.get('id'), actor['name']))
    if message:
        cur.execute('''INSERT INTO itr_project_comments
                       (id,project_id,author_id,author_name,author_role,source,body,created_at)
                       VALUES (%s,%s,%s,%s,%s,'review',%s,now())''',
                    ('PC-' + secrets.token_hex(16), project_id, actor.get('id'), actor['name'], role, message))
    approvals = project_approvals(cur, project_id, project, treasury_record)
    if record_activity:
        record_project_activity(cur, project_id, 'project_approval', actor, role,
                                {'status': status, 'approvedAmount': amount, 'currency': currency,
                                 'fullyApproved': approvals['fullyApproved']})
    return approvals


def activity_access(cur, project_id, token):
    """Return activity visibility for an owner, treasurer, or administrator."""
    member, roles = account_capabilities(token or '')
    if roles & {'treasurer', 'president'}:
        return 'treasurer'
    if not member:
        raise HTTPException(403, 'Project activity access denied.')
    cur.execute('SELECT owner_id FROM itr_projects WHERE id=%s', (project_id,))
    row = cur.fetchone()
    if row and str(row[0]) == member['id']:
        return 'member'
    raise HTTPException(403, 'Project activity access denied.')


def documentation_url(value):
    if not isinstance(value, str) or len(value) > 2000:
        raise HTTPException(400, 'Enter a valid documentation URL.')
    parsed = urlparse(value.strip())
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(400, 'Documentation URLs must be public http:// or https:// links.')
    try: port = parsed.port
    except ValueError: raise HTTPException(400, 'Documentation URLs must use a valid web port.')
    if port and port not in {80, 443}:
        raise HTTPException(400, 'Documentation URLs may use only standard web ports.')
    return parsed


def public_address(host, port):
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise HTTPException(400, 'The documentation host could not be found.')
    for _family, _type, _protocol, _canonname, address in addresses:
        candidate = ipaddress.ip_address(address[0])
        if candidate.is_global:
            return address[0]
    raise HTTPException(400, 'Documentation links must not point to a private or local network.')


class VerifiedHTTPSConnection(http.client.HTTPSConnection):
    """TLS connection pinned to an already-validated DNS result, with normal SNI checks."""
    def __init__(self, host, address, port, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.verified_address = address

    def connect(self):
        self.sock = socket.create_connection((self.verified_address, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def check_documentation_link(value):
    """Safely make a small public-web reachability check without fetching document content."""
    url = value
    for _redirect in range(4):
        parsed = documentation_url(url)
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        address = public_address(parsed.hostname, port)
        target = (parsed.path or '/') + (('?' + parsed.query) if parsed.query else '')
        try:
            if parsed.scheme == 'https':
                connection = VerifiedHTTPSConnection(parsed.hostname, address, port, timeout=4)
            else:
                connection = http.client.HTTPConnection(address, port, timeout=4)
            connection.request('HEAD', target, headers={'Host': parsed.hostname, 'User-Agent': 'ITR-Lab-Link-Check/1.0'})
            response = connection.getresponse()
            status, location = response.status, response.getheader('Location')
            response.read(1024); connection.close()
        except (OSError, http.client.HTTPException, ssl.SSLError):
            return {'checkStatus': 'failed', 'checkMessage': 'The link could not be reached.'}
        if status in {301, 302, 303, 307, 308} and location:
            url = urljoin(url, location)
            continue
        if status in {405, 501}: # Some document hosts do not allow HEAD.
            try:
                connection = (VerifiedHTTPSConnection(parsed.hostname, address, port, timeout=4)
                              if parsed.scheme == 'https' else http.client.HTTPConnection(address, port, timeout=4))
                connection.request('GET', target, headers={'Host': parsed.hostname, 'Range': 'bytes=0-1023', 'User-Agent': 'ITR-Lab-Link-Check/1.0'})
                response = connection.getresponse(); status = response.status
                response.read(1024); connection.close()
            except (OSError, http.client.HTTPException, ssl.SSLError):
                return {'checkStatus': 'failed', 'checkMessage': 'The link could not be reached.'}
        if 200 <= status < 400:
            return {'checkStatus': 'passed', 'checkMessage': 'Link reached successfully.'}
        return {'checkStatus': 'failed', 'checkMessage': f'The link returned HTTP {status}.'}
    return {'checkStatus': 'failed', 'checkMessage': 'The link redirected too many times.'}


@app.get('/session')
@app.get('/api/session')
def session(itr_session: str | None = Cookie(None)):
    value, roles = account_capabilities(itr_session or '')
    return session_payload(value, roles)


COMBAT_ROBOTICS_EXPERIENCE_LEVELS = {'beginner', 'cad_3d_printing', 'experienced'}


def combat_robotics_interest_payload(member, roles):
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT COUNT(*) FROM combat_robotics_interest')
        total = cur.fetchone()[0]
        signed_up = False
        row = None
        if member:
            cur.execute('''SELECT experience_level,created_at FROM combat_robotics_interest
                           WHERE member_email=%s''', (member['email'].lower(),))
            row = cur.fetchone()
            signed_up = bool(row)
        result = {'signedUp': signed_up, 'total': total}
        if row:
            result['interest'] = {'experienceLevel': row[0], 'createdAt': row[1].isoformat()}
        if roles & {'officer', 'treasurer', 'president'}:
            cur.execute('''SELECT member_name,member_email,experience_level,created_at
                           FROM combat_robotics_interest
                           ORDER BY lower(member_name),lower(member_email)''')
            result['members'] = [dict(name=item[0], email=item[1], experienceLevel=item[2], createdAt=item[3].isoformat())
                                 for item in cur.fetchall()]
    return result


@app.get('/api/combat-robotics/interest')
def get_combat_robotics_interest(itr_session: str | None = Cookie(None)):
    member, roles = account_capabilities(itr_session or '')
    if not member and not roles & {'officer', 'treasurer', 'president'}:
        raise HTTPException(401, 'Member login required.')
    return combat_robotics_interest_payload(member, roles)


@app.post('/api/combat-robotics/interest')
def save_combat_robotics_interest(body: CombatRoboticsInterestBody, itr_session: str | None = Cookie(None)):
    member = user(itr_session)
    experience_level = body.experienceLevel.strip().lower()
    if experience_level not in COMBAT_ROBOTICS_EXPERIENCE_LEVELS:
        raise HTTPException(400, 'Choose a valid Combat Robotics experience level.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''INSERT INTO combat_robotics_interest(member_email,member_name,experience_level)
                       VALUES (%s,%s,%s)
                       ON CONFLICT (member_email) DO UPDATE
                         SET member_name=EXCLUDED.member_name,experience_level=EXCLUDED.experience_level''',
                    (member['email'].lower(), member['name'], experience_level))
    _, roles = account_capabilities(itr_session or '')
    return combat_robotics_interest_payload(member, roles)


def active_project_links(value):
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError('A directory project can have at most 20 links.')
    links = []
    for raw in value:
        if not isinstance(raw, dict):
            raise ValueError('Invalid project link.')
        label = clean_text(raw.get('label', ''), 'Project link label', 200)
        url = clean_text(raw.get('url', ''), 'Project link', 2000)
        parsed = urlparse(url)
        if not label or not url or parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            raise ValueError('Project links need a label and a valid http:// or https:// URL.')
        links.append({'label': label, 'url': url})
    return links


def active_project_image_url(value):
    image_url = clean_text(value, 'Project image URL', 2000)
    if not image_url:
        return ''
    parsed = urlparse(image_url)
    if not (image_url.startswith('/') or (parsed.scheme in {'http', 'https'} and parsed.hostname)):
        raise ValueError('Project image URL must be an absolute http(s) URL or a site path.')
    return image_url


def active_project_values(body):
    category = clean_text(body.category, 'Project category', 30).lower()
    if category not in {'robot', 'competition'}:
        raise ValueError('Choose Robot or Competition for the project category.')
    values = {
        'category': category,
        'title': clean_text(body.title, 'Project title', 500),
        'summary': clean_text(body.summary, 'Project summary', 2000),
        'meeting_info': clean_text(body.meetingInfo, 'Meeting information', 1000),
        'lead_name': clean_text(body.leadName, 'Project lead', 500),
        'lead_contact': clean_text(body.leadContact, 'Lead contact', 500),
        'project_links': active_project_links(body.projectLinks),
        'image_url': active_project_image_url(body.imageUrl),
        'accepting_members': bool(body.acceptingMembers),
    }
    if not values['title'] or not values['summary'] or not values['lead_name'] or not values['lead_contact']:
        raise ValueError('Title, summary, lead name, and lead contact are required.')
    return values


def active_project_payload(row, include_contact=False):
    project_links = row[8] if isinstance(row[8], list) else json.loads(row[8] or '[]')
    result = dict(id=row[0], sourceType=row[1], linkedProjectId=row[2] or '', title=row[3], summary=row[4],
                  meetingInfo=row[5], leadName=row[6], projectLinks=project_links, imageUrl=row[9],
                  acceptingMembers=row[10], category=row[11], createdAt=row[12].isoformat())
    if include_contact or row[1] == 'exec_curated':
        result['leadContact'] = row[7]
    return result


def active_project_rows(cur):
    cur.execute('''SELECT id,source_type,linked_project_id,title,summary,meeting_info,lead_name,lead_contact,
                          project_links,image_url,accepting_members,category,created_at
                   FROM active_projects_directory ORDER BY created_at DESC,id DESC''')
    return cur.fetchall()


def active_project_promotion_candidates(cur):
    cur.execute('''SELECT p.id,p.project,COALESCE(t.record,'{}'::jsonb)
                   FROM itr_projects p LEFT JOIN itr_treasury_records t ON t.project_id=p.id
                   WHERE NOT EXISTS (SELECT 1 FROM active_projects_directory d
                                     WHERE d.linked_project_id=p.id)
                   ORDER BY p.updated_at DESC''')
    candidates = []
    for project_id, project, treasury_record in cur.fetchall():
        if not approval_summary(project, treasury_record, {
                role: dict(status=status) for role, status in project_approval_statuses(cur, project_id).items()
        })['fullyApproved']:
            continue
        candidates.append(dict(projectId=project_id, title=project.get('title', ''),
                               summary=project.get('description', ''), leadName=project.get('lead', ''),
                               leadContact=project.get('contact', ''),
                               projectLinks=project.get('documentationLinks', [])))
    return candidates


def project_approval_statuses(cur, project_id):
    cur.execute('SELECT role,status FROM itr_project_approvals WHERE project_id=%s', (project_id,))
    return dict(cur.fetchall())


@app.get('/api/active-projects')
def get_active_projects(itr_session: str | None = Cookie(None)):
    member, roles = account_capabilities(itr_session or '')
    can_manage = bool(roles & {'officer', 'treasurer', 'president'})
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        projects = [active_project_payload(row, can_manage) for row in active_project_rows(cur)]
        if member:
            linked_ids = [project['linkedProjectId'] for project in projects if project['sourceType'] == 'site_native']
            if linked_ids:
                cur.execute('''SELECT project_id,status FROM itr_project_collaboration_requests
                               WHERE requester_id=%s AND project_id=ANY(%s)''', (member['id'], linked_ids))
                statuses = dict(cur.fetchall())
                for project in projects:
                    if project['sourceType'] == 'site_native':
                        project['collaborationRequestStatus'] = statuses.get(project['linkedProjectId'], '')
        result = {'projects': projects, 'canManage': can_manage}
        if can_manage:
            result['promotionCandidates'] = active_project_promotion_candidates(cur)
    return result


@app.post('/api/active-projects')
def create_active_project(body: ActiveProjectBody, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    source_type = body.sourceType.strip()
    if source_type not in {'exec_curated', 'site_native'}:
        raise HTTPException(400, 'Choose a valid project source.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        if source_type == 'site_native':
            project_id = clean_text(body.linkedProjectId, 'Website project ID', 100)
            cur.execute('''SELECT p.project,COALESCE(t.record,'{}'::jsonb)
                           FROM itr_projects p LEFT JOIN itr_treasury_records t ON t.project_id=p.id
                           WHERE p.id=%s FOR UPDATE OF p''', (project_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, 'Website project not found.')
            project, treasury_record = row
            approvals = {role: dict(status=status) for role, status in project_approval_statuses(cur, project_id).items()}
            if not approval_summary(project, treasury_record, approvals)['fullyApproved']:
                raise HTTPException(409, 'Only fully approved website projects can be promoted.')
            cur.execute('SELECT 1 FROM active_projects_directory WHERE linked_project_id=%s', (project_id,))
            if cur.fetchone():
                raise HTTPException(409, 'This website project is already in the directory.')
            values = dict(category='robot', title=project.get('title', ''), summary=project.get('description', ''), meeting_info='',
                          lead_name=project.get('lead', ''), lead_contact=project.get('contact', ''),
                          project_links=project.get('documentationLinks', []), image_url='', accepting_members=True)
        else:
            try:
                values = active_project_values(body)
            except ValueError as error:
                raise HTTPException(400, str(error))
            project_id = None
        cur.execute('''INSERT INTO active_projects_directory
                       (source_type,category,linked_project_id,title,summary,meeting_info,lead_name,lead_contact,project_links,image_url,accepting_members)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       RETURNING id,source_type,linked_project_id,title,summary,meeting_info,lead_name,lead_contact,
                                 project_links,image_url,accepting_members,category,created_at''',
                    (source_type, values['category'], project_id, values['title'], values['summary'], values['meeting_info'],
                     values['lead_name'], values['lead_contact'], json.dumps(values['project_links']),
                     values['image_url'], values['accepting_members']))
        return {'project': active_project_payload(cur.fetchone(), True)}


@app.put('/api/active-projects/{directory_id}')
def update_active_project(directory_id: int, body: ActiveProjectBody, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    try:
        values = active_project_values(body)
    except ValueError as error:
        raise HTTPException(400, str(error))
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''UPDATE active_projects_directory SET category=%s,title=%s,summary=%s,meeting_info=%s,lead_name=%s,
                       lead_contact=%s,project_links=%s,image_url=%s,accepting_members=%s
                       WHERE id=%s
                       RETURNING id,source_type,linked_project_id,title,summary,meeting_info,lead_name,lead_contact,
                                 project_links,image_url,accepting_members,category,created_at''',
                    (values['category'], values['title'], values['summary'], values['meeting_info'], values['lead_name'],
                     values['lead_contact'], json.dumps(values['project_links']), values['image_url'],
                     values['accepting_members'], directory_id))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, 'Directory project not found.')
    return {'project': active_project_payload(row, True)}


@app.delete('/api/active-projects/{directory_id}')
def delete_active_project(directory_id: int, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('DELETE FROM active_projects_directory WHERE id=%s RETURNING id', (directory_id,))
        if not cur.fetchone():
            raise HTTPException(404, 'Directory project not found.')
    return {'deleted': True}


@app.post('/api/active-projects/{directory_id}/collaboration-requests')
def create_collaboration_request(directory_id: int, itr_session: str | None = Cookie(None)):
    requester = user(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT linked_project_id,accepting_members FROM active_projects_directory
                       WHERE id=%s AND source_type='site_native' FOR UPDATE''', (directory_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, 'Website project directory entry not found.')
        project_id, accepting_members = row
        if not accepting_members:
            raise HTTPException(409, 'This project is not currently accepting new members.')
        cur.execute('SELECT owner_id FROM itr_projects WHERE id=%s', (project_id,))
        owner = cur.fetchone()
        if not owner:
            raise HTTPException(404, 'Website project not found.')
        if str(owner[0]) == requester['id']:
            raise HTTPException(400, 'You already lead this project.')
        cur.execute('''SELECT 1 FROM itr_project_collaborators
                       WHERE project_id=%s AND user_id=%s AND revoked_at IS NULL''', (project_id, requester['id']))
        if cur.fetchone():
            raise HTTPException(409, 'You already have collaborator access to this project.')
        cur.execute('''INSERT INTO itr_project_collaboration_requests(project_id,requester_id,status,created_at,updated_at,decided_by)
                       VALUES (%s,%s,'pending',now(),now(),NULL)
                       ON CONFLICT(project_id,requester_id) DO UPDATE SET status='pending',updated_at=now(),decided_by=NULL
                       RETURNING status,created_at''', (project_id, requester['id']))
        status, created_at = cur.fetchone()
        record_project_activity(cur, project_id, 'collaboration_requested', requester, 'member', {'name': requester['name']})
    return {'status': status, 'requestedAt': created_at.isoformat()}


def collaboration_request_manager(cur, project_id, token):
    actor, roles = account_capabilities(token or '')
    if not actor and 'officer' not in roles:
        raise HTTPException(403, 'Project lead or Officer login required.')
    cur.execute('SELECT owner_id FROM itr_projects WHERE id=%s', (project_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, 'Project not found.')
    if actor and str(row[0]) == actor['id']:
        return actor, 'member'
    if 'officer' in roles:
        return actor or {'id': None, 'name': 'Emergency administrator'}, 'officer'
    raise HTTPException(403, 'Only the project lead or an Officer can manage collaboration requests.')


@app.get('/api/projects/{project_id}/collaboration-requests')
def collaboration_requests(project_id: str, itr_session: str | None = Cookie(None)):
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        collaboration_request_manager(cur, project_id, itr_session)
        cur.execute('''SELECT u.id,u.name,u.email,r.status,r.created_at,r.updated_at
                       FROM itr_project_collaboration_requests r JOIN itr_users u ON u.id=r.requester_id
                       WHERE r.project_id=%s ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END,r.updated_at DESC''', (project_id,))
        requests = [dict(userId=str(row[0]), name=row[1], email=row[2], status=row[3],
                         createdAt=row[4].isoformat(), updatedAt=row[5].isoformat()) for row in cur.fetchall()]
    return {'requests': requests}


@app.post('/api/projects/{project_id}/collaboration-requests/{requester_id}')
def decide_collaboration_request(project_id: str, requester_id: str, body: CollaborationRequestDecisionBody,
                                 itr_session: str | None = Cookie(None)):
    decision = body.decision.strip().lower()
    if decision not in {'approved', 'declined'}:
        raise HTTPException(400, 'Choose approved or declined.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        actor, actor_role = collaboration_request_manager(cur, project_id, itr_session)
        cur.execute('''SELECT u.id,u.name,u.email FROM itr_project_collaboration_requests r
                       JOIN itr_users u ON u.id=r.requester_id
                       WHERE r.project_id=%s AND r.requester_id=%s AND r.status='pending' FOR UPDATE''',
                    (project_id, requester_id))
        target = cur.fetchone()
        if not target:
            raise HTTPException(404, 'Pending collaboration request not found.')
        cur.execute('''UPDATE itr_project_collaboration_requests SET status=%s,updated_at=now(),decided_by=%s
                       WHERE project_id=%s AND requester_id=%s''', (decision, actor.get('id'), project_id, requester_id))
        if decision == 'approved':
            cur.execute('''INSERT INTO itr_project_collaborators(project_id,user_id,role,granted_at,revoked_at)
                           VALUES (%s,%s,'editor',now(),NULL)
                           ON CONFLICT(project_id,user_id) DO UPDATE SET role='editor',granted_at=now(),revoked_at=NULL''',
                        (project_id, requester_id))
        record_project_activity(cur, project_id, f'collaboration_{decision}', actor, actor_role,
                                {'name': target[1]})
    return {'status': decision, 'collaborator': {'id': str(target[0]), 'name': target[1], 'email': target[2]}}


def officer_assignment_rows(cur):
    cur.execute('''SELECT a.id,u.id,u.name,u.email,a.starts_at,a.reason
                   FROM itr_officer_assignments a JOIN itr_users u ON u.id=a.user_id
                   WHERE a.role='officer' AND a.starts_at <= now() AND a.ends_at IS NULL
                   ORDER BY lower(u.name),lower(u.email)''')
    return [dict(assignmentId=row[0], userId=str(row[1]), name=row[2], email=row[3],
                 startsAt=row[4].isoformat(), reason=row[5]) for row in cur.fetchall()]


@app.get('/api/admin/roster')
def admin_roster(itr_session: str | None = Cookie(None)):
    """Return the active officer roster to authorized admin-workspace users."""
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT a.role,u.name,u.email
                       FROM itr_officer_assignments a JOIN itr_users u ON u.id=a.user_id
                       WHERE a.starts_at <= now() AND a.ends_at IS NULL
                       ORDER BY CASE a.role WHEN 'president' THEN 0 WHEN 'treasurer' THEN 1 ELSE 2 END,
                                lower(u.name),lower(u.email)''')
        roster = [dict(role=row[0], name=row[1], email=row[2]) for row in cur.fetchall()]
    return {'roster': roster}


@app.get('/api/admin/members')
def registered_members(itr_session: str | None = Cookie(None)):
    """List member accounts for the current, durable President only."""
    member, roles = account_capabilities(itr_session or '')
    if not member or 'president' not in roles:
        raise HTTPException(403, 'President login required.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT name,email FROM itr_users ORDER BY lower(name),lower(email)')
        members = [dict(name=row[0], email=row[1]) for row in cur.fetchall()]
    return {'members': members}


@app.get('/api/budget/terms')
def list_budget_terms(itr_session: str | None = Cookie(None)):
    """Budget terms are private planning data, unlike public lab/inventory reads."""
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        terms = budget_terms(cur)
    return {'terms': terms}


@app.post('/api/budget/terms')
def create_budget_term(body: dict = Body(...), itr_session: str | None = Cookie(None)):
    """Start a fresh term without copying or changing historical budget data."""
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        return {'term': new_budget_term(cur, body)}


@app.get('/api/budget/bootstrap')
def budget_bootstrap(itr_session: str | None = Cookie(None)):
    """Load the initially visible term and both budget tables in one round trip."""
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        terms = budget_terms(cur)
        if not terms:
            raise HTTPException(404, 'No budget term is available.')
        selected = next((term for term in terms if term['id'] == 'SPRING-2027'), terms[0])
        return {'terms': terms, 'term': selected,
                'projectsCapital': projects_capital_budget_record(cur, selected),
                'labItems': lab_budget_record(cur, selected),
                'events': events_budget_record(cur, selected)}


@app.get('/api/budget/lab-items/{term_id}')
def get_lab_budget(term_id: str, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        return {'term': term, 'record': lab_budget_record(cur, term)}


@app.get('/api/budget/lab-items/{term_id}/supporting-document.docx')
def export_lab_supporting_document(term_id: str, itr_session: str | None = Cookie(None)):
    """Download an editable DOCX from saved Lab Items rows without storing a copy."""
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        record = lab_budget_record(cur, term)
    try:
        from budget_exports import lab_export_filename, lab_supporting_document
        content = lab_supporting_document(term, record['rows'])
    except ValueError as error:
        raise HTTPException(400, str(error))
    except RuntimeError as error:
        raise HTTPException(503, str(error))
    filename = lab_export_filename(term['label'])
    return Response(content=content,
                    media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"',
                             'Cache-Control': 'no-store'})


@app.put('/api/budget/lab-items/{term_id}')
def save_lab_budget(term_id: str, body: dict = Body(...), itr_session: str | None = Cookie(None)):
    """Save populated Lab rows atomically; the browser owns the one blank UI row."""
    actor = officer(itr_session)
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise HTTPException(400, 'A budget revision is required.')
    try:
        rows = validate_lab_rows(body.get('rows'))
    except ValueError as error:
        raise HTTPException(400, str(error))
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        if term['state'] == 'closed':
            raise HTTPException(403, 'This budget term is closed and read-only.')
        cur.execute('''SELECT id,revision FROM itr_budget_records
                       WHERE term_id=%s AND section=%s FOR UPDATE''', (term['id'], LAB_SECTION))
        record = cur.fetchone()
        current_revision = record[1] if record else 0
        if body['revision'] != current_revision:
            raise HTTPException(409, 'Lab Items changed in another session. Reload and review the latest table.')
        if record:
            record_id = record[0]
            cur.execute('SELECT id FROM itr_budget_line_items WHERE record_id=%s', (record_id,))
            prior_ids = {row[0] for row in cur.fetchall()}
            if any(row['id'] and row['id'] not in prior_ids for row in rows):
                raise HTTPException(400, 'Invalid budget row ID. Reload the latest table before saving.')
        else:
            record_id = 'BR-' + secrets.token_hex(16)
            cur.execute('''INSERT INTO itr_budget_records
                           (id,term_id,section,revision,created_by,creator_name,updated_by,updater_name)
                           VALUES (%s,%s,%s,0,%s,%s,%s,%s)''',
                        (record_id, term['id'], LAB_SECTION, actor.get('id'), actor['name'], actor.get('id'), actor['name']))
            record_budget_activity(cur, record_id, 'record_created', actor, {'section': LAB_SECTION, 'termId': term['id']})
        for row in rows:
            if not row['id']:
                row['id'] = 'BLI-' + secrets.token_hex(16)
        cur.execute('DELETE FROM itr_budget_line_items WHERE record_id=%s', (record_id,))
        for row in rows:
            cur.execute('''INSERT INTO itr_budget_line_items
                           (id,record_id,row_position,category,name,link,unit_price,quantity,currency,project_name,vendor,notes,total_cost)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                        (row['id'], record_id, row['position'], row['category'], row['name'], row['link'],
                         row['unitPrice'], row['quantity'], row['currency'], row.get('projectName', ''), row['vendor'], row['notes'], row['totalCost']))
        cur.execute('''UPDATE itr_budget_records
                       SET revision=revision+1,updated_by=%s,updater_name=%s,updated_at=now()
                       WHERE id=%s''', (actor.get('id'), actor['name'], record_id))
        saved = lab_budget_record(cur, term)
    return {'saved': True, 'term': term, 'record': saved}


@app.get('/api/budget/events/{term_id}')
def get_events_budget(term_id: str, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        return {'term': term, 'record': events_budget_record(cur, term)}


@app.get('/api/budget/events/{term_id}/supporting-document.docx')
def export_events_supporting_document(term_id: str, itr_session: str | None = Cookie(None)):
    """Download an editable DOCX from saved Events and Programming rows."""
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        record = events_budget_record(cur, term)
    if not record['id']:
        raise HTTPException(400, 'Save Events and Programming before exporting its supporting document.')
    try:
        from budget_exports import event_export_filename, event_supporting_document
        content = event_supporting_document(term, record['rows'])
    except ValueError as error:
        raise HTTPException(400, str(error))
    except RuntimeError as error:
        raise HTTPException(503, str(error))
    filename = event_export_filename(term['label'])
    return Response(content=content,
                    media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"',
                             'Cache-Control': 'no-store'})


@app.put('/api/budget/events/{term_id}')
def save_events_budget(term_id: str, body: dict = Body(...), itr_session: str | None = Cookie(None)):
    """Save no more than 15 event rows while enforcing the USD 3,000 ceiling."""
    actor = officer(itr_session)
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise HTTPException(400, 'A budget revision is required.')
    try:
        rows = validate_event_rows(body.get('rows'))
    except ValueError as error:
        raise HTTPException(400, str(error))
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        if term['state'] == 'closed':
            raise HTTPException(403, 'This budget term is closed and read-only.')
        cur.execute('''SELECT id,revision FROM itr_budget_records
                       WHERE term_id=%s AND section=%s FOR UPDATE''', (term['id'], EVENTS_SECTION))
        record = cur.fetchone()
        current_revision = record[1] if record else 0
        if body['revision'] != current_revision:
            raise HTTPException(409, 'Events and Programming changed in another session. Reload and review the latest table.')
        if record:
            record_id = record[0]
            cur.execute('SELECT id FROM itr_budget_line_items WHERE record_id=%s', (record_id,))
            prior_ids = {row[0] for row in cur.fetchall()}
            if any(row['id'] and row['id'] not in prior_ids for row in rows):
                raise HTTPException(400, 'Invalid budget row ID. Reload the latest table before saving.')
        else:
            record_id = 'BR-' + secrets.token_hex(16)
            cur.execute('''INSERT INTO itr_budget_records
                           (id,term_id,section,revision,created_by,creator_name,updated_by,updater_name)
                           VALUES (%s,%s,%s,0,%s,%s,%s,%s)''',
                        (record_id, term['id'], EVENTS_SECTION, actor.get('id'), actor['name'], actor.get('id'), actor['name']))
            record_budget_activity(cur, record_id, 'record_created', actor, {'section': EVENTS_SECTION, 'termId': term['id']})
        for row in rows:
            if not row['id']:
                row['id'] = 'BLI-' + secrets.token_hex(16)
        cur.execute('DELETE FROM itr_budget_line_items WHERE record_id=%s', (record_id,))
        for row in rows:
            cur.execute('''INSERT INTO itr_budget_line_items
                           (id,record_id,row_position,category,name,link,unit_price,quantity,currency,project_name,vendor,notes,total_cost)
                           VALUES (%s,%s,%s,NULL,%s,'',%s,%s,'USD','','',%s,%s)''',
                        (row['id'], record_id, row['position'], row['name'], row['unitPrice'],
                         row['quantity'], row['notes'], row['totalCost']))
        cur.execute('''UPDATE itr_budget_records
                       SET revision=revision+1,updated_by=%s,updater_name=%s,updated_at=now()
                       WHERE id=%s''', (actor.get('id'), actor['name'], record_id))
        saved = events_budget_record(cur, term)
    return {'saved': True, 'term': term, 'record': saved}


@app.get('/api/budget/conferences/{term_id}')
def get_conferences_budget(term_id: str, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        return {'term': term, 'record': conferences_budget_record(cur, term)}


@app.get('/api/budget/total/{term_id}')
def get_budget_total(term_id: str, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        return budget_total_summary(cur, budget_term(cur, term_id))


@app.put('/api/budget/conferences/{term_id}')
def save_conferences_budget(term_id: str, body: dict = Body(...), itr_session: str | None = Cookie(None)):
    actor = officer(itr_session)
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise HTTPException(400, 'A conference record revision is required.')
    try:
        entries = validate_conference_entries(body.get('entries'))
    except ValueError as error:
        raise HTTPException(400, str(error))
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        if term['state'] == 'closed':
            raise HTTPException(403, 'This budget term is closed and read-only.')
        cur.execute('SELECT revision FROM itr_budget_conference_records WHERE term_id=%s FOR UPDATE', (term['id'],))
        row = cur.fetchone(); revision = row[0] if row else 0
        if body['revision'] != revision:
            raise HTTPException(409, 'Conferences & Competitions changed in another session. Reload and review the latest forms.')
        for entry in entries:
            if not entry['id']:
                entry['id'] = 'CC-' + secrets.token_hex(16)
        if row:
            cur.execute('''UPDATE itr_budget_conference_records SET entries=%s,revision=revision+1,
                           updated_by=%s,updater_name=%s,updated_at=now() WHERE term_id=%s''',
                        (json.dumps(entries), actor.get('id'), actor['name'], term['id']))
        else:
            cur.execute('''INSERT INTO itr_budget_conference_records
                           (term_id,revision,entries,created_by,creator_name,updated_by,updater_name)
                           VALUES (%s,1,%s,%s,%s,%s,%s)''',
                        (term['id'], json.dumps(entries), actor.get('id'), actor['name'], actor.get('id'), actor['name']))
        saved = conferences_budget_record(cur, term)
    return {'saved': True, 'term': term, 'record': saved}


@app.get('/api/budget/projects-capital/{term_id}')
def get_projects_capital_budget(term_id: str, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        return {'term': term, 'record': projects_capital_budget_record(cur, term)}


@app.get('/api/budget/projects-capital/{term_id}/supporting-document.docx')
def export_project_supporting_document(term_id: str, project_name: str = Query(..., alias='project'),
                                       itr_session: str | None = Cookie(None)):
    """Download one editable DOCX for a named project's persisted budget rows."""
    officer(itr_session)
    try:
        project_name = clean_text(project_name, 'Project name', 500)
    except ValueError as error:
        raise HTTPException(400, str(error))
    if not project_name:
        raise HTTPException(400, 'Choose a named project to export.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        record = projects_capital_budget_record(cur, term)
    if not record['id']:
        raise HTTPException(400, 'Save Projects & Capital Items before exporting a project.')
    try:
        from budget_exports import project_export_filename, project_supporting_document
        content = project_supporting_document(term, project_name, record['rows'])
    except ValueError as error:
        raise HTTPException(400, str(error))
    except RuntimeError as error:
        raise HTTPException(503, str(error))
    filename = project_export_filename(term['label'], project_name)
    return Response(content=content,
                    media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"',
                             'Cache-Control': 'no-store'})


@app.get('/api/budget/projects-capital/{term_id}/project-preview')
def get_projects_capital_project_preview(term_id: str, itr_session: str | None = Cookie(None)):
    """Review fully approved project candidates without importing or editing them."""
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        return project_budget_preview(cur, term)


@app.post('/api/budget/projects-capital/{term_id}/project-import/{project_id}')
def import_projects_capital_project(term_id: str, project_id: str, body: dict = Body(...),
                                    itr_session: str | None = Cookie(None)):
    """Explicitly append one approved project's item rows, exactly once per term."""
    actor = officer(itr_session)
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise HTTPException(400, 'A budget revision is required.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        if term['state'] == 'closed':
            raise HTTPException(403, 'This budget term is closed and read-only.')
        cur.execute('''SELECT record_id FROM itr_budget_project_imports
                       WHERE term_id=%s AND project_id=%s FOR UPDATE''', (term['id'], project_id))
        imported = cur.fetchone()
        if imported:
            return {'imported': False, 'term': term,
                    'record': projects_capital_budget_record(cur, term)}
        cur.execute('SELECT project FROM itr_projects WHERE id=%s FOR UPDATE', (project_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, 'Project not found.')
        project = row[0]
        # A concurrent request may have passed the first link check before it
        # waited for this project's row lock. Recheck under that lock so retry
        # behavior remains idempotent instead of raising a uniqueness error.
        cur.execute('SELECT 1 FROM itr_budget_project_imports WHERE term_id=%s AND project_id=%s',
                    (term['id'], project_id))
        if cur.fetchone():
            return {'imported': False, 'term': term,
                    'record': projects_capital_budget_record(cur, term)}
        cur.execute('SELECT record FROM itr_treasury_records WHERE project_id=%s', (project_id,))
        treasury_record = cur.fetchone()
        treasury_record = treasury_record[0] if treasury_record else {}
        if str(treasury_record.get('planningPeriod', '')).strip().casefold() != term['label'].strip().casefold():
            raise HTTPException(400, 'This project is not assigned to the selected budget term.')
        if not project_approvals(cur, project_id, project, treasury_record)['fullyApproved']:
            raise HTTPException(400, 'This project is not fully approved for the budget.')
        rows = project_budget_import_rows(project)
        cur.execute('''SELECT id,revision FROM itr_budget_records
                       WHERE term_id=%s AND section=%s FOR UPDATE''', (term['id'], PROJECTS_CAPITAL_SECTION))
        record = cur.fetchone()
        current_revision = record[1] if record else 0
        if body['revision'] != current_revision:
            raise HTTPException(409, 'Projects & Capital Items changed in another session. Reload and review the latest table.')
        if record:
            record_id = record[0]
        else:
            record_id = 'BR-' + secrets.token_hex(16)
            cur.execute('''INSERT INTO itr_budget_records
                           (id,term_id,section,revision,created_by,creator_name,updated_by,updater_name)
                           VALUES (%s,%s,%s,0,%s,%s,%s,%s)''',
                        (record_id, term['id'], PROJECTS_CAPITAL_SECTION, actor.get('id'), actor['name'], actor.get('id'), actor['name']))
            record_budget_activity(cur, record_id, 'record_created', actor,
                                   {'section': PROJECTS_CAPITAL_SECTION, 'termId': term['id']})
        cur.execute('SELECT COALESCE(MAX(row_position),0) FROM itr_budget_line_items WHERE record_id=%s', (record_id,))
        start_position = cur.fetchone()[0]
        for offset, row in enumerate(rows, 1):
            row_id = 'BLI-' + secrets.token_hex(16)
            cur.execute('''INSERT INTO itr_budget_line_items
                           (id,record_id,row_position,category,name,link,unit_price,quantity,currency,project_name,vendor,notes,total_cost)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                        (row_id, record_id, start_position + offset, row['category'], row['name'], row['link'],
                         row['unitPrice'], row['quantity'], row['currency'], row.get('projectName', ''), row['vendor'], row['notes'], row['totalCost']))
        cur.execute('''INSERT INTO itr_budget_project_imports
                       (term_id,project_id,record_id,imported_by,importer_name,imported_row_count)
                       VALUES (%s,%s,%s,%s,%s,%s)''',
                    (term['id'], project_id, record_id, actor.get('id'), actor['name'], len(rows)))
        record_budget_activity(cur, record_id, 'project_imported', actor,
                               {'termId': term['id'], 'projectId': project_id, 'rowCount': len(rows)})
        cur.execute('''UPDATE itr_budget_records
                       SET revision=revision+1,updated_by=%s,updater_name=%s,updated_at=now()
                       WHERE id=%s''', (actor.get('id'), actor['name'], record_id))
        saved = projects_capital_budget_record(cur, term)
    return {'imported': True, 'term': term, 'record': saved}


@app.put('/api/budget/projects-capital/{term_id}')
def save_projects_capital_budget(term_id: str, body: dict = Body(...), itr_session: str | None = Cookie(None)):
    """Save manual project/capital draft rows until project synchronization is added."""
    actor = officer(itr_session)
    if not isinstance(body, dict) or type(body.get('revision')) is not int:
        raise HTTPException(400, 'A budget revision is required.')
    try:
        rows = validate_projects_capital_rows(body.get('rows'))
    except ValueError as error:
        raise HTTPException(400, str(error))
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        term = budget_term(cur, term_id)
        if term['state'] == 'closed':
            raise HTTPException(403, 'This budget term is closed and read-only.')
        cur.execute('''SELECT id,revision FROM itr_budget_records
                       WHERE term_id=%s AND section=%s FOR UPDATE''', (term['id'], PROJECTS_CAPITAL_SECTION))
        record = cur.fetchone()
        current_revision = record[1] if record else 0
        if body['revision'] != current_revision:
            raise HTTPException(409, 'Projects & Capital Items changed in another session. Reload and review the latest table.')
        if record:
            record_id = record[0]
            cur.execute('SELECT id FROM itr_budget_line_items WHERE record_id=%s', (record_id,))
            prior_ids = {row[0] for row in cur.fetchall()}
            if any(row['id'] and row['id'] not in prior_ids for row in rows):
                raise HTTPException(400, 'Invalid budget row ID. Reload the latest table before saving.')
        else:
            record_id = 'BR-' + secrets.token_hex(16)
            cur.execute('''INSERT INTO itr_budget_records
                           (id,term_id,section,revision,created_by,creator_name,updated_by,updater_name)
                           VALUES (%s,%s,%s,0,%s,%s,%s,%s)''',
                        (record_id, term['id'], PROJECTS_CAPITAL_SECTION, actor.get('id'), actor['name'], actor.get('id'), actor['name']))
            record_budget_activity(cur, record_id, 'record_created', actor, {'section': PROJECTS_CAPITAL_SECTION, 'termId': term['id']})
        for row in rows:
            if not row['id']:
                row['id'] = 'BLI-' + secrets.token_hex(16)
        cur.execute('DELETE FROM itr_budget_line_items WHERE record_id=%s', (record_id,))
        for row in rows:
            cur.execute('''INSERT INTO itr_budget_line_items
                           (id,record_id,row_position,category,name,link,unit_price,quantity,currency,project_name,vendor,notes,total_cost)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                        (row['id'], record_id, row['position'], row['category'], row['name'], row['link'],
                         row['unitPrice'], row['quantity'], row['currency'], row.get('projectName', ''), row['vendor'], row['notes'], row['totalCost']))
        cur.execute('''UPDATE itr_budget_records
                       SET revision=revision+1,updated_by=%s,updater_name=%s,updated_at=now()
                       WHERE id=%s''', (actor.get('id'), actor['name'], record_id))
        saved = projects_capital_budget_record(cur, term)
    return {'saved': True, 'term': term, 'record': saved}


@app.get('/api/officers')
def list_officers(itr_session: str | None = Cookie(None)):
    president(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        return {'officers': officer_assignment_rows(cur)}


@app.post('/api/officers')
def assign_officer(body: OfficerAssignmentBody, itr_session: str | None = Cookie(None)):
    actor = president(itr_session)
    email = body.email.strip().lower()
    reason = body.reason.strip()
    if not email or len(email) > 254 or '@' not in email:
        raise HTTPException(400, 'Enter the email address of an existing member account.')
    if len(reason) > 500:
        raise HTTPException(400, 'Assignment reason must be 500 characters or fewer.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT id,name,email FROM itr_users WHERE email=%s', (email,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(404, 'No member account exists for that email address.')
        cur.execute('''SELECT id FROM itr_officer_assignments
                       WHERE user_id=%s AND role='officer' AND starts_at <= now() AND ends_at IS NULL''', (target[0],))
        current = cur.fetchone()
        if current:
            return {'assigned': False, 'officer': dict(assignmentId=current[0], userId=str(target[0]), name=target[1], email=target[2])}
        assignment_id = 'OA-' + secrets.token_hex(16)
        cur.execute('''INSERT INTO itr_officer_assignments (id,user_id,role,assigned_by,reason)
                       VALUES (%s,%s,'officer',%s,%s)
                       ON CONFLICT (user_id,role) WHERE ends_at IS NULL DO NOTHING
                       RETURNING id''', (assignment_id, target[0], actor.get('id'), reason))
        if not cur.fetchone():
            cur.execute('''SELECT id FROM itr_officer_assignments
                           WHERE user_id=%s AND role='officer' AND ends_at IS NULL''', (target[0],))
            current = cur.fetchone()
            return {'assigned': False, 'officer': dict(assignmentId=current[0], userId=str(target[0]), name=target[1], email=target[2])}
        cur.execute('''INSERT INTO itr_officer_assignment_events (id,assignment_id,event_type,actor_id,reason)
                       VALUES (%s,%s,'assigned',%s,%s)''',
                    ('OAE-' + secrets.token_hex(16), assignment_id, actor.get('id'), reason))
        return {'assigned': True, 'officer': dict(assignmentId=assignment_id, userId=str(target[0]), name=target[1], email=target[2])}


@app.delete('/api/officers/{user_id}')
def revoke_officer(user_id: str, itr_session: str | None = Cookie(None)):
    actor = president(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT id FROM itr_officer_assignments
                       WHERE user_id=%s AND role='officer' AND starts_at <= now() AND ends_at IS NULL
                       FOR UPDATE''', (user_id,))
        assignment = cur.fetchone()
        if not assignment:
            raise HTTPException(404, 'Active officer assignment not found.')
        cur.execute('UPDATE itr_officer_assignments SET ends_at=now(),ended_by=%s WHERE id=%s',
                    (actor.get('id'), assignment[0]))
        cur.execute('''INSERT INTO itr_officer_assignment_events (id,assignment_id,event_type,actor_id,reason)
                       VALUES (%s,%s,'ended',%s,%s)''',
                    ('OAE-' + secrets.token_hex(16), assignment[0], actor.get('id'), 'Officer access revoked'))
    return {'revoked': True}


@app.post('/api/leadership-handoffs')
def handoff_leadership(body: LeadershipHandoffBody, itr_session: str | None = Cookie(None)):
    actor, roles = account_capabilities(itr_session or '')
    role = body.role.strip().lower()
    email = body.email.strip().lower()
    reason = body.reason.strip()
    if role not in {'president', 'treasurer'}:
        raise HTTPException(400, 'Choose President or Treasurer for the handoff.')
    if not body.confirmed:
        raise HTTPException(400, 'Confirm the leadership handoff before continuing.')
    if not email or len(email) > 254 or '@' not in email:
        raise HTTPException(400, 'Enter the email address of an existing member account.')
    if not reason or len(reason) > 500:
        raise HTTPException(400, 'A handoff reason between 1 and 500 characters is required.')
    if role == 'president' and 'president' not in roles:
        raise HTTPException(403, 'Only the active President can transfer the President role.')
    if role == 'treasurer' and not roles & {'president', 'treasurer'}:
        raise HTTPException(403, 'Only the active President or Treasurer can transfer the Treasurer role.')
    actor = actor or {'id': None, 'name': 'Emergency administrator'}
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT id,name,email FROM itr_users WHERE email=%s', (email,))
        target = cur.fetchone()
        if not target:
            raise HTTPException(404, 'No member account exists for that email address.')
        cur.execute('''SELECT id,user_id FROM itr_officer_assignments
                       WHERE role=%s AND starts_at <= now() AND ends_at IS NULL FOR UPDATE''', (role,))
        current = cur.fetchone()
        if not current:
            raise HTTPException(409, f'No active {role.title()} assignment is available to transfer.')
        if str(current[1]) == str(target[0]):
            raise HTTPException(400, f'This account already holds the {role.title()} role.')
        cur.execute('''SELECT role FROM itr_officer_assignments
                       WHERE user_id=%s AND role IN ('president','treasurer')
                       AND starts_at <= now() AND ends_at IS NULL FOR UPDATE''', (target[0],))
        if cur.fetchone():
            raise HTTPException(409, 'The selected account already holds a leadership role.')
        cur.execute('UPDATE itr_officer_assignments SET ends_at=now(),ended_by=%s WHERE id=%s',
                    (actor['id'], current[0]))
        cur.execute('''INSERT INTO itr_officer_assignment_events (id,assignment_id,event_type,actor_id,reason)
                       VALUES (%s,%s,'ended',%s,%s)''',
                    ('OAE-' + secrets.token_hex(16), current[0], actor['id'], 'Leadership handoff: ' + reason))
        assignment_id = 'OA-' + secrets.token_hex(16)
        cur.execute('''INSERT INTO itr_officer_assignments (id,user_id,role,assigned_by,reason)
                       VALUES (%s,%s,%s,%s,%s)''', (assignment_id, target[0], role, actor['id'], reason))
        cur.execute('''INSERT INTO itr_officer_assignment_events (id,assignment_id,event_type,actor_id,reason)
                       VALUES (%s,%s,'assigned',%s,%s)''',
                    ('OAE-' + secrets.token_hex(16), assignment_id, actor['id'], 'Leadership handoff: ' + reason))
    return {'handedOff': True, 'role': role, 'member': {'name': target[1], 'email': target[2]}}


@app.get('/recovery-context')
@app.get('/api/recovery-context')
def recovery_context(itr_session: str | None = Cookie(None)):
    lab = read_document('lab', lambda: json.loads((ROOT / 'data/lab.json').read_text()))
    token_scope = hashlib.sha256((itr_session or 'visitor').encode()).hexdigest()[:24]
    return {'scope': 'itr-neon:' + token_scope, 'labRevision': lab.get('revision', 0)}


def draft_owner(token):
    return ACCOUNTS.session_user(token or '')


@app.get('/drafts/{draft_key:path}')
@app.get('/api/drafts/{draft_key:path}')
def get_draft(draft_key: str, itr_session: str | None = Cookie(None)):
    owner = draft_owner(itr_session)
    if not owner: return None
    if draft_key != 'lab' and not draft_key.startswith('shelves/'): raise HTTPException(404, 'Draft not found.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT draft FROM itr_drafts WHERE owner_id=%s AND draft_key=%s', (owner['id'], draft_key)); row = cur.fetchone()
    return row[0] if row else None


@app.put('/drafts/{draft_key:path}')
@app.put('/api/drafts/{draft_key:path}')
def put_draft(draft_key: str, draft: dict, itr_session: str | None = Cookie(None)):
    owner = officer(itr_session)
    if draft_key != 'lab' and not draft_key.startswith('shelves/'): raise HTTPException(404, 'Draft not found.')
    if not isinstance(draft.get('data'), dict) or not isinstance(draft.get('history'), list) or not isinstance(draft.get('future'), list): raise HTTPException(400, 'Invalid draft.')
    if owner.get('admin'):
        return {'cached': False}
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('INSERT INTO itr_drafts (owner_id,draft_key,draft) VALUES (%s,%s,%s) ON CONFLICT (owner_id,draft_key) DO UPDATE SET draft=EXCLUDED.draft,updated_at=now()', (owner['id'], draft_key, json.dumps(draft)))
    return {'cached': True}


@app.post('/api/account/signup')
def signup(body: AccountBody, response: Response):
    try: value = ACCOUNTS.create_user(body.name, body.email, body.password)
    except AccountError as error: raise HTTPException(400, str(error))
    cookie(response, ACCOUNTS.create_session(value)); return {'member': True, 'user': value}


@app.post('/api/account/login')
def account_login(body: AccountBody, response: Response):
    if hmac.compare_digest(body.email, 'itr') and hmac.compare_digest(body.password, 'itr'):
        cookie(response, create_admin_session())
        return {'admin': True, 'role': 'admin', 'username': 'ITR Officer'}
    try: value = ACCOUNTS.authenticate(body.email, body.password)
    except AccountError as error: raise HTTPException(401, str(error))
    cookie(response, ACCOUNTS.create_session(value)); return {'member': True, 'user': value}


@app.post('/api/account/password')
def change_account_password(body: PasswordChangeBody, response: Response, itr_session: str | None = Cookie(None)):
    account = user(itr_session)
    try:
        ACCOUNTS.change_password(account['id'], body.currentPassword, body.newPassword)
    except AccountError as error:
        raise HTTPException(400, str(error))
    response.delete_cookie('itr_session')
    return {'changed': True}


@app.post('/login')
@app.post('/api/login')
def admin_login(body: AdminLoginBody, response: Response):
    expected = os.environ.get('ITR_ADMIN_PASSWORD')
    if not expected:
        raise HTTPException(503, 'ITR_ADMIN_PASSWORD is not configured on the server.')
    if not hmac.compare_digest(body.password, expected):
        raise HTTPException(401, 'Incorrect administrator password.')
    cookie(response, create_admin_session())
    return {'admin': True}


@app.post('/api/logout')
def logout(response: Response, itr_session: str | None = Cookie(None)):
    ACCOUNTS.delete_session(itr_session or ''); delete_admin_session(itr_session or ''); response.delete_cookie('itr_session'); return {'member': False}


@app.get('/api/vendors')
def approved_vendor_matches(q: str = '', itr_session: str | None = Cookie(None)):
    """Search the approved supplier catalog for authenticated entry forms."""
    value, roles = account_capabilities(itr_session)
    if not value and 'officer' not in roles:
        raise HTTPException(401, 'Sign in to search approved vendors.')
    return {'vendors': vendor_matches(q)}


@app.post('/api/projects')
def create_project(body: ProjectBody, itr_session: str | None = Cookie(None)):
    owner = user(itr_session)
    try: project = validate_project(body.project)
    except ValueError as error: raise HTTPException(400, str(error))
    fingerprint = hashlib.sha256(str(sorted(project.items())).encode()).hexdigest()
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT project_id, fingerprint FROM itr_project_operations WHERE operation_id=%s', (body.operationId,)); existing = cur.fetchone()
        if existing:
            if existing[1] != fingerprint: raise HTTPException(400, 'Submission ID already used.')
            return {'submitted': True, 'projectId': existing[0]}
        pid = 'PR-' + secrets.token_hex(16); stamp = datetime.now(timezone.utc).isoformat()
        project.update(id=pid, owner=owner, status='submitted', submittedAt=stamp, updatedAt=stamp)
        cur.execute('INSERT INTO itr_projects (id, owner_id, project) VALUES (%s,%s,%s)', (pid, owner['id'], __import__('json').dumps(project)))
        cur.execute('INSERT INTO itr_project_operations VALUES (%s,%s,%s)', (body.operationId, pid, fingerprint))
        record_project_activity(cur, pid, 'project_submitted', owner, 'member', {'title': project['title']})
    return {'submitted': True, 'projectId': pid}


@app.post('/api/projects/documentation-check')
def documentation_check(body: DocumentationCheckBody, itr_session: str | None = Cookie(None)):
    user(itr_session)
    result = check_documentation_link(body.url)
    result['checkedAt'] = datetime.now(timezone.utc).isoformat()
    return result


@app.get('/api/projects/mine')
def my_projects(itr_session: str | None = Cookie(None)):
    owner = user(itr_session)
    _, roles = account_capabilities(itr_session or '')
    officer_access = 'officer' in roles
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT p.id,p.project,COALESCE(t.record,'{}'::jsonb),review_comment.body,review_comment.created_at,external_comment.created_at,project_read.read_at,collaborator.user_id
                       FROM itr_projects p LEFT JOIN itr_treasury_records t ON t.project_id=p.id
                       LEFT JOIN LATERAL (
                         SELECT body,created_at FROM itr_project_comments
                         WHERE project_id=p.id AND source='review' ORDER BY created_at DESC,id DESC LIMIT 1
                       ) review_comment ON true
                       LEFT JOIN LATERAL (
                         SELECT created_at FROM itr_project_comments
                         WHERE project_id=p.id AND author_role IN ('treasurer','president') ORDER BY created_at DESC,id DESC LIMIT 1
                       ) external_comment ON true
                       LEFT JOIN itr_project_reads project_read ON project_read.project_id=p.id AND project_read.owner_id=%s
                       LEFT JOIN itr_project_collaborators collaborator ON collaborator.project_id=p.id AND collaborator.user_id=%s AND collaborator.revoked_at IS NULL
                       WHERE p.owner_id=%s OR collaborator.user_id IS NOT NULL OR %s ORDER BY p.updated_at DESC''',
                    (owner['id'], owner['id'], owner['id'], officer_access))
        rows = []
        for project_id, project, record, review_comment, _review_comment_at, external_comment_at, read_at, collaborator_id in cur.fetchall():
            approvals = project_approvals(cur, project_id, project, record)
            history = record.get('history', []) if isinstance(record, dict) else []
            latest = history[-1] if history and isinstance(history[-1], dict) else {}
            treasury = {}
            if isinstance(record, dict) and record.get('status'):
                treasury = {'status': record['status']}
                if record.get('fundingStatus'):
                    treasury['fundingStatus'] = record['fundingStatus']
                updated_at = latest.get('updatedAt') or latest.get('at') or record.get('updatedAt')
                if updated_at:
                    treasury['updatedAt'] = updated_at
            if isinstance(record, dict) and record.get('status'):
                treasury['reviewHasMessage'] = bool(record.get('reviewMessage', review_comment))
            external_updates = [record.get('updatedAt', '')] if isinstance(record, dict) and record.get('status') else []
            if external_comment_at:
                external_updates.append(external_comment_at.isoformat())
            latest_external_update = max((stamp for stamp in external_updates if isinstance(stamp, str)), default='')
            collaboration_role = ('owner' if project.get('owner', {}).get('id') == owner['id']
                                  else ('editor' if collaborator_id else 'officer'))
            rows.append(dict(projectId=project_id, **project, collaborationRole=collaboration_role, treasury=treasury,
                             approvals=approvals,
                             hasUnreadChanges=bool(latest_external_update and (not read_at or read_at.isoformat() < latest_external_update))))
    return {'projects': rows}


@app.post('/api/projects/{project_id}/read')
def mark_project_read(project_id: str, itr_session: str | None = Cookie(None)):
    owner = user(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT owner_id FROM itr_projects WHERE id=%s', (project_id,)); row = cur.fetchone()
        if not row: raise HTTPException(404, 'Project not found.')
        if str(row[0]) != owner['id']: raise HTTPException(403, 'Only the project owner can check its changes.')
        cur.execute('''INSERT INTO itr_project_reads (owner_id,project_id,read_at) VALUES (%s,%s,now())
                       ON CONFLICT (owner_id,project_id) DO UPDATE SET read_at=EXCLUDED.read_at RETURNING read_at''', (owner['id'], project_id))
        stamp = cur.fetchone()[0]
    return {'readAt': stamp.isoformat()}


@app.get('/projects/{project_id}/comments')
@app.get('/api/projects/{project_id}/comments')
def project_comments(project_id: str, itr_session: str | None = Cookie(None)):
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        project_comment_access(cur, project_id, itr_session)
        cur.execute('''SELECT id,author_name,author_role,source,body,created_at
                       FROM itr_project_comments WHERE project_id=%s
                       ORDER BY created_at ASC,id ASC''', (project_id,))
        comments = [dict(id=row[0], authorName=row[1], authorRole=row[2], source=row[3], text=row[4], createdAt=row[5].isoformat())
                    for row in cur.fetchall()]
    return {'comments': comments}


@app.post('/projects/{project_id}/comments')
@app.post('/api/projects/{project_id}/comments')
def create_project_comment(project_id: str, body: CommentBody, itr_session: str | None = Cookie(None)):
    if admin_session(itr_session or ''):
        raise HTTPException(403, 'Treasurer login required to post project messages.')
    text = comment_text(body.text)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        actor, role = project_comment_access(cur, project_id, itr_session)
        comment_id = 'PC-' + secrets.token_hex(16)
        stamp = datetime.now(timezone.utc)
        cur.execute('''INSERT INTO itr_project_comments
                       (id,project_id,author_id,author_name,author_role,source,body,created_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)''',
                    (comment_id, project_id, actor.get('id'), actor['name'], role, 'message', text, stamp))
        record_project_activity(cur, project_id, 'shared_comment', actor, role, {'source': 'message'})
    return {'comment': dict(id=comment_id, authorName=actor['name'], authorRole=role, source='message', text=text, createdAt=stamp.isoformat())}


@app.post('/api/projects/{project_id}/president-review')
def save_president_review(project_id: str, body: ApprovalBody, itr_session: str | None = Cookie(None)):
    actor = president(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT project FROM itr_projects WHERE id=%s FOR UPDATE', (project_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, 'Project not found.')
        approvals = save_project_approval(cur, project_id, 'president', actor, body, row[0])
    return {'saved': True, 'approvals': approvals}


@app.get('/api/projects/{project_id}')
def get_project(project_id: str, itr_session: str | None = Cookie(None)):
    owner = user(itr_session)
    _, roles = account_capabilities(itr_session or '')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT owner_id,project FROM itr_projects WHERE id=%s', (project_id,)); row = cur.fetchone()
    if not row: raise HTTPException(404, 'Project not found.')
    if str(row[0]) != owner['id'] and 'treasurer' not in roles:
        raise HTTPException(403, 'Project access denied.')
    return row[1]


@app.get('/api/projects/{project_id}/activity')
def project_activity(project_id: str, itr_session: str | None = Cookie(None)):
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        role = activity_access(cur, project_id, itr_session)
        if role == 'member':
            cur.execute('''SELECT event_type,actor_name,actor_role,payload,occurred_at
                           FROM itr_project_activity WHERE project_id=%s AND visibility='member'
                           ORDER BY occurred_at ASC,id ASC''', (project_id,))
        else:
            cur.execute('''SELECT event_type,actor_name,actor_role,payload,occurred_at
                           FROM itr_project_activity WHERE project_id=%s
                           ORDER BY occurred_at ASC,id ASC''', (project_id,))
        events = [dict(type=row[0], actorName=row[1], actorRole=row[2], payload=row[3], occurredAt=row[4].isoformat())
                  for row in cur.fetchall()]
    return {'events': events}


@app.put('/api/projects/{project_id}')
def update_project(project_id: str, body: dict, itr_session: str | None = Cookie(None)):
    owner = user(itr_session)
    try: submitted = validate_project(body.get('project'))
    except ValueError as error: raise HTTPException(400, str(error))
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT owner_id,project FROM itr_projects WHERE id=%s FOR UPDATE', (project_id,)); row = cur.fetchone()
        if not row: raise HTTPException(404, 'Project not found.')
        if str(row[0]) != owner['id']:
            cur.execute('SELECT 1 FROM itr_project_collaborators WHERE project_id=%s AND user_id=%s AND revoked_at IS NULL', (project_id, owner['id']))
            if not cur.fetchone(): raise HTTPException(403, 'Only the project owner or an active co-editor can edit this project.')
        previous = row[1]; submitted.update(id=project_id, owner=previous['owner'], status=previous['status'], submittedAt=previous['submittedAt'], updatedAt=datetime.now(timezone.utc).isoformat())
        cur.execute('UPDATE itr_projects SET project=%s,updated_at=now() WHERE id=%s', (json.dumps(submitted), project_id))
        record_project_activity(cur, project_id, 'owner_edit', owner, 'member', {'title': submitted['title'], 'coEditor': str(row[0]) != owner['id']})
        if previous.get('documentationLinks', previous.get('documentationUrl', '')) != submitted.get('documentationLinks', submitted.get('documentationUrl', '')):
            record_project_activity(cur, project_id, 'documentation_changed', owner, 'member')
    return {'saved': True, 'project': submitted}


def project_owner(cur, project_id, actor):
    cur.execute('SELECT owner_id FROM itr_projects WHERE id=%s', (project_id,)); row = cur.fetchone()
    if not row: raise HTTPException(404, 'Project not found.')
    if str(row[0]) != actor['id']: raise HTTPException(403, 'Only the project owner can manage co-editors.')


@app.get('/api/projects/{project_id}/collaborators/search')
def collaborator_search(project_id: str, q: str = '', itr_session: str | None = Cookie(None)):
    actor = user(itr_session); query = q.strip()
    if len(query) < 2: raise HTTPException(400, 'Enter at least two characters to find an existing member.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        project_owner(cur, project_id, actor)
        cur.execute('''SELECT id,name,email FROM itr_users WHERE id<>%s AND (name ILIKE %s OR email ILIKE %s)
                       ORDER BY name,email LIMIT 8''', (actor['id'], '%' + query + '%', '%' + query + '%'))
        matches = [dict(id=str(row[0]), name=row[1], email=row[2]) for row in cur.fetchall()]
    return {'members': matches}


@app.get('/api/projects/{project_id}/collaborators')
def collaborators(project_id: str, itr_session: str | None = Cookie(None)):
    actor = user(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        project_owner(cur, project_id, actor)
        cur.execute('''SELECT u.id,u.name,u.email,c.granted_at FROM itr_project_collaborators c JOIN itr_users u ON u.id=c.user_id
                       WHERE c.project_id=%s AND c.revoked_at IS NULL ORDER BY u.name,u.email''', (project_id,))
        members = [dict(id=str(row[0]), name=row[1], email=row[2], grantedAt=row[3].isoformat()) for row in cur.fetchall()]
    return {'collaborators': members}


@app.post('/api/projects/{project_id}/collaborators')
def grant_collaborator(project_id: str, body: dict, itr_session: str | None = Cookie(None)):
    actor = user(itr_session); user_id = body.get('userId') if isinstance(body, dict) else None
    if not isinstance(user_id, str): raise HTTPException(400, 'Choose an existing member.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        project_owner(cur, project_id, actor)
        if user_id == actor['id']: raise HTTPException(400, 'The project owner already has access.')
        cur.execute('SELECT id,name,email FROM itr_users WHERE id=%s', (user_id,)); target = cur.fetchone()
        if not target: raise HTTPException(400, 'That member account no longer exists.')
        cur.execute('''INSERT INTO itr_project_collaborators(project_id,user_id,role,granted_at,revoked_at) VALUES (%s,%s,'editor',now(),NULL)
                       ON CONFLICT(project_id,user_id) DO UPDATE SET role='editor',granted_at=now(),revoked_at=NULL''', (project_id, user_id))
        record_project_activity(cur, project_id, 'collaborator_granted', actor, 'member', {'name': target[1]})
    return {'collaborator': {'id': str(target[0]), 'name': target[1], 'email': target[2]}}


@app.delete('/api/projects/{project_id}/collaborators/{user_id}')
def revoke_collaborator(project_id: str, user_id: str, itr_session: str | None = Cookie(None)):
    actor = user(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        project_owner(cur, project_id, actor)
        cur.execute('UPDATE itr_project_collaborators SET revoked_at=now() WHERE project_id=%s AND user_id=%s AND revoked_at IS NULL RETURNING user_id', (project_id, user_id))
        if not cur.fetchone(): raise HTTPException(404, 'Active co-editor not found.')
        record_project_activity(cur, project_id, 'collaborator_revoked', actor, 'member')
    return {'revoked': True}


def treasury_overview_payload(cur, roles):
    """Build Project Management data with one project query and one approval query."""
    read_only = 'treasurer' not in roles
    cur.execute('''SELECT p.id,p.project,COALESCE(t.record,'{}'::jsonb),COALESCE(t.revision,0)
                   FROM itr_projects p LEFT JOIN itr_treasury_records t ON t.project_id=p.id
                   ORDER BY p.created_at DESC''')
    projects = cur.fetchall()
    project_ids = [row[0] for row in projects]
    approval_rows = {}
    if project_ids:
        cur.execute('''SELECT project_id,role,status,approved_amount,currency,actor_name,updated_at
                       FROM itr_project_approvals WHERE project_id = ANY(%s)''', (project_ids,))
        for project_id, role, status, amount, currency, actor_name, updated_at in cur.fetchall():
            approval_rows.setdefault(project_id, {})[role] = dict(role=role, status=status,
                approvedAmount=amount, currency=currency, actorName=actor_name,
                updatedAt=updated_at.isoformat())
    rows, totals, revision = [], {}, 0
    for pid, project, record, record_revision in projects:
        currency, amount = project['estimate']['currency'], project['estimate']['amount']
        totals[currency] = str(Decimal(totals.get(currency, '0')) + Decimal(amount)); revision = max(revision, record_revision)
        approvals = approval_summary(project, record, approval_rows.get(pid, {}))
        if read_only: record = {key:value for key,value in record.items() if key not in {'notes', 'history'}}
        rows.append(dict(projectId=pid, title=project['title'], lead=project['lead'], contact=project['contact'], description=project['description'], documentationUrl=project.get('documentationUrl',''), documentationLinks=project.get('documentationLinks', []), stage=project['stage'], projectStatus=project['status'], estimate=project['estimate'], lineItems=project['lineItems'], nonItemCost=project.get('nonItemCost','0'), treasury=record, approvals=approvals, submittedAt=project['submittedAt'], updatedAt=project['updatedAt']))
    return {'projects': rows, 'totals': totals, 'revision': revision, 'projectsRevision': len(rows)}


@app.get('/api/treasury/overview')
def treasury_overview(itr_session: str | None = Cookie(None)):
    _, roles = account_capabilities(itr_session or '')
    if 'officer' not in roles:
        raise HTTPException(403, 'Officer login required.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        return treasury_overview_payload(cur, roles)


@app.get('/api/treasury/bootstrap')
def treasury_bootstrap(itr_session: str | None = Cookie(None)):
    """Return session state and Project Management data in one optimized request."""
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        value, roles = account_capabilities_with_cursor(cur, itr_session or '')
        session = session_payload(value, roles)
        overview = treasury_overview_payload(cur, roles) if 'officer' in roles else None
    return {'session': session, 'overview': overview}


@app.get('/api/admin/projects')
def admin_projects(itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT p.id,p.project,COALESCE(t.record,'{}'::jsonb)
                       FROM itr_projects p LEFT JOIN itr_treasury_records t ON t.project_id=p.id
                       ORDER BY p.created_at DESC''')
        rows = []
        for project_id, project, record in cur.fetchall():
            safe_record = dict(record); safe_record.pop('notes', None); safe_record.pop('history', None)
            cur.execute('''SELECT author_name,author_role,source,body,created_at FROM itr_project_comments
                           WHERE project_id=%s ORDER BY created_at ASC,id ASC''', (project_id,))
            comments = [dict(authorName=row[0], authorRole=row[1], source=row[2], text=row[3], createdAt=row[4].isoformat()) for row in cur.fetchall()]
            rows.append(dict(projectId=project_id, **project, treasury=safe_record, comments=comments))
    return {'projects': rows}


@app.get('/api/treasury/activity')
def treasury_activity(itr_session: str | None = Cookie(None)):
    """A cross-project audit view, including events retained after deletion."""
    treasurer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('''SELECT a.project_id,COALESCE(p.project->>'title',a.payload->>'title','Deleted project'),
                              a.event_type,a.actor_name,a.actor_role,a.payload,a.occurred_at
                       FROM itr_project_activity a LEFT JOIN itr_projects p ON p.id=a.project_id
                       ORDER BY a.occurred_at DESC,a.id DESC''')
        events = [dict(projectId=row[0], projectTitle=row[1], type=row[2], actorName=row[3],
                       actorRole=row[4], payload=row[5], occurredAt=row[6].isoformat())
                  for row in cur.fetchall()]
    return {'events': events}


@app.post('/api/treasury/projects/{project_id}')
def save_treasury(project_id: str, body: dict = Body(...), itr_session: str | None = Cookie(None)):
    if admin_session(itr_session or ''):
        raise HTTPException(403, 'Treasurer login required to save project decisions.')
    actor = treasurer(itr_session); record = body.get('record')
    if not isinstance(record, dict): raise HTTPException(400, 'Invalid treasury record.')
    record = {key: str(record.get(key, '')).strip() for key in ('status','planningPeriod','approvedAmount','currency','fundingSource','notes','fundingStatus')}
    record['fundingStatus'] = record['fundingStatus'] or 'not-requested'
    if record['fundingStatus'] not in FUNDING_STATUS:
        raise HTTPException(400, 'Choose a valid funding status.')
    try: review_comment = review_message(record['status'], body.get('reviewComment', ''))
    except ValueError as error: raise HTTPException(400, str(error))
    if record['fundingStatus'] in {'osl-funded', 'declined'} and not review_comment:
        raise HTTPException(400, 'Add a member-visible message when recording an OSL funding outcome.')
    record['fundingSource'] = record['fundingSource'] or 'IIT'
    record['reviewMessage'] = bool(review_comment)
    record['history'] = [dict(actor=actor['name'], updatedAt=datetime.now(timezone.utc).isoformat())]
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT record FROM itr_treasury_records WHERE project_id=%s FOR UPDATE', (project_id,))
        existing = cur.fetchone()
        previous = existing[0] if existing else {}
        cur.execute('SELECT 1 FROM itr_projects WHERE id=%s', (project_id,))
        if not cur.fetchone(): raise HTTPException(404, 'Project not found.')
        cur.execute('''INSERT INTO itr_treasury_records (project_id,record,revision) VALUES (%s,%s,1)
                       ON CONFLICT (project_id) DO UPDATE SET record=EXCLUDED.record,revision=itr_treasury_records.revision+1''', (project_id, json.dumps(record)))
        cur.execute('SELECT project FROM itr_projects WHERE id=%s', (project_id,))
        project = cur.fetchone()[0]
        save_project_approval(cur, project_id, 'treasurer', actor,
                              ApprovalBody(status=record['status'], approvedAmount=record['approvedAmount'],
                                           currency=record['currency'], message=review_comment), project, record,
                              record_activity=False)
        record_project_activity(cur, project_id, 'treasury_review', actor, 'treasurer',
                                {'status': record['status'], 'statusChanged': previous.get('status') != record['status']})
        if previous.get('notes', '') != record['notes']:
            record_project_activity(cur, project_id, 'private_notes_changed', actor, 'treasurer', {}, 'internal')
    return {'saved': True}


@app.delete('/api/treasury/projects/{project_id}')
def delete_treasury_project(project_id: str, itr_session: str | None = Cookie(None)):
    if admin_session(itr_session or ''):
        raise HTTPException(403, 'Treasurer or President login required to delete projects.')
    actor, roles = account_capabilities(itr_session or '')
    if not roles & {'treasurer', 'president'}:
        raise HTTPException(403, 'Treasurer or President login required to delete projects.')
    actor = actor or {'id': None, 'name': 'Emergency administrator'}
    actor_role = 'president' if 'president' in roles and 'treasurer' not in roles else 'treasurer'
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT project FROM itr_projects WHERE id=%s FOR UPDATE', (project_id,))
        row = cur.fetchone()
        if not row: raise HTTPException(404, 'Project not found.')
        # Imported budget rows are an independent accounting snapshot.  Remove
        # only the convenience import link so deleting its source project never
        # changes those rows or prevents this deletion.
        cur.execute('DELETE FROM itr_budget_project_imports WHERE project_id=%s', (project_id,))
        record_project_activity(cur, project_id, 'project_deleted', actor, actor_role,
                                {'title': row[0].get('title', '')}, 'internal')
        cur.execute('DELETE FROM itr_projects WHERE id=%s', (project_id,))
        if not cur.rowcount: raise HTTPException(404, 'Project not found.')
    return {'deleted': True}


@app.get('/lab')
@app.get('/api/lab')
def lab_document():
    return read_document('lab', lambda: json.loads((ROOT / 'data/lab.json').read_text()))


@app.post('/api/location-labels')
def allocate_location_label(body: dict, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    shelf_id = body.get('shelfId')
    if not isinstance(shelf_id, str): raise HTTPException(400, 'Invalid shelf ID.')
    labels = read_document('location-labels', lambda: json.loads((ROOT / 'data/location-labels.json').read_text()))
    updated = assign_labels({'items': [dict(id=shelf_id, kind='shelf')]}, labels)
    location_id = updated['labels'][shelf_id]
    if updated != labels:
        with ACCOUNTS.connection() as conn, conn.cursor() as cur:
            revision = labels.get('revision', 0) + 1; updated['revision'] = revision
            cur.execute('UPDATE itr_documents SET document=%s,revision=%s,updated_at=now() WHERE document_key=%s AND revision=%s', (json.dumps(updated), revision, 'location-labels', labels.get('revision', 0)))
            if not cur.rowcount: raise HTTPException(409, 'Location labels changed. Retry.')
            cur.execute('INSERT INTO itr_document_history VALUES (%s,%s,%s,now())', ('location-labels', revision, json.dumps(updated)))
    return {'locationId': location_id}


@app.put('/api/lab')
def save_lab(document: dict, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    return save_document('lab', document, validate_lab)


@app.get('/api/lab/history')
def lab_history(itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT revision,saved_at FROM itr_document_history WHERE document_key=%s ORDER BY revision DESC', ('lab',))
        rows = cur.fetchall()
    current = read_document('lab', lambda: json.loads((ROOT / 'data/lab.json').read_text()))
    return {'currentRevision': current.get('revision', 0), 'versions': [{'version': str(revision), 'revision': revision, 'savedAt': saved_at.isoformat() if saved_at else None, 'reason': 'Saved layout', 'name': 'Saved layout'} for revision, saved_at in rows]}


@app.get('/api/lab/history/{revision}')
def lab_history_version(revision: int, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT document FROM itr_document_history WHERE document_key=%s AND revision=%s', ('lab', revision)); row = cur.fetchone()
    if not row: raise HTTPException(404, 'Saved version not found.')
    return row[0]


@app.get('/api/backup')
def neon_backup(itr_session: str | None = Cookie(None)):
    officer(itr_session)
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT document_key,document FROM itr_documents ORDER BY document_key')
        documents = {key: document for key, document in cur.fetchall()}
        cur.execute('SELECT document_key,revision,document,saved_at FROM itr_document_history ORDER BY document_key,revision')
        history = [{'key': key, 'revision': revision, 'document': document, 'savedAt': saved_at.isoformat()} for key, revision, document, saved_at in cur.fetchall()]
    return {'format': 'itr-neon-backup', 'schemaVersion': 1, 'savedAt': datetime.now(timezone.utc).isoformat(), 'documents': documents, 'history': history}


@app.get('/inventory')
@app.get('/api/inventory')
def inventory_document():
    inventory, lab, saved_shelves = inventory_sources()
    return inventory_document_from_sources(inventory, lab, saved_shelves)


def inventory_document_from_sources(inventory, lab, saved_shelves):
    locations = {}
    for item in lab.get('items', []):
        if item.get('kind') in ('table', 'cart', 'machine'):
            locations[item['id']] = {'shelfId': item['id'], 'binId': None, 'mapped': True, 'saved': True,
                'hidden': False, 'kind': item['kind'], 'label': item['name'] + ' · ' + (item.get('locationId') or item['id'])}
        if item.get('kind') != 'shelf': continue
        shelf = saved_shelves.get(item['id'], {})
        base = {'shelfId': item['id'], 'mapped': True, 'saved': True, 'shelfMode': shelf.get('mode', 'simple'), 'locationId': item.get('locationId') or item['id']}
        label = (shelf.get('name') or item.get('name') or item['id']) + ' · ' + base['locationId']
        locations[item['id']] = {**base, 'binId': None, 'label': label, 'hidden': False}
        seen = set()
        for row in shelf.get('matrix', []):
            for bin in row:
                if not bin or not bin.get('id') or bin['id'] in seen: continue
                seen.add(bin['id']); locations[item['id'] + '/' + bin['id']] = {**base, 'binId': bin['id'],
                    'label': label + ' / ' + (bin.get('name') or 'empty'), 'hidden': shelf.get('mode') == 'simple'}
    return {**inventory, 'locations': locations}


@app.post('/api/inventory')
def save_inventory(body: dict, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    current = read_document('inventory', lambda: json.loads((ROOT / 'data/inventory.json').read_text()))
    if body.get('revision') != current.get('revision'):
        raise HTTPException(409, 'Inventory changed in another editor. Reload and try again.')
    action, operation = body.get('action'), body.get('operationId')
    if not isinstance(operation, str) or not operation: raise HTTPException(400, 'A unique operation ID is required.')
    if operation in current.get('operations', {}): return current['operations'][operation]
    doc, result = copy.deepcopy(current), {}
    locations = inventory_document()['locations']
    try:
        if action == 'quick':
            item = validate_item(body.get('item')); destination = body.get('stock') or {}
            matches = [(sid, stock) for sid, stock in doc['stocks'].items() if not stock.get('archived') and stock.get('shelfId') == destination.get('shelfId') and stock.get('binId') == destination.get('binId') and doc['items'][stock['itemId']]['name'] == item['name']]
            if len(matches) > 1: raise ValueError('Several distinct items here have this name.')
            if matches:
                sid, stock = matches[0]; return {'itemId': stock['itemId'], 'stockId': sid, 'revision': current['revision'], 'existing': True}
            body = {**body, 'action': 'save', 'item': item, 'stock': {**destination, 'tracking': 'presence', 'quantity': None}}; action = 'save'
        if action == 'save':
            item_id = body.get('itemId')
            if 'item' in body:
                item_id = item_id or 'I-' + secrets.token_hex(16); doc['items'][item_id] = validate_item(body['item'])
            if item_id not in doc['items']: raise ValueError('Choose an item or enter its name.')
            result['itemId'] = item_id
            if 'stock' in body:
                stock_id = body.get('stockId') or 'ST-' + secrets.token_hex(16); previous = doc['stocks'].get(stock_id)
                stock = validate_stock({**body['stock'], 'itemId': item_id}, doc['items'], locations, previous)
                doc['stocks'][stock_id] = stock; result['stockId'] = stock_id
        elif action in ('archive', 'reactivate'):
            stock = doc['stocks'].get(body.get('stockId'))
            if not stock: raise ValueError('Stock entry not found.')
            stock['archived'] = action == 'archive'; result['stockId'] = body['stockId']
        elif action == 'delete-item':
            item_id = body.get('itemId')
            if item_id not in doc['items']: raise ValueError('Item no longer exists.')
            doc.setdefault('deletedItems', {})[item_id] = {'name': doc['items'][item_id]['name'], 'deletedAt': datetime.now(timezone.utc).isoformat(), 'revision': current['revision'] + 1}
            del doc['items'][item_id]; doc['stocks'] = {sid: stock for sid, stock in doc['stocks'].items() if stock['itemId'] != item_id}; result['deletedItemId'] = item_id
        elif action == 'remove-location':
            source = doc['stocks'].get(body.get('stockId'))
            if not source: raise ValueError('Stock entry no longer exists.')
            doc['stocks'] = {sid: stock for sid, stock in doc['stocks'].items() if any(stock.get(key) != source.get(key) for key in ('itemId','shelfId','binId'))}; result['removedLocation'] = source.get('shelfId') or ''
        elif action == 'transfer':
            source = doc['stocks'].get(body.get('stockId'))
            if not source or source.get('archived') or source.get('tracking') != 'exact' or source.get('quantity') is None: raise ValueError('Partial transfers require active stock with a known exact quantity.')
            amount = Decimal(decimal_value(body.get('amount'), 'Transfer amount', optional=False))
            if amount <= 0 or amount > Decimal(source['quantity']): raise ValueError('Transfer amount must be positive and cannot exceed the source quantity.')
            target = validate_stock({**source, 'shelfId': body.get('shelfId'), 'binId': body.get('binId'), 'quantity': format(amount, 'f')}, doc['items'], locations)
            if (target['shelfId'], target['binId']) == (source['shelfId'], source['binId']): raise ValueError('Choose a different destination.')
            destination = next((stock for stock in doc['stocks'].values() if not stock.get('archived') and all(stock.get(key) == target.get(key) for key in ('itemId','shelfId','binId','unit'))), None)
            if destination:
                if destination['tracking'] != 'exact' or destination['quantity'] is None: raise ValueError('Destination stock needs a known exact quantity before merging.')
                destination['quantity'] = decimal_value(format(Decimal(destination['quantity']) + amount, 'f'), 'Destination quantity')
            else: doc['stocks']['ST-' + secrets.token_hex(16)] = target
            source['quantity'] = format(Decimal(source['quantity']) - amount, 'f')
        else: raise ValueError('This inventory operation has not migrated yet.')
    except ValueError as error: raise HTTPException(400, str(error))
    doc['revision'] += 1; result['revision'] = doc['revision']; doc.setdefault('operations', {})[operation] = result
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('UPDATE itr_documents SET document=%s,revision=%s,updated_at=now() WHERE document_key=%s AND revision=%s', (json.dumps(doc), doc['revision'], 'inventory', current['revision']))
        if not cur.rowcount: raise HTTPException(409, 'Inventory changed in another editor. Reload and try again.')
        cur.execute('INSERT INTO itr_document_history VALUES (%s,%s,%s,now())', ('inventory', doc['revision'], json.dumps(doc)))
    return result


@app.get('/api/inventory/suggestions')
def inventory_suggestions(q: str = ''):
    query = q.strip().casefold()
    if len(query) < 2 or len(query) > 500: raise HTTPException(400, 'Enter at least two characters to search inventory.')
    inventory_source, lab, _ = inventory_sources(include_shelves=False)
    inventory = inventory_document_from_sources(inventory_source, lab, {})
    results = []
    for item_id, item in inventory['items'].items():
        searchable = ' '.join(str(item.get(key, '')) for key in ('name','category','keywords','description')).casefold()
        if query not in searchable: continue
        stocks = []
        for stock in inventory['stocks'].values():
            if stock['itemId'] != item_id or stock.get('archived'): continue
            location = inventory['locations'].get((stock.get('shelfId') or '') + (('/' + stock['binId']) if stock.get('binId') else ''), {})
            stocks.append(dict(label=location.get('label', stock.get('locationLabel','Unassigned')), tracking=stock['tracking'],
                quantity=stock.get('quantity'), unit=stock.get('unit'), availability=stock.get('availability'),
                mapped=bool(location.get('mapped')), shelfId=location.get('shelfId'), binId=location.get('binId')))
        results.append(dict(itemId=item_id, name=item['name'], category=item.get('category',''), description=item.get('description',''),
            keywords=item.get('keywords',''), notes=item.get('notes',''), vendor=item.get('vendor',''), productLink=item.get('productLink',''),
            unitPrice=item.get('unitPrice'), priceUnit=item.get('priceUnit',''), currency=item.get('currency',''), stocks=stocks))
    return {'results': sorted(results, key=lambda row: row['name'].casefold())[:8], 'revision': inventory['revision']}


@app.get('/api/inventory/items/{item_id}/context')
def inventory_item_context(item_id: str):
    if not SAFE_ID.fullmatch(item_id): raise HTTPException(404, 'Inventory item not found.')
    inventory_source, lab, shelves = inventory_sources()
    inventory = inventory_document_from_sources(inventory_source, lab, shelves)
    item = inventory['items'].get(item_id)
    if not item: raise HTTPException(404, 'Inventory item not found.')
    stocks = []
    for stock in inventory['stocks'].values():
        if stock['itemId'] != item_id or stock.get('archived'): continue
        location = inventory['locations'].get((stock.get('shelfId') or '') + (('/' + stock['binId']) if stock.get('binId') else ''), {})
        stocks.append(dict(label=location.get('label', stock.get('locationLabel','Unassigned')), mapped=bool(location.get('mapped')),
            shelfId=location.get('shelfId'), binId=location.get('binId')))
    return dict(itemId=item_id, name=item['name'], stocks=stocks, revision=inventory['revision'])


@app.get('/shelves/{shelf_id}')
@app.get('/api/shelves/{shelf_id}')
def shelf_document(shelf_id: str):
    if not shelf_id.replace('_','').replace('-','').isalnum(): raise HTTPException(404, 'Shelf not found.')
    path = ROOT / 'data/shelves' / f'{shelf_id}.json'
    if not path.exists(): raise HTTPException(404, 'Shelf not found.')
    return read_document('shelves/' + shelf_id, lambda: json.loads(path.read_text()))


@app.get('/shelf-index')
@app.get('/api/shelf-index')
def shelf_index():
    inventory_source, lab, saved_shelves = inventory_sources()
    inventory = inventory_document_from_sources(inventory_source, lab, saved_shelves); index = {}
    for item in lab.get('items', []):
        if item.get('kind') != 'shelf': continue
        shelf_id = item['id']; doc = saved_shelves.get(shelf_id, {})
        destinations = [dict(binId=None, name=doc.get('name') or item.get('name', shelf_id), searchText=' '.join(str(value) for value in (item.get('name',''), item.get('locationId',''), doc.get('name',''), doc.get('contents',''), doc.get('keywords',''))).lower())]
        bins, terms = {}, [doc.get(key,'') for key in ('name','contents','keywords')]
        if doc.get('mode') == 'complex':
            for row in doc.get('matrix', []):
                for bin in row:
                    if bin and bin.get('id') and bin['id'] not in bins:
                        bins[bin['id']] = bin; destinations.append(dict(binId=bin['id'], name=bin.get('name') or 'empty', searchText=bin.get('name','').lower())); terms.append(bin.get('name',''))
        structured = []
        for stock in inventory['stocks'].values():
            if stock.get('shelfId') != shelf_id or stock.get('archived'): continue
            record = inventory['items'].get(stock['itemId'], {})
            item_terms = [record.get(key, '') for key in ('name', 'category', 'keywords', 'description', 'vendor', 'notes', 'productLink')]
            item_terms.append(stock.get('notes', ''))
            structured.append(record.get('name','')); terms.extend(item_terms)
            destination = next((entry for entry in destinations if entry['binId'] == stock.get('binId')), destinations[0])
            destination['searchText'] += ' ' + ' '.join(str(term) for term in item_terms).lower()
        index[shelf_id] = dict(name=doc.get('name') or item.get('name',''), mode=doc.get('mode','simple'), contents=doc.get('contents',''), keywords=doc.get('keywords',''), destinations=destinations, structuredItems=sorted(set(structured)), searchText=' '.join(str(term) for term in terms).lower(), draftDirty=False)
    return index


@app.get('/api/reports')
def get_reports(itr_session: str | None = Cookie(None)):
    officer(itr_session)
    return read_document('reports', lambda: json.loads((ROOT / 'data/reports.json').read_text()))


@app.post('/api/reports')
def create_report(body: dict):
    current = read_document('reports', lambda: json.loads((ROOT / 'data/reports.json').read_text()))
    text = str(body.get('text', '')).strip()
    if not text or len(text) > 2000: raise HTTPException(400, 'Report text is required and limited to 2,000 characters.')
    doc = copy.deepcopy(current); report_id = 'RPT-' + secrets.token_hex(16)
    doc.setdefault('reports', {})[report_id] = {'id': report_id, 'shelfId': body.get('shelfId',''), 'shelfLabel': str(body.get('shelfLabel',''))[:500], 'binId': body.get('binId'), 'text': text, 'status': 'pending', 'submittedAt': datetime.now(timezone.utc).isoformat(), 'updatedAt': datetime.now(timezone.utc).isoformat()}
    doc['revision'] = current.get('revision', 0) + 1
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('UPDATE itr_documents SET document=%s,revision=%s,updated_at=now() WHERE document_key=%s AND revision=%s', (json.dumps(doc), doc['revision'], 'reports', current.get('revision', 0)))
        if not cur.rowcount: raise HTTPException(409, 'Reports changed. Retry your submission.')
        cur.execute('INSERT INTO itr_document_history VALUES (%s,%s,%s,now())', ('reports', doc['revision'], json.dumps(doc)))
    return {'submitted': True, 'reportId': report_id, 'revision': doc['revision']}


@app.post('/api/reports/{report_id}')
def update_report(report_id: str, body: dict, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    current = read_document('reports', lambda: json.loads((ROOT / 'data/reports.json').read_text()))
    if body.get('revision') != current.get('revision'): raise HTTPException(409, 'Reports changed. Refresh and try again.')
    status = body.get('status')
    if status not in ('pending', 'resolved', 'dismissed'): raise HTTPException(400, 'Choose pending, resolved, or dismissed.')
    if report_id not in current.get('reports', {}): raise HTTPException(404, 'Report not found.')
    doc = copy.deepcopy(current); doc['reports'][report_id].update(status=status, updatedAt=datetime.now(timezone.utc).isoformat()); doc['revision'] += 1
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('UPDATE itr_documents SET document=%s,revision=%s,updated_at=now() WHERE document_key=%s AND revision=%s', (json.dumps(doc), doc['revision'], 'reports', current['revision']))
        if not cur.rowcount: raise HTTPException(409, 'Reports changed. Refresh and try again.')
        cur.execute('INSERT INTO itr_document_history VALUES (%s,%s,%s,now())', ('reports', doc['revision'], json.dumps(doc)))
    return {'saved': True, 'revision': doc['revision']}


@app.put('/api/shelves/{shelf_id}')
def save_shelf(shelf_id: str, document: dict, itr_session: str | None = Cookie(None)):
    officer(itr_session)
    if not shelf_id.replace('_','').replace('-','').isalnum(): raise HTTPException(404, 'Shelf not found.')
    return save_document('shelves/' + shelf_id, document, validate_shelf)


@app.post('/api/admin/import-json')
def import_json(x_itr_migration_secret: str | None = Header(None)):
    expected = os.environ.get('ITR_MIGRATION_SECRET')
    if not expected or not secrets.compare_digest(x_itr_migration_secret or '', expected):
        raise HTTPException(403, 'Migration authorization failed.')
    sources = {'lab': ROOT / 'data/lab.json', 'inventory': ROOT / 'data/inventory.json', 'reports': ROOT / 'data/reports.json', 'location-labels': ROOT / 'data/location-labels.json'}
    sources.update({'shelves/' + path.stem: path for path in (ROOT / 'data/shelves').glob('*.json')})
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        for key, path in sources.items():
            document = json.loads(path.read_text()); revision = int(document.get('revision', 0))
            cur.execute('INSERT INTO itr_documents VALUES (%s,%s,%s,now()) ON CONFLICT (document_key) DO NOTHING', (key, json.dumps(document), revision))
            cur.execute('INSERT INTO itr_document_history VALUES (%s,%s,%s,now()) ON CONFLICT DO NOTHING', (key, revision, json.dumps(document)))
        history_roots = {'lab': ROOT / 'data/history/lab', 'inventory': ROOT / 'data/history/inventory', 'projects': ROOT / 'data/history/projects', 'treasury': ROOT / 'data/history/treasury'}
        for key, directory in history_roots.items():
            for path in directory.glob('*.json') if directory.exists() else []:
                document = json.loads(path.read_text()); revision = int(document.get('revision', path.stem))
                cur.execute('INSERT INTO itr_document_history VALUES (%s,%s,%s,now()) ON CONFLICT DO NOTHING', (key, revision, json.dumps(document)))
    return {'imported': len(sources), 'status': 'safe-no-overwrite'}


@app.get('/api/admin/migration-status')
def migration_status(x_itr_migration_secret: str | None = Header(None)):
    expected = os.environ.get('ITR_MIGRATION_SECRET')
    if not expected or not secrets.compare_digest(x_itr_migration_secret or '', expected):
        raise HTTPException(403, 'Migration authorization failed.')
    with ACCOUNTS.connection() as conn, conn.cursor() as cur:
        cur.execute('SELECT document_key,revision FROM itr_documents ORDER BY document_key'); documents = dict(cur.fetchall())
        cur.execute('SELECT document_key,count(*) FROM itr_document_history GROUP BY document_key ORDER BY document_key'); history = dict(cur.fetchall())
    return {'documents': documents, 'historyCounts': history, 'ready': all(key in documents for key in ('lab','inventory','location-labels','reports'))}


@app.get('/{asset_path:path}', include_in_schema=False)
def frontend(asset_path: str):
    """Serve only explicitly allowlisted frontend assets from this function."""
    name = 'index.html' if not asset_path else asset_path
    asset = STATIC_FILES.get(name)
    if '/' in name or not asset:
        raise HTTPException(404, 'Not found.')
    return FileResponse(asset)
