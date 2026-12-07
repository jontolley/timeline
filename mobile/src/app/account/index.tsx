import { useCallback, useMemo, useState } from 'react'
import { ActivityIndicator, Alert, Linking, Pressable, ScrollView, StyleSheet, View } from 'react-native'
import { Text } from '@/components/Text'
import Constants from 'expo-constants'
import { useFocusEffect, useRouter } from 'expo-router'
import { fetchFootprint } from '@/api/auth'
import { listPeople } from '@/api/people'
import { listThreads } from '@/api/threads'
import { Avatar, Icon, RowIcon } from '@/components/ui'
import { haptic } from '@/lib/haptics'
import { useAppearanceStore, type AppearancePref } from '@/store/appearance'
import { useAuthStore } from '@/store/auth'
import { cardShadow, dark, font, light, useTheme, type Theme } from '@/theme'

// Account sheet, opened from the person button on the Timeline: who's signed
// in, Threads and People (pushed inside the sheet, see account/_layout.tsx),
// the System / Light / Dark appearance picker, links, and Sign Out (kept as
// its own card at the bottom so it's hard to hit by accident).

const MODES: { pref: AppearancePref; label: string }[] = [
  { pref: 'system', label: 'System' },
  { pref: 'light', label: 'Light' },
  { pref: 'dark', label: 'Dark' },
]

// A tiny phone screen in the given palette; System shows light|dark halves.
function Preview({ pref, styles }: { pref: AppearancePref; styles: Styles }) {
  const half = (p: Theme) => (
    <View style={[styles.previewHalf, { backgroundColor: p.bg }]}>
      <View style={[styles.previewBar, { backgroundColor: p.label }]} />
      <View style={[styles.previewCard, { backgroundColor: p.card }]} />
      <View style={[styles.previewCard, { backgroundColor: p.card }]} />
    </View>
  )
  if (pref === 'system') {
    return (
      <View style={styles.previewScreen}>
        {half(light)}
        {half(dark)}
      </View>
    )
  }
  return <View style={styles.previewScreen}>{half(pref === 'dark' ? dark : light)}</View>
}

export default function AccountScreen() {
  const router = useRouter()
  const t = useTheme()
  const styles = useMemo(() => makeStyles(t), [t])
  const user = useAuthStore((s) => s.user)
  const signOut = useAuthStore((s) => s.signOut)
  const deleteAccount = useAuthStore((s) => s.deleteAccount)
  const pref = useAppearanceStore((s) => s.pref)
  const setPref = useAppearanceStore((s) => s.setPref)

  const email = user?.email ?? ''
  const version = Constants.expoConfig?.version ?? ''

  // Counts beside Threads / People, refreshed when the sheet comes back to
  // this screen after an edit.
  const [counts, setCounts] = useState<{ threads?: number; people?: number }>({})
  useFocusEffect(
    useCallback(() => {
      let live = true
      void Promise.all([listThreads().catch(() => null), listPeople().catch(() => null)]).then(([th, pp]) => {
        if (live) setCounts({ threads: th?.length, people: pp?.length })
      })
      return () => {
        live = false
      }
    }, []),
  )

  const confirmSignOut = () => {
    haptic.warning()
    Alert.alert('Sign out of Hindsite?', 'Your moments stay safe. You can sign back in with your email.', [
      { text: 'Cancel', style: 'cancel' },
      // The auth guard in _layout swaps the whole tree to /login on its own.
      { text: 'Sign Out', style: 'destructive', onPress: () => void signOut() },
    ])
  }

  // Two steps: a warning with what will go, then typing DELETE. On success
  // the auth store goes anon and the _layout guard shows /login.
  const [deleting, setDeleting] = useState(false)
  const runDelete = async () => {
    setDeleting(true)
    try {
      await deleteAccount()
    } catch (e) {
      setDeleting(false)
      haptic.error()
      Alert.alert('Account not deleted', e instanceof Error ? e.message : 'Please try again.')
    }
  }
  const confirmDelete = async () => {
    haptic.warning()
    const fp = await fetchFootprint().catch(() => null)
    const what = fp
      ? `${fp.events} ${fp.events === 1 ? 'moment' : 'moments'}, ${fp.media} photos and files, ${fp.people} ${fp.people === 1 ? 'person' : 'people'}`
      : 'all your moments, photos and files, people'
    Alert.alert(
      'Delete your account?',
      `This permanently deletes ${what}, and your threads, including any you share with others. It can’t be undone.`,
      [
        { text: 'Cancel', style: 'cancel' },
        {
          text: 'Continue',
          style: 'destructive',
          onPress: () =>
            Alert.prompt(
              'Type DELETE to confirm',
              undefined,
              [
                { text: 'Cancel', style: 'cancel' },
                {
                  text: 'Delete Account',
                  style: 'destructive',
                  onPress: (value?: string) => {
                    if ((value ?? '').trim().toUpperCase() === 'DELETE') void runDelete()
                    else Alert.alert('Account not deleted', 'Type DELETE to confirm.')
                  },
                },
              ],
              'plain-text',
            ),
        },
      ],
    )
  }

  return (
    <View style={styles.sheet}>
      <View style={styles.header}>
        <View style={styles.headerSide} />
        <Text style={styles.headerTitle}>Account</Text>
        {/* Plain "Done", not the filled checkmark: that one means Save or
            Apply elsewhere, and nothing here waits to be saved. */}
        <Pressable
          style={({ pressed }) => [styles.headerSide, styles.done, pressed && styles.pressed]}
          onPress={() => router.back()}
          accessibilityRole="button"
          hitSlop={8}
        >
          <Text style={styles.doneText}>Done</Text>
        </Pressable>
      </View>

      <ScrollView contentContainerStyle={styles.body}>
        <View style={[styles.card, styles.profile]}>
          <Avatar name={email || '?'} color={t.second} size={56} />
          <View style={{ flex: 1 }}>
            <Text style={styles.name} numberOfLines={1}>
              {email || 'Signed in'}
            </Text>
            {user?.role === 'admin' ? <Text style={styles.sub}>Admin</Text> : null}
          </View>
        </View>

        <View style={styles.card}>
          <Pressable
            style={({ pressed }) => [styles.row, pressed && styles.pressed]}
            onPress={() => router.push('/account/threads')}
            accessibilityRole="button"
          >
            <RowIcon icon="line.3.horizontal" tone="primary" />
            <Text style={styles.rowLabel}>Threads</Text>
            {counts.threads != null ? <Text style={styles.rowValue}>{counts.threads}</Text> : null}
            <Icon name="chevron.right" size={14} color={t.secondary} weight="bold" />
          </Pressable>
          <View style={styles.separator} />
          <Pressable
            style={({ pressed }) => [styles.row, pressed && styles.pressed]}
            onPress={() => router.push('/account/people')}
            accessibilityRole="button"
          >
            <RowIcon icon="person.2.fill" tone="second" />
            <Text style={styles.rowLabel}>People</Text>
            {counts.people != null ? <Text style={styles.rowValue}>{counts.people}</Text> : null}
            <Icon name="chevron.right" size={14} color={t.secondary} weight="bold" />
          </Pressable>
        </View>

        <View>
          <Text style={styles.sectionLabel}>APPEARANCE</Text>
          <View style={[styles.card, styles.modes]} accessibilityRole="radiogroup">
            {MODES.map((m) => {
              const on = pref === m.pref
              return (
                <Pressable
                  key={m.pref}
                  style={styles.mode}
                  onPress={() => {
                    if (!on) haptic.select()
                    setPref(m.pref)
                  }}
                  accessibilityRole="radio"
                  accessibilityState={{ checked: on }}
                  accessibilityLabel={m.label}
                >
                  <View style={[styles.previewFrame, on && styles.previewFrameOn]}>
                    <Preview pref={m.pref} styles={styles} />
                  </View>
                  <Text style={styles.modeLabel}>{m.label}</Text>
                  {on ? (
                    <View style={styles.radioOn}>
                      <Icon name="checkmark" size={13} color={t.onTint} weight="bold" />
                    </View>
                  ) : (
                    <View style={styles.radioOff} />
                  )}
                </Pressable>
              )
            })}
          </View>
          <Text style={styles.footnote}>
            System follows your iPhone’s Light or Dark setting, including automatic switching at sunset.
          </Text>
        </View>

        <View style={styles.card}>
          <View style={styles.row}>
            <RowIcon icon="info" tone="neutral" />
            <Text style={styles.rowLabel}>Version</Text>
            <Text style={styles.rowValue}>{version}</Text>
          </View>
          <View style={styles.separator} />
          <Pressable
            style={({ pressed }) => [styles.row, pressed && styles.pressed]}
            onPress={() => void Linking.openURL('https://hindsite.app/privacy')}
          >
            <RowIcon icon="hand.raised.fill" tone="second" />
            <Text style={styles.rowLabel}>Privacy Policy</Text>
            <Icon name="chevron.right" size={14} color={t.secondary} weight="bold" />
          </Pressable>
        </View>

        <Pressable
          style={({ pressed }) => [styles.card, styles.signOut, pressed && styles.pressed]}
          onPress={confirmSignOut}
        >
          <Text style={styles.signOutText}>Sign out</Text>
        </Pressable>

        <Pressable
          style={({ pressed }) => [styles.deleteRow, (pressed || deleting) && styles.pressed]}
          onPress={() => void confirmDelete()}
          disabled={deleting}
          accessibilityRole="button"
        >
          {deleting ? (
            <ActivityIndicator color={t.danger} />
          ) : (
            <Text style={styles.deleteText}>Delete account</Text>
          )}
        </Pressable>
      </ScrollView>
    </View>
  )
}

type Styles = ReturnType<typeof makeStyles>

function makeStyles(t: Theme) {
  return StyleSheet.create({
    sheet: { flex: 1, backgroundColor: t.bg },
    header: {
      flexDirection: 'row',
      alignItems: 'center',
      justifyContent: 'space-between',
      paddingHorizontal: 16,
      paddingTop: 14,
      paddingBottom: 4,
    },
    headerTitle: { fontFamily: font.heavy, fontSize: 17, color: t.label },
    headerSide: { width: 64, height: 44 },
    done: { alignItems: 'flex-end', justifyContent: 'center' },
    doneText: { fontFamily: font.heavy, fontSize: 17, color: t.tintText },
    body: { paddingHorizontal: 16, paddingTop: 14, paddingBottom: 48, gap: 24 },
    card: { backgroundColor: t.card, borderRadius: 24, ...cardShadow(t) },
    profile: { flexDirection: 'row', alignItems: 'center', gap: 14, paddingHorizontal: 16, paddingVertical: 14 },
    name: { fontFamily: font.heavy, fontSize: 17, lineHeight: 22, color: t.label },
    sub: { fontFamily: font.bold, fontSize: 14, color: t.secondary, marginTop: 2 },
    sectionLabel: {
      fontFamily: font.heavy,
      fontSize: 12,
      letterSpacing: 1,
      color: t.secondary,
      marginHorizontal: 6,
      marginBottom: 8,
    },
    modes: {
      flexDirection: 'row',
      justifyContent: 'space-around',
      paddingTop: 18,
      paddingBottom: 16,
      paddingHorizontal: 12,
    },
    mode: { alignItems: 'center', gap: 10, width: 96 },
    previewFrame: {
      width: 64,
      height: 112,
      borderRadius: 14,
      padding: 3,
      borderWidth: 1,
      borderColor: t.separator,
    },
    previewFrameOn: { borderWidth: 2.5, borderColor: t.tintText, padding: 1.5 },
    previewScreen: { flex: 1, borderRadius: 11, overflow: 'hidden', flexDirection: 'row' },
    previewHalf: { flex: 1, paddingTop: 14, paddingHorizontal: 5, gap: 5 },
    previewBar: { width: '70%', height: 5, borderRadius: 3, opacity: 0.85 },
    previewCard: { height: 26, borderRadius: 6 },
    modeLabel: { fontFamily: font.bold, fontSize: 15, color: t.label },
    radioOn: {
      width: 24,
      height: 24,
      borderRadius: 12,
      backgroundColor: t.tint,
      alignItems: 'center',
      justifyContent: 'center',
    },
    radioOff: { width: 24, height: 24, borderRadius: 12, borderWidth: 2, borderColor: t.separator },
    footnote: {
      fontFamily: font.semibold,
      fontSize: 13.5,
      lineHeight: 19,
      color: t.secondary,
      marginHorizontal: 6,
      marginTop: 8,
    },
    row: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 16, minHeight: 62 },
    rowLabel: { flex: 1, fontFamily: font.heavy, fontSize: 16.5, color: t.label },
    rowValue: { fontFamily: font.bold, fontSize: 15.5, color: t.secondary },
    separator: { height: StyleSheet.hairlineWidth, backgroundColor: t.separator },
    pressed: { opacity: 0.6 },
    signOut: { height: 56, alignItems: 'center', justifyContent: 'center' },
    signOutText: { fontFamily: font.heavy, fontSize: 17, color: t.danger },
    deleteRow: { height: 44, alignItems: 'center', justifyContent: 'center' },
    deleteText: { fontFamily: font.semibold, fontSize: 15, color: t.danger },
  })
}
