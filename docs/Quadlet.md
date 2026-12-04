# Running Cloud Drive Sync as a Podman Quadlet

A Podman Quadlet is the easiest way to run Cloud Drive Sync as a permanent service on Fedora, RHEL, openSUSE or any other server with Podman. You get full `systemctl` integration: start, stop, restart, logs and start at boot. You do not need Docker Compose, and you do not write a `.service` file.

## What is a Quadlet?

A Quadlet is a small `.container` file, plus optional `.volume` files. Podman reads these files and makes a systemd service from them. Put the files in the correct directory and type `systemctl daemon-reload`. The service is then available.

- **System-wide** (runs as root or a service account): `/etc/containers/systemd/`
- **Rootless / per-user** (recommended for homelabs): `~/.config/containers/systemd/`

For services that run all the time, Quadlets are the Podman alternative to Docker Compose. They need **Podman 4.4+**. Fedora 38+, RHEL 9.2+ and openSUSE Leap 15.5+ have this version by default.

## Prerequisites

- **Podman 4.4+**

  ```bash
  podman --version
  # podman version 4.x.y or higher
  ```

- **systemd**

  ```bash
  systemctl --version
  # systemd 252 or higher is fine
  ```

If `podman --version` shows a version below 4.4, update Podman first. Older versions do not support Quadlets.

## Installation (System-Wide)

A system-wide installation runs the container as root (or as a dedicated service account). Use it on a NAS or a server where the service must start before a user logs in.

To install the system-wide service:

1. Copy the Quadlet files from the `installer/` directory of the repo into `/etc/containers/systemd/`:

   ```bash
   sudo cp installer/cloud-drive-sync.container \
              installer/cloud-drive-sync-config.volume \
              installer/cloud-drive-sync-data.volume \
              installer/cloud-drive-sync-run.volume \
            /etc/containers/systemd/
   ```

2. Open the container file:

   ```bash
   sudo $EDITOR /etc/containers/systemd/cloud-drive-sync.container
   ```

3. Remove the `#` from the `Environment=PUID=1000` and `Environment=PGID=1000` lines. Then set `PUID` and `PGID` to the numeric IDs of your host user. Then your host user owns the synced files. To find the IDs, type:

   ```bash
   id -u   # PUID
   id -g   # PGID
   ```

   > **NOTE:** These steps are for a **rootful** unit in `/etc/containers/systemd/`. There, the IDs have the same meaning in the container and on the host. For a **rootless** unit, see [Installation (Rootless Podman)](#installation-rootless-podman).

4. Remove the `#` from the `Volume=` lines for your sync folders, and change the paths. See [Customising Volume Mounts](#customising-volume-mounts) below.

5. Reload systemd, so it reads the new unit:

   ```bash
   sudo systemctl daemon-reload
   ```

6. Start the service:

   ```bash
   sudo systemctl start cloud-drive-sync.service
   ```

The service also starts at each boot. The `[Install]` section of the container file (`WantedBy=default.target`) does this.

> **NOTE:** Do not use `systemctl enable` on this service. systemd generates the unit, and `systemctl enable` does not work on generated units. The `[Install]` section replaces it.

## Installation (Rootless Podman)

Rootless mode is a good choice for homelabs. You need no root access, and the container runs fully under your own user account.

> **WARNING:** In a rootless unit, do not set `PUID` and `PGID`. In the shipped container file, these lines start with `#`. Keep the `#`. In a rootless container, the root user of the container is already your host user. With `PUID` set, the entrypoint gives all files under `/data` to a subordinate UID. Then your host user no longer owns the files in your sync folders.

> **CAUTION:** Do not add `UserNS=keep-id`. With it, the container stops at start with `Permission denied: '/app/.config'`.

To install the rootless service:

1. Create the Quadlet directory, if it does not exist:

   ```bash
   mkdir -p ~/.config/containers/systemd/
   ```

2. Copy the Quadlet files:

   ```bash
   cp installer/cloud-drive-sync.container \
      installer/cloud-drive-sync-config.volume \
      installer/cloud-drive-sync-data.volume \
      installer/cloud-drive-sync-run.volume \
      ~/.config/containers/systemd/
   ```

3. Open the container file:

   ```bash
   $EDITOR ~/.config/containers/systemd/cloud-drive-sync.container
   ```

4. Make sure that the `Environment=PUID=1000` and `Environment=PGID=1000` lines start with `#`. A container file from an earlier release sets these lines without `#`. If your file does, add the `#`.

5. Remove the `#` from the `Volume=` lines for your sync folders, and change the paths. See [Customising Volume Mounts](#customising-volume-mounts) below.

6. Reload the user-level systemd:

   ```bash
   systemctl --user daemon-reload
   ```

7. Start the service:

   ```bash
   systemctl --user start cloud-drive-sync.service
   ```

The service also starts each time you log in. The `[Install]` section of the container file does this. Do not use `systemctl --user enable`: it does not work on generated units.

> **NOTE:** To keep the service running after you log out, and to start it at boot, enable lingering for your user. This is useful on a server:
>
> ```bash
> loginctl enable-linger $USER
> ```

## Managing the Service

All the usual `systemctl` commands work. For a system-wide installation, omit `--user`.

| Task | Command |
|------|---------|
| Check status | `systemctl [--user] status cloud-drive-sync` |
| View live logs | `journalctl [--user] -u cloud-drive-sync -f` |
| Start | `systemctl [--user] start cloud-drive-sync` |
| Stop | `systemctl [--user] stop cloud-drive-sync` |
| Restart | `systemctl [--user] restart cloud-drive-sync` |
| Start at boot | Keep the `[Install]` section in the `.container` file. `systemctl enable` does not work on generated units |
| Do not start at boot | Remove the `[Install]` section, then `systemctl [--user] daemon-reload` |

When the service runs, the web management UI is at:

```
http://<server-ip>:8080
```

This is a headless deployment with no desktop session, but you get the full graphical interface. The daemon serves the web UI itself over HTTP. There is no separate web server. The default command of the container is `start --foreground --http-port 8080`. Thus the UI is on without more configuration. The `PublishPort=8080:8080` line in the Quadlet file is sufficient to reach it. It is the same UI as the desktop app, with the same request handler. Thus the browser, the CLI and the desktop app all control one daemon. For more information and the endpoint reference, see [HTTP Server (Web UI + REST API)](Daemon#http-server-web-ui--rest-api).

> **NOTE:** **A new deployment makes its own access token on its first start, and prints it.** To read the token, type `journalctl [--user] -u cloud-drive-sync | grep -A3 "First run"`. Then paste the token into the sign-in page. The daemon keeps the token in the config volume, so the token stays after a restart.

> **WARNING:** **A deployment whose config volume already exists gets no token.** Also, `PublishPort=8080:8080` publishes the port on all network interfaces of the server. This is a larger risk than on a laptop, because other people can usually reach a server. Anyone who opens the address can add or remove cloud accounts, change where your data syncs, and disable delete protection. In this case, the daemon logs a `NO AUTHENTICATION` warning at each start.
>
> To set a token, add it in the Quadlet file. Put the token in a separate file, not in the unit. Then the secret is not world-readable with the unit:
>
> ```ini
> [Container]
> EnvironmentFile=%h/.config/cloud-drive-sync/secrets.env
> ```
>
> ```bash
> install -D -m 600 /dev/null ~/.config/cloud-drive-sync/secrets.env
> echo "CDS_HTTP_TOKEN=$(openssl rand -hex 32)" > ~/.config/cloud-drive-sync/secrets.env
> ```
>
> In a system-wide unit, `%h` is the home directory of root (`/root`). Thus run the two commands as root, or use an absolute path such as `/etc/cloud-drive-sync/secrets.env`.
>
> For more protection, publish the port to loopback only (`PublishPort=127.0.0.1:8080:8080`). Then connect through an SSH tunnel:
>
> ```bash
> ssh -L 8080:localhost:8080 user@server
> # then open http://localhost:8080 on your own machine
> ```
>
> For permanent remote access, put a reverse proxy that terminates TLS in front of the port. Also set `CDS_HTTP_TOKEN`: then the daemon is protected if a client goes around the proxy. See [Authentication](Daemon#authentication).

### Letting an AI assistant manage sync

The container contains an [MCP](https://modelcontextprotocol.io) server for AI clients. It is off by default. To enable it, add these lines to the `[Container]` section of your Quadlet file:

```ini
PublishPort=127.0.0.1:8081:8081
Environment=CDS_MCP_PORT=8081
```

Then reload systemd and restart the service:

```bash
systemctl [--user] daemon-reload
systemctl [--user] restart cloud-drive-sync
```

The server is at `http://localhost:8081/mcp`. The publication to `127.0.0.1` keeps the port off the network. Thus, if the server is remote, connect through an SSH tunnel.

The server is read-only by default. To let it change the state, also set `Environment=CDS_MCP_ALLOW_WRITES=1`.

The server accepts only the host names `localhost`, `127.0.0.1` and `[::1]`. An SSH tunnel to `localhost` does not need more. If your client uses a different host name, set `CDS_MCP_ALLOWED_HOSTS` to all the host names that your clients use. Separate the names with spaces, and put quotes around the full setting: `Environment="CDS_MCP_ALLOWED_HOSTS=localhost:* nas.local:*"`. The value replaces the default list. Thus, to keep `localhost`, include it.

> **WARNING:** The value `*` disables the host check. Then a browser on a machine that can reach the port can control the endpoint.

See [MCP Server](Daemon#mcp-server-for-ai-assistants).

## Adding Accounts

The easiest way to add a cloud account is the **web UI** at `http://<server-ip>:8080`.

To add an account in the web UI:

1. Go to the **Account** tab and click **Add Account**.
2. Select your provider (Google Drive, OneDrive, Dropbox, Nextcloud, Box).
3. Follow the steps on the page:
   - For Google Drive, Dropbox and Box, open the sign-in link and sign in. Then paste the result back into the page. For Google Drive, paste the full redirect URL. For Dropbox and Box, paste only the authorization code.
   - For Nextcloud, fill in a form.

You can also add accounts from the command line, with `podman exec` in the running container:

```bash
# Google Drive (headless — prints an auth URL, paste the redirect URL back)
podman exec -it cloud-drive-sync \
  python -m cloud_drive_sync account add --provider gdrive --headless

# OneDrive (device-code flow — open a URL on any device, no redirect needed)
podman exec -it cloud-drive-sync \
  python -m cloud_drive_sync account add --provider onedrive --headless

# List accounts to verify
podman exec cloud-drive-sync \
  python -m cloud_drive_sync account list
```

For the headless authentication steps for each provider, see [Headless Authentication](Daemon#headless-authentication).

## Auto-Updates

The `.container` file contains `AutoUpdate=registry`. With it, Podman can look for a newer image in the container registry. To look each day, enable the auto-update timer of Podman. When a new release is available, Podman then restarts the service with the new image:

```bash
# System-wide
sudo systemctl enable --now podman-auto-update.timer

# Rootless
systemctl --user enable --now podman-auto-update.timer
```

To look for an update immediately, type:

```bash
podman auto-update
```

Podman pulls the new image, stops the old container and starts a new one. Your volumes and your configuration stay.

## Customising Volume Mounts

To sync host folders, add `Volume=` lines to the `[Container]` section of the `.container` file. Put the container paths under `/data/`. The image and its entrypoint use `/data` for sync folders. The daemon itself does not enforce this.

For example, to sync a media library and a documents folder:

```ini
[Container]
# ... other settings ...

Volume=/srv/media:/data/media
Volume=/home/alice/Documents:/data/documents
```

> **NOTE:** On a host where SELinux is in enforcing mode (e.g. Fedora, RHEL), the container cannot write to a bind mount without a label. Add `:Z` to each line, for example `Volume=/srv/media:/data/media:Z`. Podman then relabels the host folder and all files in it for the container.

Then add sync pairs in the web UI (or with the REST API). Use `/data/media` and `/data/documents` as the local paths.

You can mount as many folders as necessary. The daemon sees the container path. The files are at the host path on your server.

> **CAUTION:** After you change the `.container` file, reload systemd and restart the service. Otherwise the change has no effect:
>
> ```bash
> systemctl [--user] daemon-reload
> systemctl [--user] restart cloud-drive-sync
> ```

## Volumes

Podman creates three named volumes automatically. They stay when the container restarts and when the image updates. Quadlet adds the prefix `systemd-` to each volume name:

| Volume | Mount inside container | Purpose |
|--------|----------------------|---------|
| `systemd-cloud-drive-sync-config` | `/root/.config/cloud-drive-sync` | `config.toml` and sync-pair settings |
| `systemd-cloud-drive-sync-data` | `/root/.local/share/cloud-drive-sync` | OAuth credentials and sync database |
| `systemd-cloud-drive-sync-run` | `/run/cloud-drive-sync` | IPC socket, as `cloud-drive-sync/cloud-drive-sync.sock` |

To examine or back up a volume (for a system-wide unit, use `sudo`):

```bash
podman volume inspect systemd-cloud-drive-sync-config
podman volume export systemd-cloud-drive-sync-config > config-backup.tar
```

## Using the CLI from the Host

The `systemd-cloud-drive-sync-run` volume contains the IPC socket of the daemon. Thus you can run CLI commands on the host, without `podman exec`. The host must have the daemon package installed.

The CLI does not find this socket automatically. To use it, set `XDG_RUNTIME_DIR` to the mount point of the volume:

```bash
export XDG_RUNTIME_DIR=$(podman volume inspect systemd-cloud-drive-sync-run --format '{{.Mountpoint}}')
cloud-drive-sync-daemon account list
cloud-drive-sync-daemon sync
```

Set this variable only in the shell that you use for these commands. Other programs also use `XDG_RUNTIME_DIR`.

> **NOTE:** For a system-wide unit, the volume is in the storage of root. Run the commands as root.

> **CAUTION:** Do not run `status` this way. `status` reads the PID file, not the socket, so it always shows `Daemon is not running.`. It also deletes the PID file in the volume.

## Troubleshooting

**The service unit is not found after `daemon-reload`**

Make sure that all four files (`.container` and the three `.volume` files) are in the same directory. Quadlet makes the service only if all the volume files that the container file names are in that directory.

**Container exits immediately / permission errors on volumes**

First, find which type of unit you have. The fix is different for each type.

*Rootful* (`/etc/containers/systemd/`): make sure that the `PUID` and `PGID` lines do not start with `#`, and that they are the IDs of your host user (`id -u` / `id -g`). At each start, the entrypoint changes the owner of the volumes to these IDs. Thus a restart is sufficient after you change them:

```bash
sudo systemctl restart cloud-drive-sync
```

> **WARNING:** Do not remove the volumes to fix ownership. They contain your configuration, your account credentials and the sync database.

*Rootless* (`~/.config/containers/systemd/`): **do not set `PUID` and `PGID`** (keep the `#` on these lines), and do not add `UserNS=keep-id`. In a rootless container, the root user of the container is already your host user. If you set `PUID` and `PGID` to your `id -u`, they point to a subordinate UID. That is correct for a rootful unit and incorrect here. With `UserNS=keep-id`, the container stops at start with `Permission denied: '/app/.config'`.

**The container starts but nothing syncs, or writes fail on a mounted folder**

Find the UID of the daemon and the owners of the mounted folders:

```bash
podman exec cloud-drive-sync sh -c 'grep ^Uid /proc/1/status; ls -ldn /data/*'
```

- If the owners are correct but writes fail, and SELinux is in enforcing mode, add `:Z` to the `Volume=` lines. See [Customising Volume Mounts](#customising-volume-mounts).
- If a rootless unit had `PUID` set, the files on the host can belong to a large subordinate UID. To find them, type `ls -ln` on the host folder. To give the files back to your user, remove `PUID` and `PGID`, then type:

  ```bash
  podman unshare chown -R 0:0 /path/to/your/folder
  ```

**Container exits with `Permission denied: '/root/.config/cloud-drive-sync'`**

This was fixed in v2.4.0. Before v2.4.0, the remapped user could not go through `/root`, so each unit with `PUID`/`PGID` stopped at start. Pull a current image.

**Port 8080 is already in use**

Change the host port in the `PublishPort` line, for example `PublishPort=9090:8080`. Then reload systemd and restart the service.

**`podman auto-update` does not restart the service**

Make sure that the `.container` file contains `AutoUpdate=registry`. Also make sure that `podman-auto-update.timer` is active (`systemctl [--user] status podman-auto-update.timer`).
