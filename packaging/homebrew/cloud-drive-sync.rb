cask "cloud-drive-sync" do
  # No CI job updates this file: set the version by hand for each release.
  version "2.7.1"
  sha256 :no_check

  # Releases ship one macOS build, for Apple Silicon: Cloud.Drive.Sync_<v>_aarch64.dmg.
  # There is no x64 (Intel) DMG, so this cask is arm64 only (see depends_on below).
  url "https://github.com/ciberkids/cloud-drive-sync/releases/download/v#{version}/Cloud.Drive.Sync_#{version}_aarch64.dmg"
  name "Cloud Drive Sync"
  desc "Multi-cloud bidirectional file sync for Linux, macOS, and Windows"
  homepage "https://github.com/ciberkids/cloud-drive-sync"

  depends_on arch: :arm64
  depends_on macos: ">= :catalina"

  app "Cloud Drive Sync.app"

  zap trash: [
    "~/Library/Application Support/cloud-drive-sync",
    "~/Library/Caches/cloud-drive-sync",
    "~/Library/LaunchAgents/com.cloud-drive-sync.daemon.plist",
  ]
end
