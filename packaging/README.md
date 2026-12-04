# Packaging

Platform-specific package manager manifests for Cloud Drive Sync.

## Homebrew (macOS)

Once submitted to [homebrew-cask](https://github.com/Homebrew/homebrew-cask):

```bash
brew install --cask cloud-drive-sync
```

## Scoop (Windows)

```powershell
scoop bucket add cloud-drive-sync https://github.com/ciberkids/cloud-drive-sync
scoop install cloud-drive-sync
```

## Release Notes

- No CI job updates these manifests. On each release, set `version` in both by hand (and the version in the Scoop `url`).
- The Homebrew cask uses `sha256 :no_check` during development.
- The Scoop manifest `hash` field must be updated with the installer's SHA256 on each release. The release API gives it as each asset's `digest`.
- Releases ship one macOS DMG, for Apple Silicon (`Cloud.Drive.Sync_<v>_aarch64.dmg`), so the cask is arm64 only. Windows ships `Cloud.Drive.Sync_<v>_x64-setup.exe` (NSIS) and `Cloud.Drive.Sync_<v>_x64_en-US.msi`.
