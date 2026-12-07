// Two fixes for App Store builds, applied at prebuild.
//
// 1. Team on every target. Expo's `ios.appleTeamId` only reaches the main app
//    target, so the share extension (added by expo-sharing) can't be signed
//    on its own. Every signed target gets the same team.
//
// 2. Dev-launcher keys out of release builds. expo-dev-launcher adds a
//    `_expo._tcp` Bonjour service and an "Expo Dev Launcher uses the local
//    network…" usage string to Info.plist. Its own strip phase runs before
//    Xcode writes the final Info.plist, so they survive into App Store builds
//    (and making the phase wait for the plist creates a build cycle). Prebuild
//    for a release with HINDSITE_RELEASE=1 and they're left out entirely:
//      HINDSITE_RELEASE=1 npx expo prebuild -p ios
//    A plain prebuild keeps them, so dev-client builds still find Metro.
//
// This plugin is first in app.json's `plugins` on purpose: Expo runs mods
// last-to-first, so it sees the targets and keys other plugins add.
const { withInfoPlist, withXcodeProject } = require('expo/config-plugins')

function withTeamOnAllTargets(config) {
  const team = config.ios?.appleTeamId
  if (!team) return config
  return withXcodeProject(config, (cfg) => {
    const configs = cfg.modResults.pbxXCBuildConfigurationSection()
    for (const [key, entry] of Object.entries(configs)) {
      if (key.endsWith('_comment') || !entry.buildSettings) continue
      if (entry.buildSettings.PRODUCT_BUNDLE_IDENTIFIER && !entry.buildSettings.DEVELOPMENT_TEAM) {
        entry.buildSettings.DEVELOPMENT_TEAM = team
      }
    }
    return cfg
  })
}

function withoutDevLauncherKeys(config) {
  if (process.env.HINDSITE_RELEASE !== '1') return config
  return withInfoPlist(config, (cfg) => {
    const plist = cfg.modResults
    if (Array.isArray(plist.NSBonjourServices)) {
      plist.NSBonjourServices = plist.NSBonjourServices.filter((s) => s !== '_expo._tcp')
      if (plist.NSBonjourServices.length === 0) delete plist.NSBonjourServices
    }
    if (String(plist.NSLocalNetworkUsageDescription || '').includes('Expo Dev Launcher')) {
      delete plist.NSLocalNetworkUsageDescription
    }
    return cfg
  })
}

module.exports = function withReleaseBuild(config) {
  return withoutDevLauncherKeys(withTeamOnAllTargets(config))
}
