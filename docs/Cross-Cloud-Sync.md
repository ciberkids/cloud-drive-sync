# Cross-Cloud Sync

Cloud Drive Sync can copy files **between different cloud providers** without an intermediate server. To do this, point two sync pairs at the same local folder. One pair is in `download_only` mode and the other pair is in `upload_only` mode.

## How It Works

```
Source Cloud  ──download_only──▶  ~/cloud-bridge  ──upload_only──▶  Destination Cloud
```

The local folder is a bridge between the two pairs. The daemon continuously does these steps:

1. The download pair downloads new and changed files from the source provider into `~/cloud-bridge`.
2. The filesystem watcher of the upload pair detects these changes.
3. The upload pair uploads the files to the destination provider.

The data goes only through your machine: Source Cloud → your disk → Destination Cloud. No third-party server is in the path.

> **WARNING:** Deletions also go through the bridge. When you delete a file on the source, the download pair deletes the local copy. The upload pair then deletes the file on the destination. The [delete fail-safe](Daemon#delete-protection) applies to each pair.

> **NOTE:** In the UI, the **Bridges** tab makes the two pairs for you. **Relay** mode makes a `download_only` pair and an `upload_only` pair. **Mirror** mode makes two `two_way` pairs.

---

## Confirmed Working: Google Drive → Nextcloud

This is an actively used production scenario. Files download from Google Drive and upload to Nextcloud automatically.

### CLI setup

> **WARNING:** `cloud-drive-sync pair add` has no option for the sync mode. It always makes a `two_way` pair, and the pair starts to sync immediately. A `two_way` pair on the bridge folder sends changes in both directions. Thus do not use `pair add` for a bridge. Add the pairs in `config.toml` while the daemon is stopped, as in the procedure below.

To set up the bridge from the command line:

1. Add both accounts. The daemon must be running.

   ```bash
   cloud-drive-sync account add --provider gdrive
   cloud-drive-sync account add --provider nextcloud
   ```

   The Nextcloud account needs a server URL, a username and an app password. See [Provider Setup](Provider-Setup).

2. Show the account identifiers. You need them for `account_id` in the next steps.

   ```bash
   cloud-drive-sync account list
   ```

3. Stop the daemon. If the daemon runs while you edit the file, it can write over your changes.

   ```bash
   cloud-drive-sync stop
   ```

4. Add the two `[[sync.pairs]]` entries from [Equivalent config.toml](#equivalent-configtoml) to `config.toml`. Use the identifiers from step 2. For the location of the file, see [Configuration](Configuration#file-location).
5. Start the daemon.

   ```bash
   cloud-drive-sync start
   ```

You can also add a pair with its sync mode through the REST API. Send `sync_mode` in the body of `POST /api/pairs`. See [REST API reference](Daemon#rest-api-reference).

> **Same email on both accounts?** That is not a problem. The daemon identifies an account by `provider:email`. Thus `gdrive:user@gmail.com` and `nextcloud:user@gmail.com` are two different accounts.

### Equivalent config.toml

```toml
[[accounts]]
email = "user@gmail.com"
provider = "gdrive"

[[accounts]]
email = "user@gmail.com"
provider = "nextcloud"
server_url = "https://your.nextcloud.com"

[[sync.pairs]]
local_path = "/home/user/cloud-bridge"
remote_folder_id = "root"
sync_mode = "download_only"      # Google Drive → local
account_id = "user@gmail.com"
provider = "gdrive"

[[sync.pairs]]
local_path = "/home/user/cloud-bridge"
remote_folder_id = "/Documents/cloud-bridge"
sync_mode = "upload_only"        # local → Nextcloud
account_id = "user@gmail.com"
provider = "nextcloud"
```

`account add` writes the `[[accounts]]` entries for you. If the Nextcloud folder (`/Documents/cloud-bridge` here) does not exist, the daemon creates it.

---

## Other Combinations

### Example: Google Drive → Dropbox

Use the procedure in [CLI setup](#cli-setup), with these pairs. For Dropbox, `remote_folder_id = ""` is the root of your Dropbox.

```toml
[[sync.pairs]]
local_path = "/home/user/cloud-bridge"
remote_folder_id = "root"
sync_mode = "download_only"      # Google Drive → local
account_id = "user@gmail.com"
provider = "gdrive"

[[sync.pairs]]
local_path = "/home/user/cloud-bridge"
remote_folder_id = ""
sync_mode = "upload_only"        # local → Dropbox
account_id = "user@dropbox.com"
provider = "dropbox"
```

### Combinations table

| Source | Destination | Status |
|--------|-------------|--------|
| Google Drive | Nextcloud | ✅ Confirmed working |
| Google Drive | Dropbox | 🧪 Untested — please report |
| Google Drive | OneDrive | 🧪 Untested — please report |
| Google Drive | Box | 🧪 Untested — please report |
| Nextcloud | Google Drive | 🧪 Untested — please report |
| Dropbox | Google Drive | 🧪 Untested — please report |
| Any | Any | 🧪 Follow the pattern above |

If you try a combination, please [open an issue](https://github.com/ciberkids/cloud-drive-sync/issues) to tell us if it works or not. Your report helps all users.

---

## Bidirectional Cross-Cloud

To sync changes in **both directions** (a change on one side goes to the other side), use `two_way` for both pairs:

```toml
[[sync.pairs]]
local_path = "/home/user/cloud-bridge"
remote_folder_id = "root"
sync_mode = "two_way"
account_id = "user@gmail.com"
provider = "gdrive"

[[sync.pairs]]
local_path = "/home/user/cloud-bridge"
remote_folder_id = "/Documents/cloud-bridge"
sync_mode = "two_way"
account_id = "user@gmail.com"
provider = "nextcloud"
```

> **WARNING:** If both providers change the same file at almost the same time, a sync loop can occur. The daemon detects the conflict and applies the conflict strategy of the pair: `keep_both`, `newest_wins`, `ask_user`, `local_wins` or `remote_wins`. For folders with many changes, `newest_wins` is usually the most predictable strategy.

---

## Tips

- **Use a dedicated bridge folder.** Do not use an existing personal folder. On the first sync, the upload pair uploads all files that are already in the folder to the destination provider.
- **The daemon creates the bridge folder** if it does not exist when a pair starts.
- **To stop some file types from going to the destination**, add `ignore_patterns` to the upload pair. The patterns apply to the files in the local folder.

  ```toml
  [[sync.pairs]]
  local_path = "/home/user/cloud-bridge"
  ignore_patterns = ["*.tmp", "*.log"]
  ```

- **Google Docs** download as `.docx`, `.xlsx` and `.pptx` files by default (`convert_google_docs = true`). The upload pair then uploads these files to the destination provider. To stop this, do one of these:
  - Add `"*.docx"`, `"*.xlsx"` and `"*.pptx"` to `ignore_patterns` of the upload pair. This also stops the upload of all other files with these extensions.
  - Set `convert_google_docs = false` in `[sync]`. The daemon then does not download Google Docs. This setting applies to all pairs.
- **Monitor the activity log** after the first setup. Make sure that the files go through as you expect:

  ```bash
  cloud-drive-sync activity --limit 50
  ```
