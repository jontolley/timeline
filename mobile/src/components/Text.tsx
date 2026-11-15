import type { ComponentProps } from 'react'
import { Text as RNText, TextInput as RNTextInput } from 'react-native'
import { useTheme } from '@/theme'

// The app's Text and TextInput. Import these instead of react-native's.
//
// Dynamic Type still scales text, but only up to MAX_FONT_SCALE: most pills,
// chips, buttons and rows have fixed heights, and past this point their text
// clips or pushes neighbours off-screen. Raise the cap as those containers move
// to minHeight + padding. (React 19 ignores defaultProps on function
// components, so this can't be set globally on react-native's own Text.)
export const MAX_FONT_SCALE = 1.35

export function Text(props: ComponentProps<typeof RNText>) {
  return <RNText maxFontSizeMultiplier={MAX_FONT_SCALE} {...props} />
}

// Also tints the caret and selection, which otherwise stay system blue.
export function TextInput(props: ComponentProps<typeof RNTextInput>) {
  const t = useTheme()
  return <RNTextInput maxFontSizeMultiplier={MAX_FONT_SCALE} selectionColor={t.tint} {...props} />
}
