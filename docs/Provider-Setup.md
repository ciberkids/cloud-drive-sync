# Provider Setup

This page tells you how to connect each cloud provider that Cloud Drive Sync supports. It covers the OAuth flows and the credentials for each provider.

## Supported Providers

| Provider | Auth Method | Setup Required |
|---|---|---|
| Google Drive | OAuth 2.0 (browser) | None — credentials embedded |
| Nextcloud | App password | Generate in Nextcloud settings |
| Dropbox | OAuth 2.0 PKCE (code paste) | None — app key embedded. Your own app is optional |
| OneDrive | Azure AD (device code) | Register app in Azure Portal |
| Box | OAuth 2.0 (code paste) | Register app in Box Developer Console |

> **NOTE:** Dropbox, OneDrive and Box are marked **Needs testing** in the [README](https://github.com/ciberkids/cloud-drive-sync#supported-providers). Their code is complete, but nobody has run them against a real account yet. Please [open an issue](https://github.com/ciberkids/cloud-drive-sync/issues) if something does not work.

> **NOTE:** The pre-built packages and the Docker image include all providers. If you install from PyPI, the providers other than Google Drive need an optional extra, for example `pip install cloud-drive-sync[nextcloud]`. The extras are `nextcloud`, `dropbox`, `onedrive`, `box` and `all-providers`.

> **NOTE:** The sign-in flow runs in the **daemon** process, not in the `cloud-drive-sync` command. Thus:
> - The daemon opens the browser on the machine where the daemon runs.
> - The daemon reads the environment variables on this page (for example `BOX_CLIENT_ID`) from its own environment. Set them before you start the daemon.
> - For a flow in which you paste a code, the `cloud-drive-sync` command usually shows the sign-in URL and asks for the code. If the daemon runs in the foreground in a terminal, that terminal asks instead.

---

## Google Drive

Google Drive needs no setup. The application contains OAuth 2.0 credentials, so you do not need a developer account or an app registration.

The daemon asks for full access to your Drive (the scope `https://www.googleapis.com/auth/drive`).

### Desktop (with browser)

```bash
cloud-drive-sync account add --provider gdrive
```

The daemon opens your default browser. Sign in with your Google account and click **Allow**.

You have 120 seconds to complete the sign-in. After that time, the request stops and you must try again.

### "App not verified" warning

Google shows a security warning for open-source apps that have not completed Google's verification process. This is expected. To continue:

1. Click **Advanced** (bottom-left of the warning screen).
2. Click **Go to Cloud Drive Sync (unsafe)**.
3. Click **Allow**.

The warning appears because the app is open-source and independently developed. It does not mean that the app is unsafe. The OAuth credentials are visible in the source code.

### Headless / Server / Docker

Use the `--headless` flag on a server, in a Docker container, or over SSH, where no browser is available.

To add the account:

1. Type this command:

   ```bash
   cloud-drive-sync account add --provider gdrive --headless
   ```

2. The command shows an authorization URL. Open that URL in **any browser**, on any device (a phone or a laptop, for example).
3. Sign in with your Google account and click **Allow**.
4. Google sends the browser to a `http://localhost/?code=...` URL. This page does not load. This is normal.
5. Copy the **full URL** from the address bar of the browser.
6. Paste the URL at the prompt and press Enter. You can also paste only the value of `code`.

The daemon gets the authorization code from the URL and completes the setup.

### Via the Web UI (Docker / HTTP mode)

Use this procedure when the daemon runs with `--http-port` (for example `http://localhost:8080`).

To add the account:

1. Open the web UI and go to the **Account** tab.
2. Select **Google Drive** in the provider list.
3. Click **Add Account**. The UI shows a **Sign in with Google Drive** button.
4. Click the button, sign in, and click **Allow**.
5. The browser shows a page that does not load. Copy the full URL from the address bar.
6. Paste the URL into the field in the web UI and click **Complete Setup**.

Dropbox and Box use the same form:

- **Box:** paste the full URL from the address bar, or only the value of `code`.
- **Dropbox:** Dropbox shows an authorization code on its own page, and the browser does not go to a `localhost` URL. Paste the code.

The daemon gets the code from a pasted URL. If the URL contains `error=` and no `code=`, the provider refused the sign-in, and the UI shows the error. The form stays open after an error. To try again, click the sign-in button again, then paste the new URL or code.

### Custom OAuth credentials (power users)

You can use the credentials of your own Google Cloud project instead of the embedded credentials. The daemon uses the first source that it finds, in this order:

1. The file `client_secret.json` in the config directory.
2. The environment variables `CDS_GOOGLE_CLIENT_ID` and `CDS_GOOGLE_CLIENT_SECRET`.
3. The embedded credentials.

**Option 1 — credentials file:**

1. Go to [Google Cloud Console](https://console.cloud.google.com/) → APIs & Services → Credentials.
2. Create an **OAuth 2.0 Client ID** (Desktop application type).
3. Download the JSON file.
4. Save it as `~/.config/cloud-drive-sync/client_secret.json` (the config directory on Linux).

The daemon finds and uses this file automatically.

**Option 2 — environment variables:**

Set the variables in the environment of the daemon, then start the daemon. For a systemd service, set them in the unit. For Docker, set them in the container environment.

```bash
export CDS_GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
export CDS_GOOGLE_CLIENT_SECRET=your-client-secret
cloud-drive-sync start
cloud-drive-sync account add --provider gdrive
```

---

## Nextcloud (App Password)

Nextcloud uses app passwords. You do not need an app registration, a developer account or an OAuth flow. You make a password in your Nextcloud settings and give it to Cloud Drive Sync.

### Generate an app password

1. Log in to your Nextcloud instance.
2. Click your avatar (top-right) → **Settings**.
3. Go to **Security** in the left sidebar.
4. Scroll down to **Devices & sessions**.
5. In the **Create new app password** field, type a name (for example `cloud-drive-sync`).
6. Click **Create new app password**.
7. Copy the password. Nextcloud shows it only one time.

### Add the account

To add the account in the desktop UI or the web UI:

1. Go to the **Account** tab.
2. Select **Nextcloud** in the provider list. The UI shows three fields.
3. Type the server URL, the username and the app password.
4. Click **Connect**. No browser window opens.

To add the account from the command line, type:

```bash
cloud-drive-sync account add --provider nextcloud
```

The command asks for:

1. **Server URL** — your Nextcloud server address, for example `https://cloud.example.com`
2. **Username** — your Nextcloud login username
3. **App password** — the password you generated above (not your usual login password). The command does not show the password when you type it.

The command asks, not the daemon. Thus this procedure also works when the daemon runs in the background, as a service or in a container.

To add the account from a script, give the values as options. The command then asks for nothing.

> **CAUTION:** Do not give the password with `--app-password` on a shared machine. Other users can see it in the process list. Use the environment variable `CDS_NEXTCLOUD_APP_PASSWORD`.

Set the variable in the shell where you type the command. The command reads it, not the daemon.

```bash
export CDS_NEXTCLOUD_APP_PASSWORD='xxxxx-xxxxx-xxxxx-xxxxx-xxxxx'
cloud-drive-sync account add --provider nextcloud \
  --server-url https://cloud.example.com --username alice
```

The daemon identifies the account by the email address in your Nextcloud profile. If the profile has no email address, it uses your display name. To see the identifier, type `cloud-drive-sync account list`. Use this identifier for `--account` in `pair add`.

### Notes

- Do not add `/remote.php/dav` to the server URL. The daemon adds the WebDAV path itself. The daemon removes a trailing slash.
- Cloud Drive Sync has no setting to turn off certificate verification. For a server with a self-signed certificate, or a certificate from your own CA, give the daemon a CA file. Refer to [Self-signed or private-CA server](#self-signed-or-private-ca-server).

### Self-signed or private-CA server

By default, the daemon accepts only a server certificate that the system trusts. For a self-signed certificate, or a certificate from a private CA, give the daemon a CA file for the account. The daemon uses the file for every connection to this account: the file list, uploads, downloads and push notifications.

> **CAUTION:** For this account, the daemon trusts only the certificates in the file. It does not also use the system store. If the server changes to a certificate from a public CA, add the account again without `--ca-bundle`.

To add the account with a CA file:

1. Get the certificate as a PEM file:
   - For a self-signed certificate, use the server certificate.
   - For a private CA, use the certificate of the CA.

   The administrator of the server can give you the file.

   > **WARNING:** If you download the certificate from the server over the network, an attacker can send you a false certificate. Compare the SHA-256 fingerprint of the file with the fingerprint on the server before you use the file.

   To save the certificate that the server sends, and show its fingerprint, type:

   ```bash
   openssl s_client -connect cloud.example.com:443 </dev/null 2>/dev/null \
     | openssl x509 -outform PEM > ~/nextcloud-ca.pem
   openssl x509 -in ~/nextcloud-ca.pem -noout -fingerprint -sha256
   ```

2. Put the file where the daemon can read it. In a container, put the file in a volume that the container mounts, and use the path in the container.
3. Add the account with `--ca-bundle`:

   ```bash
   cloud-drive-sync account add --provider nextcloud --ca-bundle ~/nextcloud-ca.pem
   ```

4. The daemon checks the file before it connects. If the file does not exist or contains no certificate, the command shows an error, and the daemon does not add the account.

The daemon stores the absolute path with the account in `config.toml`:

```toml
[[accounts]]
email = "alice@example.com"
provider = "nextcloud"
ca_bundle = "/home/alice/nextcloud-ca.pem"
```

The daemon reads the file when it starts. After you replace the file, restart the daemon.

To stop using the file, add the account again without `--ca-bundle`. Or stop the daemon, remove the `ca_bundle` line from `config.toml`, and start the daemon.

> **NOTE:** The desktop UI and the web UI have no field for the CA file. Use the command. For Docker, type `docker exec -it cloud-drive-sync python -m cloud_drive_sync account add --provider nextcloud --ca-bundle /path/in/container.pem`.

---

## Dropbox (OAuth 2.0 PKCE)

Dropbox needs no setup. The daemon contains a Dropbox app key, and the PKCE flow does not need an app secret. You can use your own Dropbox app instead (see below).

### Create a Dropbox app

This procedure is optional. Do it only if you want to use your own Dropbox app instead of the embedded app key.

1. Go to [https://www.dropbox.com/developers/apps](https://www.dropbox.com/developers/apps) and sign in.
2. Click **Create app**.
3. Choose **Scoped access**.
4. Choose **Full Dropbox** (or **App folder** if you want to limit access to one folder).
5. Give the app a name (for example `my-cloud-drive-sync`). This name must be unique on Dropbox.
6. Click **Create app**.
7. On the app settings page, copy the **App key**.
8. Go to the **Permissions** tab and enable these permissions:
   - `files.metadata.read`
   - `files.metadata.write`
   - `files.content.read`
   - `files.content.write`
9. Click **Submit** at the bottom of the Permissions tab.
10. Set `DBX_APP_KEY` to your app key in the environment of the daemon. Then restart the daemon.

You do not need a redirect URI. The daemon uses the flow in which Dropbox shows the code on the screen.

### Add the account

To add the account:

1. Type this command:

   ```bash
   cloud-drive-sync account add --provider dropbox
   ```

2. The daemon opens your browser. Sign in and click **Allow**.
3. Dropbox shows an authorization code. Copy the code.
4. Paste the code at the prompt and press Enter.

### Headless

To add the account without a browser on the daemon machine:

1. Type this command:

   ```bash
   cloud-drive-sync account add --provider dropbox --headless
   ```

2. The command shows an authorization URL. Open the URL in any browser and click **Allow**.
3. Dropbox shows an authorization code. Copy the code.
4. Paste the code at the prompt and press Enter.

---

## OneDrive (Azure AD)

OneDrive needs a free application registration in the Azure Portal. You do not need a paid Azure subscription. A free Microsoft account is sufficient.

The daemon signs in with the device code flow. You open a Microsoft page on any device and type a short code. This flow is the same in the CLI, the web UI, the desktop app and Docker. It needs no redirect URL and no code paste.

### Register an app in Azure

1. Go to [https://portal.azure.com](https://portal.azure.com) and sign in with any Microsoft account.
2. Search for **App registrations** in the top search bar and open it.
3. Click **New registration**.
4. Fill in:
   - **Name**: `Cloud Drive Sync` (or any name)
   - **Supported account types**: select **Accounts in any organizational directory and personal Microsoft accounts**
   - **Redirect URI**: leave it empty. The device code flow does not use one.
5. Click **Register**.
6. On the overview page, copy the **Application (client) ID**. You need it when you add the account.
7. Go to **Authentication** in the left sidebar.

   > **NOTE:** If you skip the next step, Microsoft refuses the device code sign-in.

8. Under **Advanced settings**, set **Allow public client flows** to **Yes**. Click **Save**.
9. Go to **API permissions** in the left sidebar.
10. Click **Add a permission** → **Microsoft Graph** → **Delegated permissions**.
11. Search for and enable:
    - `Files.ReadWrite.All`
    - `User.Read`
12. Click **Add permissions**.
13. If you are an admin and the portal asks you, click **Grant admin consent**. Personal accounts do not need this step.

The daemon also requests `offline_access` at sign-in, so that it can refresh the token.

### Give the client ID to the daemon

The daemon needs the client ID from step 6. It uses the first of these sources that has a value:

1. The `--client-id` option of `account add`, or the **Client ID** field on the **Accounts** page.
2. The environment variable `CDS_ONEDRIVE_CLIENT_ID`, in the environment of the daemon.

The CLI also reads `CDS_ONEDRIVE_CLIENT_ID` from the shell where you type the command, and sends it to the daemon.

If no source has a client ID, the daemon refuses the sign-in at once and tells you how to give one. It also refuses a value that is not a client ID, for example the app name.

### Add the account

To add the account from the CLI:

1. Type this command, with your client ID:

   ```bash
   cloud-drive-sync account add --provider onedrive --client-id 11111111-2222-3333-4444-555555555555
   ```

2. The command shows a verification URL and a code. For example:

   ```
   To sign in, open this address on any device:

     https://microsoft.com/devicelogin

   Enter this code: ABCD-EFGH
   ```

3. Open the verification URL on any device.
4. Type the code.
5. Sign in with your Microsoft account and approve the access that the app asks for.
6. Wait. The command finds the approval and shows `Account added:` with your address. You do not paste anything.

The code is valid for 15 minutes. If it expires, type the command again. If you press Ctrl+C, the command stops waiting, but the daemon still adds the account when you approve.

To add the account from the web UI or the desktop app:

1. Open the **Accounts** page.
2. Select **OneDrive**.
3. Type the client ID in the **Client ID** field. You can leave the field empty if the daemon has `CDS_ONEDRIVE_CLIENT_ID`.
4. Click **Add Account**.
5. The page shows a link and a code. Open the link on any device and type the code.
6. Sign in with your Microsoft account and approve the access.
7. Wait. The page shows the new account when the approval arrives.

> **NOTE:** Up to v2.7.2, the code went only to the daemon's terminal and log, and the daemon had no way to receive a client ID ([#81](https://github.com/ciberkids/cloud-drive-sync/issues/81)).

### After a restart

The daemon keeps the sign-in in its encrypted credentials file: the account and the token cache. After a restart, it does not ask for a new code. It refreshes the token on its own and saves each new token in the same file. It writes no other token file.

If the credentials file has no saved sign-in, the account shows as disconnected, and the log tells you to sign in again. A file written by v2.7.2 or earlier has no saved sign-in.

If Microsoft refuses to refresh the token, the sync of the account fails, and the log tells you to sign in again. For example, this occurs after you revoke the app's access.

To sign in again, add the account again.

The daemon accepts personal Microsoft accounts and work or school accounts.

> **NOTE:** Up to v2.7.2, the OneDrive sign-in did not work. The daemon asked Microsoft for a reserved scope, which the sign-in library refuses. It also kept only the first token, so each restart needed a new code ([#102](https://github.com/ciberkids/cloud-drive-sync/issues/102)).

---

## Box (OAuth 2.0)

Box needs a free custom app in the Box Developer Console.

> **NOTE:** When the daemon deletes a file or a folder on Box, Box moves it to the trash, unless your Box enterprise is set to delete items permanently. Up to v2.7.1, remote deletes on Box did not work ([#97](https://github.com/ciberkids/cloud-drive-sync/issues/97)): a file you deleted locally stayed on Box.

### Create a Box app

1. Go to [https://app.box.com/developers/console](https://app.box.com/developers/console) and sign in.
2. Click **Create New App**.
3. Select **Custom App**.
4. Select **OAuth 2.0** as the authentication method.
5. Give the app a name (for example `Cloud Drive Sync`) and click **Create App**.
6. On the **Configuration** tab:
   - Copy the **Client ID** and the **Client Secret**. You need both.
   - Under **Redirect URIs**, add `http://localhost:8400`.
   - Click **Save Changes**.
7. On the **Configuration** tab, scroll to **Application Scopes** and enable:
   - **Read all files and folders stored in Box**
   - **Write all files and folders stored in Box**
8. Click **Save Changes**.

### Add the account

The daemon reads the Client ID and the Client Secret from one of these sources:

- The environment variables `BOX_CLIENT_ID` and `BOX_CLIENT_SECRET`, in the environment of the daemon.
- The file `~/.config/cloud-drive-sync/box_client_config.json`, with the content `{"client_id": "...", "client_secret": "..."}`.

The daemon needs these values only when you add the account. It stores them with the account credentials.

> **CAUTION:** Set the environment variables before you start the daemon. If you set them only in the shell where you type `cloud-drive-sync account add`, the daemon does not see them.

To add the account:

1. Set the credentials and start the daemon:

   ```bash
   export BOX_CLIENT_ID=your-client-id
   export BOX_CLIENT_SECRET=your-client-secret
   cloud-drive-sync start
   ```

2. Type this command:

   ```bash
   cloud-drive-sync account add --provider box
   ```

3. The daemon opens your browser. Sign in to Box and click to grant access.
4. Box sends the browser to your redirect URI. Nothing listens there, so the page does not load.
5. Copy the full URL from the address bar. You can also copy only the value of the `code` parameter.
6. Paste the URL or the code at the prompt and press Enter.

### Headless

To add the account without a browser on the daemon machine:

1. Make the credentials available to the daemon, as in the procedure above.
2. Type this command:

   ```bash
   cloud-drive-sync account add --provider box --headless
   ```

3. The command shows an authorization URL. Open the URL in any browser and sign in to Box.
4. Copy the full URL from the address bar, or only the value of the `code` parameter.
5. Paste the URL or the code at the prompt and press Enter.

---

## Troubleshooting

**"redirect_uri_mismatch" error**
The redirect URI in your app registration is not the same as the URI that the daemon sends. OneDrive and Dropbox use no redirect URI: OneDrive uses the device code flow. For Box, the daemon sends no redirect URI, so Box uses the URI in your app configuration.

**Google "access_denied" after clicking Allow**
Organization policies on the Google account can block OAuth apps. Try with a personal Gmail account, or ask a Google Workspace admin to approve the app.

**Nextcloud "401 Unauthorized"**
Make sure that you use an **app password**, not your usual Nextcloud login password. You generate app passwords in Settings → Security → Devices & sessions.

**Box "client_id and client_secret are required"**
The daemon did not find the Box credentials. Set `BOX_CLIENT_ID` and `BOX_CLIENT_SECRET` in the environment of the daemon and restart the daemon. Or create `~/.config/cloud-drive-sync/box_client_config.json`. The daemon uses these values only when you add the account, not during sync.
