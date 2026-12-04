# CloudMigrator

Self-hosted, Docker-based migration tool with a web UI. Moves users' files from **Nextcloud / ownCloud** (or any mounted file share) to **Box**, **Google Drive** or **OneDrive for Business**, with per-user mapping, pre-flight scans, delta re-runs, checksum verification and CSV reports.

Its own transfer engine talks to each platform's API directly. No rclone or other third-party sync tool is used.

## Features

| | |
|---|---|
| **Sources** | Nextcloud / ownCloud 10, read either from the server data directory (fast, no user credentials) or over WebDAV with each user's app password. Generic mounted folders (file servers, NAS). |
| **Destinations** | Box (CCG or JWT, writing into each user's account with `As-User`), Google Drive (service account with domain-wide delegation), OneDrive for Business (Graph, app-only), local/mounted folder. |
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

### Box

Create a **Custom App** in the Box Developer Console with **Server Authentication**: either *Client Credentials Grant* (simplest) or *JWT*.

- **App access level:** App + Enterprise Access
- **Application scopes:** Read and write all files and folders; Manage users
- **Advanced features:** enable **Make API calls using the as-user header**
- Have a Box admin **authorize the app** in the Admin Console (Apps → Custom Apps Manager).
- **CCG:** enter the Client ID, Client Secret and Enterprise ID. **JWT:** generate a keypair and paste the downloaded `*_config.json`.

Target users are Box **user IDs**. Auto-map fills them in by matching email to Box login. Files land in each user's own Box account, owned by them.

### Google Drive

1. Create a GCP project, enable the **Google Drive API** and **Admin SDK API**, and create a **service account** with a JSON key.
2. In the Google Admin console go to Security → API controls → **Domain-wide delegation**, add the service account's client ID with these scopes:
   `https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/admin.directory.user.readonly`
3. In CloudMigrator, paste the key JSON and set **Workspace admin email**. It's used to list users and test the connection.

Target users are email addresses.

### OneDrive for Business

1. Register an Entra ID app and add **Application** permissions `Files.ReadWrite.All` and `User.Read.All`, then **grant admin consent**. Create a client secret.
2. Enter the tenant ID, client ID and secret.
3. Each user's OneDrive must be **provisioned** first (the user has signed in once, or you pre-provision with `Request-SPOPersonalSite`).

Target users are UPNs. Names with `" * : < > ? / \ |`, reserved names (`CON`, `.lock`, …) or a trailing `.` are renamed automatically and reported in the scan. Paths over 400 characters are flagged.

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
  main.py            FastAPI: REST API + static UI, HTTP Basic auth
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

## Development

```bash
pip install -r requirements.txt
export ADMIN_PASSWORD=dev SECRET_KEY=dev CM_DB=./data/dev.db
uvicorn app.main:app --reload --port 8080
```
