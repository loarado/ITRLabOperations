# ITR Lab Operations — Project Dashboard & Guided Onboarding Roadmap

## Ground Rules & Regression Guardrails (READ FIRST)

This document is an incremental execution checklist for **Codex**. Complete **one step at a time**, commit and push to `main`, verify on `https://itr-lab-operations.vercel.app/` once Vercel shows **Ready**, and check off `[x]` before moving to the next step.

### Non-Negotiable Architecture & Safety Rules
1. **Do Not Break Existing Workflows:** `web/scripts/dashboards.js` is shared across `web/pages/project_dashboard.html` and `web/pages/treasury_dashboard.html`. Every change must preserve:
   - Member login / session persistence (`neon_accounts.py` / `common.js`).
   - Submitting, editing, sharing, and following existing projects (`projects.py`).
   - Leadership review, messaging, deletion, and Treasury DOCX exports (`treasury.py`, `budget_exports.py`).
   - Lab Map (`web/pages/lab_overview.html`) and Lab Inventory (`web/pages/lab_inventory.html`).
2. **Additive Changes Only:** Never alter or drop existing Neon Postgres columns used by `projects.py` or `treasury.py`. Any new database tables or columns must be additive (`CREATE TABLE IF NOT EXISTS` / `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`) with safe defaults.
3. **Use Existing Theme & Dynamic Variables:** Reuse classes and red/black/white CSS variables from `web/styles/editor.css`. Pull current President/Treasurer/Officer names and contact info from the existing durable leadership state in `dashboards.js` rather than hardcoding personal names.
4. **Keep Steps Small:** Do not combine backend schema migrations with major frontend rewrites in the same commit.

---

## Standard Production Smoke Test (Run After Every Step)

After pushing to `main` and confirming the Vercel deployment status is **Ready**, verify the following on `https://itr-lab-operations.vercel.app/`:
1. **No Console Errors:** Open DevTools Console on `/project_dashboard.html` and `/treasury_dashboard.html` and confirm zero uncaught JS errors.
2. **Existing Project Flow Intact:** Confirm logged-in members can still view existing projects and open/submit the **New Project Request** form without errors.
3. **Treasury & Lab Pages Intact:** Confirm `/treasury_dashboard.html`, `/lab_overview.html`, and `/lab_inventory.html` still load and authenticate normally.

---

## Phase 1: Dashboard Tab Structure (Frontend Only — Zero DB Risk)

### Step 1.1: Split Project Dashboard into Two Top-Level Tabs
- **Status:** `[x]`
- **Target Files:** `web/pages/project_dashboard.html`, `web/scripts/dashboards.js`, `web/styles/editor.css`
- **Task:**
  - Add a two-tab switcher at the top of `project_dashboard.html`:
    1. **Your Projects** (default active tab so existing behavior remains immediately accessible).
    2. **Active Projects** (initially displays a clean placeholder card: *"Active ITR club projects directory coming soon."*).
  - Move the existing **New Project Request** form and member project list inside the **Your Projects** tab panel without changing any form field IDs, names, or submit handlers in `dashboards.js`.
- **Production Verification:**
  - Confirm **Your Projects** loads by default with the exact existing form and project list.
  - Click **Active Projects** and verify smooth tab switching without page reload or console errors.
  - Run the **Standard Production Smoke Test**.

---

## Phase 2: Interactive Project Guide & Live Action Plan (Frontend Only)

### Step 2.1: Add Collapsible / Toggleable "Project Guide" Entry Point in `Your Projects`
- **Status:** `[x]`
- **Target Files:** `web/pages/project_dashboard.html`, `web/scripts/dashboards.js`, `web/styles/editor.css`
- **Task:**
  - Inside the **Your Projects** tab, add a prominent **"Not sure where to start? Open the ITR Project Guide"** banner/panel above the **New Project Request** form.
  - If a logged-in user currently has **0 projects**, display the **Project Guide** expanded by default and collapse the raw **New Project Request** form behind a secondary button (*"Already know what you need? Jump straight to Project Request Form"*).
  - If a user already has **1+ projects**, keep the guide collapsed behind a toggle button so returning leads aren't slowed down.
- **Production Verification:**
  - Verify a user with no projects sees the Project Guide container first and can still click to expand the full submission form.
  - Run the **Standard Production Smoke Test**.

### Step 2.2: Build the Guided Yes/No Question Flow (4 Core Questions)
- **Status:** `[x]`
- **Target Files:** `web/pages/project_dashboard.html`, `web/scripts/dashboards.js`, `web/styles/editor.css`
- **Task:**
  - Implement a clean, single-question-at-a-time state machine inside the Project Guide container with a **Back** button and progress indicator (`Step X of 4`):
    1. **Intent (`mode`):** *"Do you want to build your own robot/project from scratch, or join an existing team?"*
       - Options: `Build my own project` | `Join an existing project` (if *Join* is chosen, skip Q2–Q4 and go straight to the **Join Existing Project** leaf).
    2. **Format (`format`):** *"Do you want to compete in a standardized format (like 1 lb Combat Robotics) using starter templates, or design a custom build?"*
       - Options: `Combat Robotics / Standardized Kit` | `Custom Build` (if *Combat Robotics* is chosen, skip Q3–Q4 and go straight to the **Combat Robotics** leaf).
    3. **Scale & Parts (`parts_source` & `scale`):** *"What describes your custom build best?"*
       - Scale toggle: `Small / Desktop` vs. `Large / Complex (e.g., 3×3 ft)`
       - Parts toggle: `Lab stock & 3D printing only` vs. `Need to buy new/custom parts`
    4. **Workspace & Funding (`needs_lab` & `funding`):**
       - Workspace toggle: `Need Elevate Underground Lab tools/space` vs. `Have my own workspace`
       - Funding toggle: `Need IIT / ITR club funding` vs. `Self-funding 100% of parts`
- **Production Verification:**
  - Click through all branches (`Join`, `Combat Robotics`, `Lab-Only Custom`, `Funded Custom`) and verify **Back** navigation works cleanly.
  - Run the **Standard Production Smoke Test**.

### Step 2.3: Build the Dynamic "Live Action Plan" Leaf Screen with Swappable Pills
- **Status:** `[ ]`
- **Target Files:** `web/pages/project_dashboard.html`, `web/scripts/dashboards.js`, `web/styles/editor.css`
- **Task:**
  - When a user finishes the questions, display a **Your ITR Action Plan** summary card.
  - Pin their current selections at the top as **interactive toggle pills** (e.g., `Scale: Large 3×3 ft`, `Workspace: Elevate Lab`, `Funding: Club Budget`, `Parts: Custom Purchase`) so changing any pill immediately recalculates and updates the advice blocks below without restarting the guide.
  - Render conditional advice modules based on active pills:
    - **Track 1 — Join an Existing Project:** Prompts them to switch to the **Active Projects** tab (with a 1-click **"Browse Active Projects"** button) to message a project lead or request to collaborate.
    - **Track 2 — 1 lb Combat Robotics:** Explains that Combat Robotics is built around accessible 1 lb competition formats with free 3D printing via ITR filament / Kaplan Idea Shop and requires **no formal budget proposal**. Shows the Combat Robotics interest sign-up section (wired to DB in Step 3.2).
    - **Track 3 — Lab-Resource / Self-Funded Build:** Instructs them to search existing components on the **Lab Map** (`lab_overview.html`) / **Lab Inventory** (`lab_inventory.html`) as a personal picking checklist, use **ITR filament** on the **ITR 3D Printer** or **Kaplan Idea Shop 3D printers**, and skips the club budget BOM requirement.
    - **Track 4 — Funded Custom Project:** Advises assembling a team, preparing CAD + justification + BOM, and—if `Scale: Large / Complex` or `Idea` stage—scheduling a scoping chat with the current **President** or **VP of Engineering** (pulled dynamically from leadership state) before submitting. Includes a **"Start Pre-Filled Project Request"** button that opens the existing submission form and pre-selects `Idea` or `Planned`.
  - **Conditional Module — Elevate Underground Lab Rules (shown whenever `Workspace: Elevate Lab` is active):**
    - Displays clear instructions:
      1. Review safety procedures in `#safety-trainings` on the [ITR Discord](https://discord.gg/Pgkt97dSZu).
      2. Submit completion on the [312 OSL Safety Survey](https://312.iit.edu/osl/survey?survey_uid=284a30cf-67fa-11f0-b896-0affe0e87f57).
      3. Check `#🛠️╷eu-status` in Discord for real-time door-sensor open status (no entry without a trained, approved Exec Board member present; no GBMs/events inside the lab space; lab hours 10:00 AM – 8:00 PM on class days).
  - **Conditional Module — IIT Hardware Ownership Policy (shown whenever `Funding: Club Budget` is active):**
    - Displays notice: *"All parts and equipment purchased with IIT / ITR funds remain the property of Illinois Institute of Technology and must return to Elevate Underground inventory when the project concludes or becomes inactive."*
- **Production Verification:**
  - Toggle every pill on the Action Plan screen and verify modules appear/disappear immediately.
  - Verify Discord and 312 survey links open in a new tab (`target="_blank" rel="noopener noreferrer"`).
  - Run the **Standard Production Smoke Test**.

---

## Phase 3: Lightweight Backend Additions (Additive Neon Tables & Endpoints)

### Step 3.1: Add Additive Database Tables in FastAPI (`api/index.py` / `projects.py`)
- **Status:** `[x]`
- **Target Files:** `projects.py` (or a new module `onboarding.py` imported by `api/index.py`)
- **Task:**
  - Create two additive tables using `CREATE TABLE IF NOT EXISTS` during app startup/migration helper (matching the existing Neon connection pattern in `neon_accounts.py` / `projects.py`):
    1. `combat_robotics_interest`:
       - `id SERIAL PRIMARY KEY`
       - `member_email TEXT UNIQUE NOT NULL`
       - `member_name TEXT NOT NULL`
       - `experience_level TEXT DEFAULT 'beginner'` (`beginner` | `cad_3d_printing` | `experienced`)
       - `created_at TIMESTAMPTZ DEFAULT NOW()`
    2. `active_projects_directory`:
       - `id SERIAL PRIMARY KEY`
       - `source_type TEXT NOT NULL` (`exec_curated` | `site_native`)
       - `linked_project_id TEXT NULL` (references existing site project ID when `site_native`)
       - `title TEXT NOT NULL`
       - `summary TEXT NOT NULL`
       - `meeting_info TEXT DEFAULT ''`
       - `lead_name TEXT NOT NULL`
       - `lead_contact TEXT NOT NULL`
       - `project_links JSONB NOT NULL DEFAULT '[]'::jsonb` (optional labeled external links such as Discord, GitHub, CAD, documentation, or a project website)
       - `image_url TEXT DEFAULT ''` (optional future-ready cover-image URL; Step 4.1 stores and returns this value but does not implement uploads or image hosting)
       - `accepting_members BOOLEAN DEFAULT TRUE`
       - `created_at TIMESTAMPTZ DEFAULT NOW()`
- **Production Verification:**
  - Push to `main`, confirm Vercel deployment succeeds, and verify existing projects and treasury records load normally without any schema errors in Vercel **Logs**.

### Step 3.2: Wire 1-Click Combat Robotics Interest List API & UI
- **Status:** `[x]`
- **Target Files:** `api/index.py`, `projects.py` (or `onboarding.py`), `web/scripts/dashboards.js`, `web/pages/project_dashboard.html`
- **Task:**
  - Add endpoints:
    - `GET /api/combat-robotics/interest` — returns current user's sign-up status (plus total count and full list for Officers/Treasurer/President).
    - `POST /api/combat-robotics/interest` — uses authenticated user's session name + email and optional `experience_level` toggle to upsert their interest in 1 click.
  - Connect the **Combat Robotics** leaf in `dashboards.js` so signed-in members see a 1-click **"Join Combat Robotics Interest List"** button (and an **"You're on the list!"** badge once registered), while officers see an expandable roster/CSV copy view.
- **Production Verification:**
  - Log in on production, click **Join Combat Robotics Interest List**, refresh the page, and confirm persistence.
  - Run the **Standard Production Smoke Test**.

### Step 3.3: Add a Read-Only President Member Directory
- **Status:** `[x]`
- **Target Files:** `api/index.py`, `web/pages/treasury_dashboard.html`, `web/scripts/dashboards.js`, `web/styles/editor.css`
- **Task:**
  - Add a President-only endpoint that returns registered member names and email addresses from the existing durable account state.
  - Add a **Registered Members** section below the Officer Roster on the Admin Dashboard. It lists every registered account's name and email address.
  - This directory is strictly read-only: do not add account deletion, editing, password access, role assignment, search/filter controls, or any changes to projects, sessions, or account data.
- **Production Verification:**
  - As the President, verify the roster and Registered Members section load with the expected account names and emails.
  - As a non-President member or Officer, verify the member directory is not visible and its endpoint is denied.
  - Run the **Standard Production Smoke Test**.

---

## Phase 4: Active Projects Directory & Controlled Collaborator Requests

### Step 4.1: Populate `Active Projects` Tab (Legacy + Website-Native Projects)
- **Status:** `[ ]`
- **Target Files:** `api/index.py`, `projects.py`, `web/pages/project_dashboard.html`, `web/scripts/dashboards.js`
- **Task:**
  - Add `GET /api/active-projects` (public/member-readable) and `POST / DELETE /api/active-projects` (Officer/Treasurer/President only).
  - In the **Active Projects** tab, render clean summary cards (Title, 1-sentence summary, Meeting time/location, Lead name, and editable badge: `Robot` vs. `Competition`). Imported website projects default to `Robot`. Clicking a card expands full details, including optional labeled project links and an optional cover image when an `imageUrl` is available.
  - Add an **Exec Controls** drawer in the **Active Projects** tab allowing officers to:
    1. Manually add a project or competition (`exec_curated`) with Name, Category, Summary, Meeting Info, Lead Discord/Email, optional labeled Project Links (Discord, GitHub, CAD, documentation, or website), and an optional `imageUrl`.
    2. Promote any approved website project (`site_native`) into the **Active Projects** directory with one click.
  - Render external project links as clearly labeled buttons that open with `target="_blank" rel="noopener noreferrer"`. Do not add image-upload handling in this step: `imageUrl` is an optional URL/path field reserved for a future club-hosted media service.
- **Production Verification:**
  - As an officer, add one test legacy entry (and delete it after testing) to verify creation, card expansion, and deletion on production.
  - Run the **Standard Production Smoke Test**.

### Step 4.2: Implement "Contact Lead" (Legacy) vs. "Request to Collaborate" (Site-Native)
- **Status:** `[ ]`
- **Target Files:** `api/index.py`, `projects.py`, `web/pages/project_dashboard.html`, `web/scripts/dashboards.js`
- **Task:**
  - On `exec_curated` (legacy) cards: display a **"View Contact Info"** button that opens a modal showing the lead's Discord/Email and a **"Copy Intro Message"** button.
  - On `site_native` cards: display a **"Request to Collaborate"** button that creates a `pending` collaborator request linked to the logged-in user's account (`collaborator_requests` table or additive JSON/table field).
  - **Permission Guardrail:** Pending collaborators **cannot** edit the project description or add BOM line items until the Project Lead (or an Officer) clicks **Approve** on their project card inside **Your Projects**.
- **Production Verification:**
  - Submit a collaboration request on a test site-native project, verify BOM editing remains locked while `pending`, approve the request as the project lead, and confirm collaborator access unlocks cleanly.
  - Run the **Standard Production Smoke Test**.

---

## Codex Prompt Template (Copy-Paste for Each Step)

When starting a step with Codex, paste this prompt and fill in the step number:

> Read `README.md` and `PROJECT_GUIDE_ROADMAP.md`. Implement **ONLY Step [X.Y]** from `PROJECT_GUIDE_ROADMAP.md`. Follow all Ground Rules & Regression Guardrails in `PROJECT_GUIDE_ROADMAP.md`, keep existing `project_dashboard.html`, `treasury_dashboard.html`, `lab_overview.html`, and `lab_inventory.html` functionality intact, and mark Step `[X.Y]` as `[x]` in `PROJECT_GUIDE_ROADMAP.md` when finished.
