# Installation

The pre-built packages contain the **desktop UI** and the **sync daemon**. You do not install or configure the daemon separately.

> **NOTE:** This page is about the desktop app. For a server or a NAS, see [Docker](Docker) for containers, or [Quadlet](Quadlet) for containers that systemd manages. To use a desktop package on a server, see [Headless Servers](#headless-servers-no-desktop).

---

## Quick Install (Linux)

The install script finds your distribution and downloads the applicable package. It asks no questions, but `sudo` asks for your password. To run it, type:

```bash
curl -fsSL https://raw.githubusercontent.com/ciberkids/cloud-drive-sync/main/install.sh | bash
```

The script does these steps:

1. It installs the standalone daemon as `~/.local/bin/cloud-drive-sync-daemon`.
2. It installs the desktop UI:
   - Fedora, RHEL, CentOS, Rocky Linux, AlmaLinux: the `.rpm` package.
   - Debian, Ubuntu, Pop!_OS, Linux Mint: the `.deb` package.
   - A distribution whose `ID_LIKE` value in `/etc/os-release` names one of the distributions above, for example Oracle Linux or elementary OS: the package of that distribution.
   - All other distributions, openSUSE included: the AppImage, as `~/.local/bin/cloud-drive-sync-ui.AppImage`. The AppImage adds no command and no menu entry. To start the UI, run this file.
3. It installs the systemd user service `cloud-drive-sync-daemon` in `~/.config/systemd/user/` and enables it. This service runs the daemon from `~/.local/bin`.
4. It warns you if `~/.local/bin` is not on your `PATH`.

The script is for Linux on x86_64 only, because the release has Linux builds for x86_64 only. On a different platform, the script stops with an error before it downloads a file.

The script does not start the daemon. To start it, type:

```bash
systemctl --user start cloud-drive-sync-daemon
```

For a manual install, use the steps for your platform below.

---

## Linux

> **NOTE:** The `.deb` and `.rpm` packages start a tray icon when you log in (`cloud-drive-sync-ui --tray`). The tray icon does not start the daemon. Thus you must enable the systemd service, as the steps below show.

### Debian / Ubuntu / Mint (.deb)

To install the `.deb` package:

1. Download the latest `.deb` file from the [releases page](https://github.com/ciberkids/cloud-drive-sync/releases/latest).
2. Install the package and its dependencies:

   ```bash
   sudo dpkg -i Cloud.Drive.Sync_*.deb
   sudo apt-get install -f          # installs missing dependencies
   ```

3. Enable the daemon and start it. The daemon then also starts when you log in:

   ```bash
   systemctl --user enable --now cloud-drive-sync-daemon
   ```

4. Start the desktop UI:

   ```bash
   cloud-drive-sync-ui
   ```

> **NOTE:** You can also download the package with the `gh` CLI:
> ```bash
> gh release download --repo ciberkids/cloud-drive-sync --pattern '*.deb' --dir /tmp
> sudo dpkg -i /tmp/Cloud.Drive.Sync_*.deb
> sudo apt-get install -f
> ```

---

### Fedora / RHEL / openSUSE (.rpm)

To install the `.rpm` package:

1. Download the latest `.rpm` file from the [releases page](https://github.com/ciberkids/cloud-drive-sync/releases/latest).
2. Install the package:

   ```bash
   sudo rpm -U Cloud.Drive.Sync-*.x86_64.rpm
   ```

   If `rpm` shows missing dependencies on Fedora or RHEL, use `sudo dnf install ./Cloud.Drive.Sync-*.x86_64.rpm` instead. `dnf` also installs the dependencies.

3. Enable the daemon and start it. The daemon then also starts when you log in:

   ```bash
   systemctl --user enable --now cloud-drive-sync-daemon
   ```

4. Start the desktop UI:

   ```bash
   cloud-drive-sync-ui
   ```

> **NOTE:** You can also download the package with the `gh` CLI:
> ```bash
> gh release download --repo ciberkids/cloud-drive-sync --pattern '*.rpm' --dir /tmp
> sudo rpm -U /tmp/Cloud.Drive.Sync-*.x86_64.rpm
> ```

---

### AppImage (any distro)

The AppImage needs no installation and no root access.

To download and run it with the `gh` CLI:

```bash
# Download the latest AppImage
gh release download --repo ciberkids/cloud-drive-sync --pattern '*.AppImage' --dir ~/bin
chmod +x ~/bin/Cloud.Drive.Sync_*.AppImage

# Run it
~/bin/Cloud.Drive.Sync_*.AppImage
```

You can also download it from the [releases page](https://github.com/ciberkids/cloud-drive-sync/releases/latest). Make the file executable, then double-click it in your file manager.

The AppImage contains the daemon. When no daemon is running, the AppImage starts its own daemon. You do not need a systemd service.

---

### Flatpak (any distro)

```bash
# Download the Flatpak bundle
wget https://github.com/ciberkids/cloud-drive-sync/releases/latest/download/cloud-drive-sync.flatpak

# Install for the current user (no root needed)
flatpak install --user cloud-drive-sync.flatpak

# Launch
flatpak run com.cloud_drive_sync.app
```

The Flatpak contains the daemon as a sidecar binary. You do not install the daemon separately. When no daemon is running, the app starts the daemon.

> **NOTE:** The bundle uses the GNOME 46 runtime (`org.gnome.Platform//46`). If `flatpak install` cannot find the runtime, add Flathub and install the runtime first:
> ```bash
> flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
> flatpak install --user flathub org.gnome.Platform//46
> ```

---

## macOS

> **NOTE:** The release has a build for Apple Silicon (`aarch64`) only. There is no build for Intel Macs.

To install the app:

1. Download the `.dmg` disk image from the [latest release](https://github.com/ciberkids/cloud-drive-sync/releases/latest).
2. Open the `.dmg` file.
3. Drag **Cloud Drive Sync** into your **Applications** folder.
4. Open the app from Launchpad or Spotlight.

On the first start, the app asks for permission to manage files in your sync folders.

> **NOTE:** A Homebrew cask is not available yet. When it is available, this is the command:
> ```bash
> brew install --cask cloud-drive-sync
> ```

---

## Windows

To install the app:

1. Download the installer (`.msi` or `.exe`) from the [latest release](https://github.com/ciberkids/cloud-drive-sync/releases/latest).
2. Run the installer and follow the prompts. The `.exe` installer installs the app for the current user only.
3. Start **Cloud Drive Sync** from the Start menu. The app shows an icon in the system tray.

The desktop app starts the daemon as a background process when no daemon is running.

> **NOTE:** A Scoop package is not available yet. When it is available, this is the command:
> ```bash
> scoop install cloud-drive-sync
> ```

---

## After Installation

To start to sync:

1. Open the app.
2. Go to **Account** and sign in to your cloud provider (Google Drive, Dropbox, OneDrive, Nextcloud, or Box).

   > **NOTE:** Packages up to v2.7.0 support Google Drive only ([#78](https://github.com/ciberkids/cloud-drive-sync/issues/78)). To use another provider, install v2.7.1 or later, or use the [Docker](Docker) image. To see what your installation supports, type `cloud-drive-sync-daemon self-check`.

3. Go to **Settings**. In **Sync Folders**, click **+ Add folder** to add a sync pair (a local folder ↔ a remote folder).
4. Sync starts automatically. To monitor progress, open the **Status** page.

For CLI usage and advanced configuration, see [CLI](CLI) and [Daemon](Daemon).

## Headless Servers (no desktop)

On a server or a NAS with no desktop session, you can use more than the CLI. The daemon can serve the web UI over HTTP from its own process. This is the same UI that the desktop app shows.

The packaged installs do not enable the HTTP server. (The Docker and Quadlet images enable it.) The packaged systemd unit runs `start --foreground` with no HTTP port.

> **NOTE:** The packages install the command as `cloud-drive-sync-daemon`. The [CLI](CLI) reference uses the short name `cloud-drive-sync` for the same command.

To enable the web UI:

1. Open an override file for the service:

   ```bash
   systemctl --user edit cloud-drive-sync-daemon
   ```

2. Add these lines. Keep the empty `ExecStart=` line: it clears the original value, and systemd does not accept a service with two `ExecStart` lines.

   ```ini
   [Service]
   ExecStart=
   ExecStart=/usr/bin/cloud-drive-sync-daemon start --foreground --http-port 8080
   ```

   If you used the [quick install](#quick-install-linux) script, the service runs `%h/.local/bin/cloud-drive-sync-daemon`. To see the path that your service uses, type `systemctl --user cat cloud-drive-sync-daemon`.

3. Reload systemd and restart the service:

   ```bash
   systemctl --user daemon-reload
   systemctl --user restart cloud-drive-sync-daemon
   ```

4. Open `http://<server-ip>:8080`.

> **NOTE:** A **new** install makes an access token on its first start. The daemon keeps the token in `~/.config/cloud-drive-sync/config.toml`, under `[http] token`. The daemon prints the token only if the HTTP port is on at that first start. With the steps above, the first start had no HTTP port. Thus, read the token from the config file:
>
> ```bash
> grep -A2 '^\[http\]' ~/.config/cloud-drive-sync/config.toml
> ```
>
> If the HTTP port was on at the first start, the journal also shows the token: `journalctl --user -u cloud-drive-sync-daemon | grep -A3 "First run"`.

> **WARNING:** An install that **already had a config file** gets no token. Its HTTP port then has no authentication, and the daemon listens on all network interfaces. Anyone who can reach the port can add or remove cloud accounts, change where data syncs, and disable delete protection. To protect the port, do one of these steps:
>
> - Set a token. Type `cloud-drive-sync-daemon gen-token`, then add `--http-token <token>` to the `ExecStart` line. Or set `Environment=CDS_HTTP_TOKEN=<token>` in the override file. The environment variable keeps the token out of the process list.
> - Create a web UI account: `cloud-drive-sync-daemon user set <name>`.
> - Bind the port to loopback with `--http-host 127.0.0.1`. Then connect through an SSH tunnel: `ssh -L 8080:localhost:8080 user@server`.
>
> See [Authentication](Daemon#authentication).

A token is not easy to type in a browser. Thus you can create **one account** with a username and a password. Use `cloud-drive-sync-daemon user set <name>` on the server, or **Create an account with a username and password** on the sign-in page. The sign-in page shows this option only when a token is set. Your token continues to work for scripts.

> **CAUTION:** Behind a reverse proxy that terminates TLS, also set `[http] trust_proxy = true`. Without it, the daemon does not mark the session cookie `Secure`. See [Signing in to the web UI](Daemon#signing-in-to-the-web-ui).

For a headless install in a container, use [Docker](Docker) or [Quadlet](Quadlet). Their images enable the HTTP UI by default.
