import * as Haptics from 'expo-haptics'

// The app's haptic vocabulary, so the same kind of action always feels the
// same. All fire-and-forget: a device without a Taptic Engine just ignores them.
export const haptic = {
  // Moving between choices: a toggle, a chip, a segmented control, a scrubber tick.
  select: () => void Haptics.selectionAsync().catch(() => {}),
  // Committing something small: send a message, start a recording.
  tap: () => void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {}),
  // Something was saved or finished.
  success: () => void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Success).catch(() => {}),
  // About to do, or just did, something destructive.
  warning: () => void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Warning).catch(() => {}),
  // Something failed.
  error: () => void Haptics.notificationAsync(Haptics.NotificationFeedbackType.Error).catch(() => {}),
}
