# CloudMigrator

Self-hosted, Docker-based migration tool with a web UI. Moves users' files from **Nextcloud / ownCloud** (or any mounted file share) to **Box**, **Google Drive** or **OneDrive for Business**, with per-user mapping, pre-flight scans, delta re-runs, checksum verification and CSV reports.

Its own transfer engine talks to each platform's API directly. No rclone or other third-party sync tool is used.

## Features

| | |
|---|---|
| **Sources** | Nextcloud / ownCloud 10, read either from the server data directory (fast, no user credentials) or over WebDAV with each user's app password. Generic mounted folders (file servers, NAS). |
| **Destinations** | Box, Google Drive, OneDrive for Business, local/mounted folder. Each user's files land in their own account. |
| **Browser sign-in** | **Sign in with Box** (admin account), **Grant admin consent** for Microsoft 365 (fills in the tenant for you), and Google either by service account or with **per-user sign-in links**. Pasting keys still works for Box CCG/JWT and Google service accounts. |
| **User mapping** | Load users from the source (OCS API or data dir), auto-map by email against the destination's directory, map by hand, or import/export CSV. |
| **Scan (pre-flight)** | Per-user file count and size, what's new or changed since the last run, and names or paths the destination will reject or rename. Issues can be downloaded as CSV. |
| **Migrate** | Parallel users × parallel threads, chunked uploads for large files, retries with back-off on 429/5xx/`Retry-After`, original modified times preserved, empty folders kept. |
| **Delta / resume** | A per-file ledger means re-runs copy only new or changed files. Use this for the final pass before cutover, or to resume after a stop or crash. |
| **Verification** | Box: SHA-1. Google: MD5. OneDrive/local: size. The result is recorded per file. |
| **Reports** | Project summary CSV, per-user item CSV (every file, target path, hash, status, error), issues CSV. |
| **Security** | HTTP Basic login on the UI. Connection secrets and app passwords are encrypted at rest (Fernet, key from `SECRET_KEY`). The source is mounted read-only. |

## Quick start

```bash
git clone https://github.com/AndyXheli/CloudMigrator.git && cd CloudMigrator
cp .env.example .env
# set ADMIN_PASSWORD and SECRET_KEY (openssl rand -hex 32)
# edit docker-compose.yml: point the /source mount at your Nextcloud/ownCloud data directory
docker compose up -d --build
```

Open `http://<host>:8080` and sign in with `ADMIN_USER` / `ADMIN_PASSWORD`.

> Keep `SECRET_KEY` safe. If you lose it, the stored credentials can't be decrypted and you'll have to enter them again.

## Workflow

1. **Connections:** add the source (Nextcloud/ownCloud) and the destination (Box / Google / OneDrive), then click **Test** on each.
2. **Projects → New project:** pick the source, the destination and an optional destination folder (for example `Nextcloud Migration`), which is created in each user's root.
3. **Load source users → Auto-map.** Fix any unmapped rows inline or by CSV. For WebDAV mode, set each user's app password, either inline or as the third CSV column.
4. **Scan** everyone. Review sizes and issues (renamed characters, path length, oversized files).
5. **Migrate** in waves: select users and run. Watch progress under **Jobs**.
6. **Delta pass:** re-run Migrate just before cutover. Only new or changed files are copied.
7. Download the **Report CSV** for sign-off.

## Source setup

### Nextcloud / ownCloud: data directory mode (recommended)

Run the container on the Nextcloud host, or anywhere the data directory is mounted, and mount it read-only:

```yaml
volumes:
  - /var/www/nextcloud/data:/source:ro
```

Files are read from `<datadir>/<user>/files/`. The image runs as uid 33 (`www-data`) so it can read the directory. Change `user:` in the compose file if your install uses a different owner. For the user list and emails, add **Server URL** + **admin user / password** (the OCS provisioning API). Without them, users are taken from the folder names.

Don't use this mode with **server-side encryption** enabled, **ownCloud Infinite Scale** (which doesn't store plain files), or data on **external storage**. Use WebDAV for those.

### Nextcloud / ownCloud: WebDAV mode

- **Server URL:** e.g. `https://cloud.contoso.com`
- **WebDAV path:** default `/remote.php/dav/files/{user}/`, which works for Nextcloud and ownCloud 10.
- **Admin credentials:** used to list users and emails.
- **Per-user app passwords:** WebDAV can only read a user's files as that user. Generate app passwords (Settings → Security, or with `occ` on newer Nextcloud versions), then import them via CSV: `source_user,target_user,source_password`.

## Destination setup

### Browser sign-in basics

The sign-in flows send your browser back to **`<CloudMigrator URL>/oauth/callback`**. Register that exact URL as the redirect URI on each app. The connection form shows the value to use.

- `http://localhost:8080/oauth/callback` works for Box, Microsoft and Google while you use the UI on the host itself. Anything else must be `https://`.
- Behind a reverse proxy, or for Google per-user links (which end users open from their own PCs), set **`CM_PUBLIC_URL`** to the address people reach CM on, e.g. `https://migrate.contoso.com`.
- **Register the apps once and reuse them** for every customer: put their IDs in `.env` (`CM_BOX_CLIENT_ID/SECRET`, `CM_MS_CLIENT_ID/SECRET`, `CM_GOOGLE_CLIENT_ID/SECRET`). New connections can then leave client ID/secret blank. Each customer's admin just signs in or consents.
- Refresh tokens are stored encrypted. **Sign out** on the connection card deletes them.

### Box

**Option A: Sign in with Box (recommended)**

1. In the Box Developer Console create a **Custom App** with **User Authentication (OAuth 2.0)**.
2. Scopes: *Read and write all files and folders*, *Manage users*. Advanced features: **Make API calls using the as-user header**.
3. Add the redirect URI (see above) and copy the client ID/secret.
4. In CloudMigrator choose *Sign in with Box*, save, and sign in as a **Box Admin or Co-Admin** (Co-Admins need the *Manage users* permission). The app may need to be enabled in the Admin Console (Apps → Custom Apps Manager), depending on the enterprise's app policy.

Box refresh tokens are single-use and last 60 days unused. CloudMigrator rotates and saves them automatically. If a connection sits idle for over 60 days, sign in again.

**Option B: CCG or JWT (server authentication).** Create a Custom App with *Server Authentication*, App + Enterprise Access, the same scopes, and as-user enabled. A Box admin must **authorize the app** in the Admin Console. Then enter the Client ID/Secret + Enterprise ID (CCG), or paste the `*_config.json` (JWT).

Target users are Box **user IDs**. Auto-map fills them in by matching email to Box login.

### OneDrive for Business

1. Register an **Entra ID app**: *Accounts in any organizational directory* (multi-tenant) if you'll use it for several customers.
2. Add a **Web** platform redirect URI (see above). Add **Application** permissions on Microsoft Graph: `Files.ReadWrite.All`, `User.Read.All`. Create a client secret.
3. In CloudMigrator, create the connection (client ID/secret, or blank if set in `.env`) and click **Grant admin consent**. A Global Admin of the customer tenant signs in and accepts. The tenant ID is saved automatically.
4. Permissions can take a few minutes to apply after consent. Click **Test** after that.
5. Each user's OneDrive must be **provisioned** first (the user has signed in once, or you pre-provision with `Request-SPOPersonalSite`).

Target users are UPNs. Names with `" * : < > ? / \ |`, reserved names (`CON`, `.lock`, …) or a trailing `.` are renamed automatically and reported in the scan. Paths over 400 characters are flagged.

### Google Drive

Google doesn't let one admin sign-in write into other users' Drives. Pick one of two modes:

**Service account (no user action, best for large migrations)**

1. Create a GCP project, enable the **Google Drive API** and **Admin SDK API**, and create a **service account** with a JSON key.
2. In the Google Admin console go to Security → API controls → **Domain-wide delegation**, and add the service account's client ID with the scopes
   `https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/admin.directory.user.readonly`
3. Paste the key JSON and set **Workspace admin email**.

**Per-user sign-in links (OAuth, no keys to create)**

1. In GCP, enable the Drive API and Admin SDK API. Configure the **OAuth consent screen** as **Internal**, which avoids Google's verification for the Drive scope. Create an **OAuth client ID** of type *Web application* with the redirect URI from above.
2. Create the connection in *Each user signs in via a link* mode. Optionally click **Sign in as Workspace admin** so the tool can list users for auto-mapping.
3. On the project page, **Copy link** per user, or download **Sign-in links CSV** and mail-merge it. Each user opens their link, signs in with the mapped account and allows Drive access. The row then shows *connected*.
4. Migrations only start for users who have connected. A sign-in with the wrong Google account is rejected.

## Settings (per project)

| Setting | Default | Notes |
|---|---|---|
| Transfer threads per user | 4 | Parallel file uploads per user |
| Users in parallel | 2 | Total concurrency = threads × users. Start at 4×2–4 for Box and Google, then raise while watching for throttling in the log. |
| If file exists | Overwrite | Box: uploads a new version. Google/OneDrive: replaces content. Choose **Skip** to never touch existing files. |
| Max file size (GB) | 0 (off) | Set to your Box plan's upload limit so oversized files are flagged during the scan. |

## What is *not* migrated (v1)

- Shares and public links, permissions, comments, tags, version history and trash
- Group folders / external storage in data-directory mode (use WebDAV)
- Deletions: files removed from the source after a run are **not** deleted in the destination

## Architecture

```
app/
  main.py            FastAPI: REST API + static UI, HTTP Basic auth, sign-in callback/invite routes
  oauth.py           Sign-in state, redirect URI, result pages
  engine.py          Job runner: scan / migrate, delta ledger, verification, retries
  db.py              SQLite (WAL) at /data/cloudmigrator.db
  crypto.py          Fernet encryption of stored secrets
  net.py             Retrying HTTP client, token cache
  connectors/
    nextcloud.py     Data-dir + WebDAV source, OCS user listing
    local.py         Mounted-folder source/target
    box.py           CCG/JWT, As-User, simple + chunked upload sessions
    gdrive.py        Service-account impersonation, resumable uploads
    onedrive.py      Graph app-only, upload sessions
  static/            Single-page UI (vanilla JS)
```

Adding a platform means subclassing `Connector` (and `SourceUser` / `TargetUser`) in `app/connectors/` and registering it in `connectors/__init__.py`. The UI builds its forms from the connector's `FIELDS`.

## Environment variables

| Variable | Purpose |
|---|---|
| `ADMIN_USER` / `ADMIN_PASSWORD` | UI login |
| `SECRET_KEY` | Encrypts stored credentials and tokens |
| `CM_PUBLIC_URL` | External URL, used to build redirect URIs and per-user links |
| `CM_BOX_CLIENT_ID` / `CM_BOX_CLIENT_SECRET` | Server-wide Box OAuth app (optional) |
| `CM_MS_CLIENT_ID` / `CM_MS_CLIENT_SECRET` | Server-wide Entra app (optional) |
| `CM_GOOGLE_CLIENT_ID` / `CM_GOOGLE_CLIENT_SECRET` | Server-wide Google OAuth client (optional) |
| `CM_MAX_JOBS` | Jobs that may run at the same time (default 2) |

## Development

```bash
pip install -r requirements.txt
export ADMIN_PASSWORD=dev SECRET_KEY=dev CM_DB=./data/dev.db
uvicorn app.main:app --reload --port 8080
```
