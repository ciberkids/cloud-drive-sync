# Running Cloud Drive Sync in Docker

This guide tells you how to run the Cloud Drive Sync daemon as a Docker container. It starts with a single `docker run` command and continues to a Compose setup with many sync folders.

The image is on the **GitHub Container Registry (GHCR)** at `ghcr.io/ciberkids/cloud-drive-sync`. Docker, Podman and all OCI-compliant runtimes can pull from GHCR. You do **not** need a Docker Hub account.

---

## Available Tags

| Tag | What it is |
|-----|-----------|
| `latest` | The most recent release |
| `X.Y.Z` | A specific version, without a `v` (e.g. `2.6.0`) — pin this in production |

Pull the image:

```bash
docker pull ghcr.io/ciberkids/cloud-drive-sync:latest
```

---

## Quick Start

To start the container with one command:

```bash
docker run -d \
  --name cloud-drive-sync \
  --restart unless-stopped \
  -p 8080:8080 \
  -e PUID=$(id -u) \
  -e PGID=$(id -g) \
  -v cloud-drive-sync-config:/root/.config/cloud-drive-sync \
  -v cloud-drive-sync-data:/root/.local/share/cloud-drive-sync \
  -v ~/Documents:/data/Documents \
  ghcr.io/ciberkids/cloud-drive-sync:latest
```

Then open **http://localhost:8080** in your browser. This is the web management UI. In it, you add accounts, configure sync pairs and monitor transfers.

The container runs the daemon without a desktop, and the daemon itself serves the UI over HTTP. There is no separate web server. The default command of the image is `start --foreground --http-port 8080`. Thus the UI is already on, and you only publish the port. It is the same UI as the desktop app, with the same request handler. Thus the browser, the CLI and the desktop app all control one daemon in the same way. For more information and the endpoint reference, see [HTTP Server (Web UI + REST API)](Daemon#http-server-web-ui--rest-api).

> **NOTE:** **A new container makes its own access token on its first start, and prints it.** To find the token, type `docker logs cloud-drive-sync`. Then paste the token into the sign-in page. The daemon keeps the token in the config volume, so the token stays after a restart.

> **WARNING:** **A container that already has a config volume gets no token.** Also, `-p 8080:8080` publishes the port on all network interfaces of your host. Then anyone who can reach the port can add or remove cloud accounts, change where your data syncs, and disable delete protection. This is intentional: a new token after an upgrade would lock you out of a URL that you use. In this case, the daemon logs a `NO AUTHENTICATION` warning at each start.
>
> To set a token, use an environment variable. You do not change the command of the image:
>
> ```bash
> docker run -d --name cloud-drive-sync \
>   -p 8080:8080 \
>   -e CDS_HTTP_TOKEN="$(openssl rand -hex 32)" \
>   ...
> ```
>
> Then open the UI and paste the token one time. The browser keeps the token in an HttpOnly cookie.
>
> For more protection:
>
> - On a single machine, publish the port as `-p 127.0.0.1:8080:8080`. Then only that host can connect.
> - To connect from a different machine, use an SSH tunnel, or a reverse proxy that terminates TLS.
> - Do not forward the port from a router to the internet.
>
> See [Authentication](Daemon#authentication).

> **What those flags do:**
> - `-p 8080:8080` — publishes the web UI and the REST API on port 8080
> - `-e PUID / PGID` — makes your host user the owner of synced files, instead of root (see [File Ownership](#file-ownership-puid--pgid) below). Do not set them with rootless Podman.
> - The two named volumes keep your config and credentials when the container restarts
> - `~/Documents:/data/Documents` — mounts a host folder in the container, so the daemon can sync it

### Letting an AI assistant manage sync

The image contains an [MCP](https://modelcontextprotocol.io) server. With it, Claude Desktop, Claude Code or any MCP client can read the sync state. It can then answer questions such as "why did this file not upload?". The MCP server is **off by default**. To enable it, set an environment variable and publish the port:

```bash
docker run -d --name cloud-drive-sync \
  -p 8080:8080 \
  -p 127.0.0.1:8081:8081 \
  -e CDS_MCP_PORT=8081 \
  ...
```

Then set your client to `http://localhost:8081/mcp`. The publication to `127.0.0.1` keeps the port off the network.

The server is read-only by default: an assistant can read the state, but cannot change it. To let it change the state, add `-e CDS_MCP_ALLOW_WRITES=1`.

The server accepts only the host names `localhost`, `127.0.0.1` and `[::1]`. A published port does not change the host name that the client sends. If your client uses a different host name, set `CDS_MCP_ALLOWED_HOSTS` to all the host names that your clients use. Separate the names with spaces, for example `-e CDS_MCP_ALLOWED_HOSTS='localhost:* nas.local:*'`. The value replaces the default list. Thus, to keep `localhost`, include it.

> **WARNING:** `CDS_MCP_ALLOWED_HOSTS='*'` disables the host check. Then a browser on a machine that can reach the port can control the endpoint.

For the tool list and the security notes, see [MCP Server](Daemon#mcp-server-for-ai-assistants).

---

## Using Docker Compose

For a permanent setup, and to sync many folders, use Docker Compose.

Create a `docker-compose.yml` file. The repo also has one in `docker/docker-compose.yml`, but that file builds the image from the source code (`build:`) instead of a pull. It also has commented lines for the MCP server.

```yaml
version: "3.8"

services:
  daemon:
    image: ghcr.io/ciberkids/cloud-drive-sync:latest
    container_name: cloud-drive-sync
    restart: unless-stopped
    volumes:
      # Config and credentials (persist across restarts)
      - cloud-drive-sync-config:/root/.config/cloud-drive-sync
      - cloud-drive-sync-data:/root/.local/share/cloud-drive-sync
      # IPC socket for CLI access from host
      - cloud-drive-sync-run:/run/cloud-drive-sync
      # Your sync folders - add your own here
      - ~/Documents:/data/Documents
      - ~/Photos:/data/Photos
    ports:
      # HTTP REST API + Web UI
      - "8080:8080"
    environment:
      - XDG_RUNTIME_DIR=/run/cloud-drive-sync
      # Set to your host user/group IDs so synced files are owned by you,
      # not root.  Find them with: id -u && id -g
      - PUID=1000
      - PGID=1000

volumes:
  cloud-drive-sync-config:
  cloud-drive-sync-data:
  cloud-drive-sync-run:
```

Before you start the container, replace `PUID=1000` and `PGID=1000` with your user ID and group ID. To find them, type `id -u && id -g`.

**Start the container:**

```bash
docker compose up -d
```

**View logs:**

```bash
docker logs -f cloud-drive-sync
```

**Stop:**

```bash
docker compose down
```

Your config and data are in named Docker volumes. Thus they stay after `docker compose down` and after you recreate the container.

---

## File Ownership (PUID / PGID)

By default, the daemon runs as root in the container. When the daemon writes files into a bind-mounted folder (such as `~/Documents`), root on the host owns these files. Then you cannot edit or delete them without `sudo`.

To prevent this, set `PUID` and `PGID`:

```bash
-e PUID=$(id -u) -e PGID=$(id -g)
```

When `PUID` or `PGID` is not `0`, the container entrypoint does these steps at each start:

1. It creates a user and a group with these IDs, if they do not exist.
2. It changes the owner of the config volume, the data volume and **all of `/data`** to these IDs (`chown -R`).
3. It starts the daemon as this user. Thus your host user owns each file that the daemon writes.

> **CAUTION:** Step 2 applies to all files under `/data`, at each start. It also changes the owner of files on the host that another user owns. On a large folder, this step can take some time.

> **WARNING:** Do not set `PUID` and `PGID` with rootless Podman. There, the root user of the container is already your host user. The `chown -R` then gives your host files to a subordinate UID, and you lose ownership of them on the host. See [Quadlet](Quadlet).

**Edge cases:**
- To keep the daemon as root, set both `PUID` and `PGID` to `0`, or omit both. If only one of them is not `0`, the entrypoint uses the IDs.
- If you change `PUID` or `PGID`, the entrypoint applies the new owner at the next start. If you go back to root, the entrypoint does not change the owner of the files.

---

## Adding Accounts

When the container runs, connect your cloud storage accounts. There are two options.

### Option 1 — Web UI (recommended for all providers)

1. Open **http://localhost:8080** and go to **Account**.
2. Click **Add Account**.
3. Follow the steps on the page:
   - For Google Drive, Dropbox and Box, the page shows a sign-in link. After you sign in, paste the result back into the page. For Google Drive, paste the full URL from the browser address bar. For Dropbox and Box, paste only the authorization code.
   - For Nextcloud, fill in a form.

This option works for each supported provider. You do not need a terminal.

### Option 2 — CLI (Google Drive headless auth)

On a machine with no browser (e.g. a remote server), use the headless flow.

To add a Google Drive account from the CLI:

1. Type this command:

   ```bash
   docker exec -it cloud-drive-sync \
     python -m cloud_drive_sync account add --provider gdrive --headless
   ```

2. The command shows an authorization URL. Open the URL on any device, such as a phone or a laptop, and sign in.
3. Google then sends the browser to a `http://localhost` URL that does not load. Copy the full URL from the address bar.
4. Paste the URL at the `Enter the authorization code` prompt. You can also paste only the code.

---

## Adding Sync Pairs

A *sync pair* connects a local folder in the container to a remote folder in your cloud account.

### Via the web UI

Go to **http://localhost:8080/settings**. In **Sync Folders**, click **+ Add folder** for the account.

### Via the CLI

```bash
docker exec cloud-drive-sync \
  python -m cloud_drive_sync pair add \
  --local /data/Documents \
  --remote root \
  --account user@gmail.com
```

> **CAUTION:** Use the container path (`/data/Documents`), not the host path (`~/Documents`). The two paths are the same folder, seen from the two sides of the volume mount.

---

## Useful Commands

```bash
# Follow live logs
docker logs -f cloud-drive-sync

# Check sync status
docker exec cloud-drive-sync python -m cloud_drive_sync status

# Trigger an immediate sync
docker exec cloud-drive-sync python -m cloud_drive_sync sync

# Create the web UI sign-in account (a username and password instead of
# pasting the access token into a browser)
docker exec -it cloud-drive-sync python -m cloud_drive_sync user set alice

# Stop the container (Compose)
docker compose down

# Stop the container (plain Docker)
docker stop cloud-drive-sync
```

---

## Upgrading

To upgrade, pull the new image, then recreate the container:

```bash
docker pull ghcr.io/ciberkids/cloud-drive-sync:latest
docker compose down && docker compose up -d
```

The config and data are in named volumes. Thus you lose nothing, and the new container continues from the state of the old one.

If you pin a specific version tag, first change the `image:` line in your `docker-compose.yml`. Then run the commands above.
