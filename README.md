# ITR Lab Operations

ITR Lab Operations is the Illinois Tech Robotics Club's lab-map, inventory,
project-management, and budget-preparation application. Its interface uses
HTML, CSS, and JavaScript; its production backend uses Python with FastAPI and
Neon Postgres on Vercel. Development began September 23, 2026.

## Current release status

As of December 3, 2026, the intended first release is feature-complete.
Members can submit, revise, share, and follow project requests; authorized
leadership can review, approve, message, and delete projects. Officers, the
Treasurer, and the President can prepare term-scoped budget records across
Projects & Capital Items, Events and Programming, Lab Items, Conferences &
Competitions, and Total.

- The Project Dashboard includes the guided onboarding flow, its live action
  plan, and the one-click Combat Robotics interest list.
- The Active Projects directory presents club projects and competitions with
  meeting information, labeled external links, optional image URLs, and an
  officer-managed `Robot` / `Competition` category. Approved website projects
  can be promoted into the directory.
- Legacy directory entries expose a copyable lead-contact introduction; members
  can request collaboration on website-native projects. A request remains
  pending and cannot edit a project or its BOM until the lead or an Officer
  approves it.
- The President has a read-only registered-member directory. Officers,
  Treasurer, and President permissions are resolved from durable assignments,
  rather than from page-only controls.
- Lab Inventory and Lab Map search the same structured inventory terms. A map
  search such as `hammer` resolves to its mapped bin as well as an Inventory
  search does.

- Lab Items and Events export one editable DOCX supporting document per saved
  term. Each named Projects & Capital Items group exports its own editable DOCX
  with its line items grouped by category.
- Budget exports are supporting-document templates, not 312 submissions or a
  document store. Officers can add justification and images in Word or Google
  Docs after downloading them.
- Budget records, imports, totals, readiness warnings, and the Project
  Management workflow are separate from purchasing, reimbursement, inventory
  receipt, or stock reservation.

Future ideas are recorded as deferred enhancements in `docs/plans/`; they are
not missing requirements for normal club use.

## Production site

Use the production Vercel deployment for normal testing and verification:

<https://itr-lab-operations.vercel.app/>

The production application uses Vercel serverless functions and Neon Postgres for
accounts, projects, treasury records, admin sessions, and migrated lab documents.
After a change is pushed to `main`, Vercel creates a deployment automatically.
Open the production link after the deployment reaches **Ready** and verify the
affected workflow there.

## Deploying a change

```bash
git status
git push origin main
```

Then open the Vercel project dashboard to confirm the Production deployment is
**Ready**. If it fails, use that deployment’s **Logs** tab; do not try to fix a
Vercel issue by running a static file server.

## Required Vercel environment variables

Set these in Vercel Project Settings → Environment Variables for Production (and
Preview when you use preview deployments):

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | Neon pooled Postgres connection string used by the serverless API. |
| `ITR_ADMIN_PASSWORD` | Password for Lab Map / Inventory administrator login. |
| `ITR_BOOTSTRAP_PRESIDENT_EMAIL` | One-time initial President member-account email. It seeds the durable President assignment after that account exists. |
| `ITR_BOOTSTRAP_TREASURER_EMAIL` | One-time initial Treasurer member-account email. It seeds the durable Treasurer assignment after that account exists. |
| `ITR_TREASURER_EMAILS` | Legacy comma-separated Treasurer allow-list, retained only during migration to durable assignments. |
| `ITR_MIGRATION_SECRET` | One-time JSON-to-Neon migration authorization; keep secret. |

Never commit passwords, connection strings, tokens, or `.env` files.

## Local production-backed authentication

To test member, Officer, Treasurer, or President authentication on localhost,
use a local-only `.env.local` file with the same required values as the Vercel
project. The file is ignored by Git.

If the Vercel CLI is installed and authenticated for this project, pull the
values rather than copying secrets manually:

```bash
npx vercel env pull .env.local
```

Install the production dependencies in a project-local virtual environment,
then run the same FastAPI application directly. It serves both the API and
the site, and avoids Vercel CLI's local Python launcher issue:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
set -a; source .env.local; set +a
python -m uvicorn api.index:app --reload --port 3000
```

Open `http://localhost:3000` after the server reports that it is running.
Use `Ctrl+C` to stop it. Do not run a second `vercel dev` process at the same
time, because it will occupy the port and mask the authenticated API.

The legacy `python3 lab_server.py` server is useful for its JSON-backed tests,
but it is not the production FastAPI/Neon runtime and should not be used to
verify the President, Treasurer, or Officer workflow.

## Editing website text

Edit visitor-facing copy in the matching HTML file below. Push the change and
verify it on the production site. Do not manually edit saved projects, inventory,
treasury records, or shelf data in production; use the app so Neon and audit
history stay consistent.

| Website section | HTML file | What belongs there |
| --- | --- | --- |
| **Lab Map** | `web/pages/lab_overview.html` | Header eyebrow, `LAB EXPLORER` heading, subtitle, controls, dialog headings, and help text. Rooms, walls, shelves, and labels are data—not page copy. |
| **Lab Inventory** | `web/pages/lab_inventory.html` | Header/subtitle, search placeholder, instructions, button labels, and dialog help text. Items and stock are database data. |
| **Project Dashboard** | `web/pages/project_dashboard.html` | Dashboard title, introduction, form headings, field labels, placeholders, and request instructions. Submitted projects are database data. |
| **Treasury Dashboard** | `web/pages/treasury_dashboard.html` | Dashboard title, login wording, filter labels, empty-state copy, and review-dialog labels. Treasury reviews are database data. |
| **Shelf Editor** | `web/pages/shelf_editor.html` | Editor headings, labels, hints, dialog text, and buttons. Shelf layouts and bins are database data. |
| **Legacy shelf prototype** | `web/pages/shelf_inventory_editor.html` | Reference-only prototype. It does not use the production save/login flow. |

The Project and Treasury page navigation labels live in their HTML. Lab Map and
Inventory navigation is created by `web/scripts/inventory_ui.js`; edit its
`sectionNavigation` list to rename those shared links.

## Project layout

```text
ITRLabOperations/
├── web/
│   ├── assets/       Fonts and the ITR logo served to browsers
│   ├── pages/        HTML structure and visible text
│   ├── scripts/      Browser behavior for editors, inventory, and dashboards
│   └── styles/       Shared responsive red/black/white theme
├── api/
│   └── index.py      Vercel/FastAPI entry point and production API
├── docs/
│   └── plans/        Completed and future implementation roadmaps
├── data/             Local seed/fallback JSON and history
├── defaults/         Local reset layout
├── tests/            Local regression tests; not shipped to Vercel
├── budget.py          Budget-record validation and defaults
├── budget_exports.py  DOCX supporting-document generation
├── lab_server.py     Optional local JSON-backed development server
├── inventory.py      Inventory validation and calculations
├── location_labels.py Map location-label allocation
├── neon_accounts.py   Neon member-account/session support
├── projects.py       Project-request validation
├── reports.py         Anonymous-report validation
├── treasury.py       Treasury-review validation
├── vendors.py         Approved-vendor lookup and canonicalization
├── restore_backup.py Local backup recovery utility
└── vercel.json       Vercel function and bundle configuration
```

### Styles and browser behavior

- `web/styles/editor.css` — shared visual theme, navigation, buttons, dialogs,
  map canvas, and shelf canvas.
- `web/scripts/dashboards.js` — member login, Project Guide, Combat Robotics
  interest, Active Projects, collaboration requests, project editing, Project
  Management, ITR Budget tables, and supporting-document downloads.
- `budget_exports.py` — server-side editable DOCX templates for Lab Items,
  Events and Programming, and individual Projects & Capital Items groups.
- `web/scripts/lab.js`, `web/scripts/map_editor.js`,
  `web/scripts/map_elements.js`, `web/scripts/map_geometry.js`, and
  `web/scripts/lab_tools.js` — Lab Map viewer and editor.
- `web/scripts/inventory_ui.js` and `web/scripts/inventory_list.js` — inventory
  display, editing, search, and map locations.
- `web/scripts/shelf.js`, `web/scripts/shelf_model.js`, and
  `web/scripts/shelf_decor.js` — shelf views and editor behavior.
- `web/scripts/common.js`, `web/scripts/draft_manager.js`, and
  `web/scripts/editor_recovery.js` — shared authentication, saves, drafts,
  undo/redo, and recovery behavior.

### Planning documents

- `docs/plans/itr_project_dashboard_guide_implementation_plan.md` — completed
  Project Guide, directory, and collaboration-request delivery record.
- `docs/plans/BUDGET_IMPLEMENTATION_PLAN.md` — Budget workspace design and
  completion notes.
- `docs/plans/IMPLEMENTATION_CHECKLIST.md` — approved maintenance checklist.
- `docs/plans/FUTURE_IMPLEMENTS.md` — deferred, non-authorizing ideas.

## Optional local development

The local server is useful only when deliberately testing local JSON-backed
behavior or developing without a Vercel deployment. It is not the production
verification path:

```bash
python3 lab_server.py
```

Open `http://localhost:8000/`. Do not use `python3 -m http.server`; it cannot
provide this application’s API, login, or saving routes.

## Regression tests

The `tests/` directory is retained as local regression coverage for map,
inventory, shelf, dashboard, and backup behavior. Tests and historical docs are
excluded from Vercel’s function bundle and are never served to visitors.

For local maintenance only:

```bash
python3 -m unittest discover -s tests -v
```

Browser checks require their local browser tooling and are not required for a
normal production content or styling update. Production verification remains the
deployed Vercel URL above.
