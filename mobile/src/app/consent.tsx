import { useMemo, useState } from 'react'
import { ActivityIndicator, Linking, Pressable, ScrollView, StyleSheet, View } from 'react-native'
import { SafeAreaView } from 'react-native-safe-area-context'
import type { SFSymbol } from 'expo-symbols'
import { Text } from '@/components/Text'
import { Icon } from '@/components/ui'
import { haptic } from '@/lib/haptics'
import { useAuthStore } from '@/store/auth'
import { cardShadow, font, useTheme, type Theme } from '@/theme'

// One-time permission to send moments to the AI providers, shown after
// sign-in until the account agrees (App Store rule 5.1.2). The server keeps
// the answer, so it's asked once per account, not once per phone. The only
// way past it is agreeing or signing out: chat, search and captions all
// depend on these providers.

const POINTS: { icon: SFSymbol; title: string; body: string }[] = [
  {
    icon: 'bubble.left.and.text.bubble.right',
    title: 'Anthropic (Claude)',
    body: 'Reads your moments to answer questions in Chat, and sees a photo when you ask it to write a caption.',
  },
  {
    icon: 'magnifyingglass',
    title: 'OpenAI',
    body: 'Turns the text of each moment into a search index, so Chat can find moments by meaning.',
  },
  {
    icon: 'lock.shield',
    title: 'Nobody else',
    body: 'Hindsite doesn’t share your moments with anyone else, and you can delete your account and everything in it at any time.',
  },
]

export default function ConsentScreen() {
  const t = useTheme()
  const styles = useMemo(() => makeStyles(t), [t])
  const accept = useAuthStore((s) => s.acceptAiConsent)
  const signOut = useAuthStore((s) => s.signOut)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function onAgree() {
    setError(null)
    setBusy(true)
    try {
      // Success flips user.ai_consent and the _layout guard opens the app.
      await accept()
      haptic.success()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Couldn’t save that. Please try again.')
      setBusy(false)
    }
  }

  return (
    <SafeAreaView style={styles.safe}>
      <ScrollView contentContainerStyle={styles.body}>
        <Text style={styles.title}>Before you start</Text>
        <Text style={styles.lead}>
          Hindsite uses two AI services to power Chat, search and photo captions. To do that, it sends them the
          moments you save.
        </Text>
        <View style={styles.card}>
          {POINTS.map((p, i) => (
            <View key={p.title}>
              {i > 0 ? <View style={styles.separator} /> : null}
              <View style={styles.point}>
                <Icon name={p.icon} size={22} color={t.tintText} weight="regular" />
                <View style={styles.pointText}>
                  <Text style={styles.pointTitle}>{p.title}</Text>
                  <Text style={styles.pointBody}>{p.body}</Text>
                </View>
              </View>
            </View>
          ))}
        </View>
        <Text style={styles.footnote}>
          Details are in the{' '}
          <Text style={styles.link} onPress={() => void Linking.openURL('https://hindsite.app/privacy')}>
            Privacy Policy
          </Text>
          .
        </Text>
      </ScrollView>
      <View style={styles.actions}>
        {error ? (
          <Text style={styles.error} accessibilityLiveRegion="polite" accessibilityRole="alert">
            {error}
          </Text>
        ) : null}
        <Pressable
          style={({ pressed }) => [styles.button, (busy || pressed) && styles.dim]}
          onPress={() => void onAgree()}
          disabled={busy}
          accessibilityRole="button"
        >
          {busy ? <ActivityIndicator color={t.onTint} /> : <Text style={styles.buttonText}>Agree and continue</Text>}
        </Pressable>
        <Pressable
          style={({ pressed }) => [styles.secondary, pressed && styles.dim]}
          onPress={() => void signOut()}
          disabled={busy}
          accessibilityRole="button"
        >
          <Text style={styles.secondaryText}>Don’t agree and sign out</Text>
        </Pressable>
      </View>
    </SafeAreaView>
  )
}

function makeStyles(t: Theme) {
  return StyleSheet.create({
    safe: { flex: 1, backgroundColor: t.bg },
    body: { padding: 20, paddingTop: 32, gap: 16 },
    title: { fontFamily: font.serif, fontSize: 34, lineHeight: 40, color: t.label, letterSpacing: -0.3 },
    lead: { fontFamily: font.body, fontSize: 17, lineHeight: 24, color: t.label },
    card: { backgroundColor: t.card, borderRadius: 22, paddingHorizontal: 16, ...cardShadow(t) },
    separator: { height: StyleSheet.hairlineWidth, backgroundColor: t.separator, marginLeft: 38 },
    point: { flexDirection: 'row', gap: 16, paddingVertical: 16, alignItems: 'flex-start' },
    pointText: { flex: 1, gap: 3 },
    pointTitle: { fontFamily: font.heavy, fontSize: 16, color: t.label },
    pointBody: { fontFamily: font.body, fontSize: 15, lineHeight: 21, color: t.secondary },
    footnote: { fontFamily: font.body, fontSize: 14, color: t.secondary, textAlign: 'center' },
    link: { color: t.tintText, fontFamily: font.bold },
    actions: { paddingHorizontal: 20, paddingBottom: 12, gap: 8 },
    error: { fontFamily: font.semibold, fontSize: 14, color: t.danger, textAlign: 'center' },
    button: { height: 56, borderRadius: 28, backgroundColor: t.tint, alignItems: 'center', justifyContent: 'center' },
    buttonText: { color: t.onTint, fontFamily: font.heavy, fontSize: 17 },
    secondary: { height: 48, alignItems: 'center', justifyContent: 'center' },
    secondaryText: { fontFamily: font.bold, fontSize: 16, color: t.secondary },
    dim: { opacity: 0.7 },
  })
}
