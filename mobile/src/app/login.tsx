import { useEffect, useMemo, useState } from 'react'
import {
  ActivityIndicator,
  Image,
  KeyboardAvoidingView,
  Linking,
  Platform,
  Pressable,
  StyleSheet,
  View,
  useColorScheme,
} from 'react-native'
import * as AppleAuthentication from 'expo-apple-authentication'
import { Text, TextInput } from '@/components/Text'
import { SafeAreaView } from 'react-native-safe-area-context'
import { useAuthStore } from '@/store/auth'
import { Icon } from '@/components/ui'
import { haptic } from '@/lib/haptics'
import { cardShadow, font, useTheme, type Theme } from '@/theme'

type Step = 'email' | 'code'

const CODE_LENGTH = 6
// How long before another code can be asked for. Matches the backend's
// LOGIN_CODE_RESEND_INTERVAL_SECONDS: it silently ignores a request made any
// sooner, so a shorter wait here would say "We sent a new code" when it hadn't.
const RESEND_SECONDS = 60

export default function LoginScreen() {
  const sendCode = useAuthStore((s) => s.sendCode)
  const verifyCode = useAuthStore((s) => s.verifyCode)
  const signInWithGoogle = useAuthStore((s) => s.signInWithGoogle)
  const signInWithApple = useAuthStore((s) => s.signInWithApple)
  const t = useTheme()
  const scheme = useColorScheme()
  const styles = useMemo(() => makeStyles(t), [t])

  const [step, setStep] = useState<Step>('email')
  const [email, setEmail] = useState('')
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [googleBusy, setGoogleBusy] = useState(false)
  const [appleBusy, setAppleBusy] = useState(false)
  // Set when Apple sign-in worked but that Apple ID isn't linked to an
  // invited account yet: the email + code steps then link it.
  const [appleLink, setAppleLink] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Seconds until "Send a new code" unlocks; 0 = ready.
  const [resendIn, setResendIn] = useState(0)
  const [resent, setResent] = useState(false)

  useEffect(() => {
    if (resendIn <= 0) return
    const timer = setTimeout(() => setResendIn((n) => n - 1), 1000)
    return () => clearTimeout(timer)
  }, [resendIn])

  function fail(e: unknown) {
    haptic.error()
    setError(e instanceof Error ? e.message : 'Something went wrong.')
  }

  async function onSendCode() {
    setError(null)
    if (!email.includes('@')) {
      setError('Enter a valid email address.')
      return
    }
    setBusy(true)
    try {
      await sendCode(email)
      setStep('code')
      setResent(false)
      setResendIn(RESEND_SECONDS)
    } catch (e) {
      fail(e)
    } finally {
      setBusy(false)
    }
  }

  async function onVerify(value = code) {
    setError(null)
    if (value.trim().length < CODE_LENGTH) {
      setError('Enter the 6-digit code from your email.')
      return
    }
    setBusy(true)
    try {
      // On success the auth store flips to 'authed' and the _layout guard
      // redirects into the tabs — no manual navigation needed here.
      await verifyCode(email, value, appleLink ?? undefined)
      haptic.success()
    } catch (e) {
      fail(e)
    } finally {
      setBusy(false)
    }
  }

  // Typing clears a stale error; the last digit signs in without a tap.
  function onCodeChange(value: string) {
    const digits = value.replace(/\D/g, '').slice(0, CODE_LENGTH)
    setCode(digits)
    setError(null)
    if (digits.length === CODE_LENGTH && !busy) void onVerify(digits)
  }

  async function onResend() {
    if (resendIn > 0 || busy) return
    setError(null)
    setBusy(true)
    try {
      await sendCode(email)
      setCode('')
      setResent(true)
      setResendIn(RESEND_SECONDS)
    } catch (e) {
      fail(e)
    } finally {
      setBusy(false)
    }
  }

  async function onApple() {
    setError(null)
    setAppleBusy(true)
    try {
      const result = await signInWithApple()
      if (result.kind === 'link') {
        setAppleLink(result.linkToken)
        setStep('email')
      }
    } catch (e) {
      fail(e)
    } finally {
      setAppleBusy(false)
    }
  }

  function cancelAppleLink() {
    setAppleLink(null)
    setStep('email')
    setCode('')
    setError(null)
  }

  async function onGoogle() {
    setError(null)
    setGoogleBusy(true)
    try {
      // Success flips the auth store to 'authed' and the _layout guard takes
      // over; backing out of the browser sheet just leaves us here.
      await signInWithGoogle()
    } catch (e) {
      fail(e)
    } finally {
      setGoogleBusy(false)
    }
  }

  return (
    <SafeAreaView style={styles.safe}>
      <KeyboardAvoidingView behavior={Platform.OS === 'ios' ? 'padding' : undefined} style={styles.flex}>
        <View style={styles.hero}>
          <View style={styles.appIcon}>
            <Icon name="clock" size={52} color="#FFFFFF" weight="regular" />
          </View>
          <Text style={styles.brand}>Hindsite</Text>
          <Text style={styles.tagline}>Look back, on purpose.</Text>
        </View>

        <View style={styles.form}>
          {step === 'email' ? (
            <>
              {appleLink ? (
                <View style={styles.linkNote}>
                  <Text style={styles.linkTitle}>Link your Apple ID</Text>
                  <Text style={styles.hint}>
                    Enter the email you were invited to Hindsite with. We’ll send it a code, and after that Sign in with
                    Apple will work on its own.
                  </Text>
                </View>
              ) : null}
              <View style={styles.field}>
                <Icon name="envelope" size={19} color={t.secondary} weight="regular" />
                <TextInput
                  style={styles.input}
                  value={email}
                  onChangeText={(v) => {
                    setEmail(v)
                    setError(null)
                  }}
                  placeholder="you@example.com"
                  placeholderTextColor={t.placeholder}
                  autoCapitalize="none"
                  autoCorrect={false}
                  keyboardType="email-address"
                  textContentType="emailAddress"
                  autoComplete="email"
                  autoFocus
                  editable={!busy}
                  onSubmitEditing={onSendCode}
                  returnKeyType="next"
                  accessibilityLabel="Email"
                />
              </View>
              {error ? (
                <Text style={styles.error} accessibilityLiveRegion="polite" accessibilityRole="alert">
                  {error}
                </Text>
              ) : null}
              <Pressable
                style={({ pressed }) => [styles.button, (busy || pressed) && styles.buttonDim]}
                onPress={onSendCode}
                accessibilityRole="button"
                disabled={busy || googleBusy || appleBusy}
              >
                {busy ? <ActivityIndicator color={t.onTint} /> : <Text style={styles.buttonText}>Continue</Text>}
              </Pressable>
              <Text style={styles.footnote}>We’ll email you a 6-digit code. No password needed.</Text>
              {appleLink ? (
                <Pressable onPress={cancelAppleLink} disabled={busy} hitSlop={8} accessibilityRole="button">
                  <Text style={styles.link}>Cancel</Text>
                </Pressable>
              ) : (
                <>
                  <View style={styles.orRow}>
                    <View style={styles.orLine} />
                    <Text style={styles.orText}>or</Text>
                    <View style={styles.orLine} />
                  </View>
                  {Platform.OS === 'ios' ? (
                    <View
                      style={appleBusy ? styles.buttonDim : undefined}
                      pointerEvents={busy || googleBusy || appleBusy ? 'none' : 'auto'}
                    >
                      <AppleAuthentication.AppleAuthenticationButton
                        buttonType={AppleAuthentication.AppleAuthenticationButtonType.CONTINUE}
                        buttonStyle={
                          scheme === 'dark'
                            ? AppleAuthentication.AppleAuthenticationButtonStyle.WHITE
                            : AppleAuthentication.AppleAuthenticationButtonStyle.BLACK
                        }
                        cornerRadius={28}
                        style={styles.appleButton}
                        onPress={() => void onApple()}
                      />
                    </View>
                  ) : null}
                  <Pressable
                    style={({ pressed }) => [styles.googleButton, (googleBusy || pressed) && styles.buttonDim]}
                    onPress={onGoogle}
                    disabled={busy || googleBusy || appleBusy}
                    accessibilityRole="button"
                  >
                    {googleBusy ? (
                      <ActivityIndicator color={t.label} />
                    ) : (
                      <>
                        <Image source={require('../../assets/google-g.png')} style={styles.googleLogo} />
                        <Text style={styles.googleText}>Continue with Google</Text>
                      </>
                    )}
                  </Pressable>
                </>
              )}
              <Text style={styles.footnote}>
                <Text style={styles.footLink} onPress={() => void Linking.openURL('https://hindsite.app/privacy')}>
                  Privacy Policy
                </Text>
              </Text>
            </>
          ) : (
            <>
              <Text style={styles.codeTitle}>Check your email</Text>
              <Text style={styles.hint}>
                Enter the code we sent to{'\n'}
                <Text style={styles.hintStrong}>{email}</Text>
              </Text>
              <View style={styles.field}>
                <TextInput
                  style={[styles.input, styles.codeInput]}
                  value={code}
                  onChangeText={onCodeChange}
                  placeholder="123456"
                  placeholderTextColor={t.placeholder}
                  keyboardType="number-pad"
                  // Lets iOS offer the emailed code from Mail above the keyboard.
                  textContentType="oneTimeCode"
                  autoComplete="one-time-code"
                  autoFocus
                  editable={!busy}
                  maxLength={CODE_LENGTH}
                  onSubmitEditing={() => void onVerify()}
                  returnKeyType="go"
                  accessibilityLabel="Code"
                />
              </View>
              {error ? (
                <Text style={styles.error} accessibilityLiveRegion="polite" accessibilityRole="alert">
                  {error}
                </Text>
              ) : resent ? (
                <Text style={styles.footnote}>We sent a new code.</Text>
              ) : null}
              <Pressable
                style={({ pressed }) => [styles.button, (busy || pressed) && styles.buttonDim]}
                onPress={() => void onVerify()}
                disabled={busy}
                accessibilityRole="button"
              >
                {busy ? <ActivityIndicator color={t.onTint} /> : <Text style={styles.buttonText}>Sign in</Text>}
              </Pressable>
              <View style={styles.codeLinks}>
                <Pressable
                  onPress={() => void onResend()}
                  disabled={busy || resendIn > 0}
                  hitSlop={8}
                  accessibilityRole="button"
                >
                  <Text style={[styles.link, resendIn > 0 && styles.linkOff]}>
                    {resendIn > 0 ? `Send a new code in ${resendIn}s` : 'Send a new code'}
                  </Text>
                </Pressable>
                <Pressable
                  onPress={() => {
                    setStep('email')
                    setCode('')
                    setError(null)
                    setResent(false)
                  }}
                  disabled={busy}
                  hitSlop={8}
                  accessibilityRole="button"
                >
                  <Text style={styles.link}>Use a different email</Text>
                </Pressable>
              </View>
            </>
          )}
        </View>
      </KeyboardAvoidingView>
    </SafeAreaView>
  )
}

function makeStyles(t: Theme) {
  return StyleSheet.create({
    safe: { flex: 1, backgroundColor: t.bg },
    flex: { flex: 1 },
    // paddingBottom keeps the tagline clear of the email field when the
    // keyboard is up and squeezes the hero.
    hero: { flex: 1, alignItems: 'center', justifyContent: 'center', gap: 6, paddingHorizontal: 32, paddingBottom: 30 },
    // Sized to fit above the form with the keyboard up (the email field
    // autofocuses, so that's the layout people actually see).
    appIcon: {
      width: 92,
      height: 92,
      borderRadius: 24,
      backgroundColor: t.tint,
      alignItems: 'center',
      justifyContent: 'center',
      shadowColor: t.tint,
      shadowOpacity: 0.3,
      shadowRadius: 15,
      shadowOffset: { width: 0, height: 10 },
    },
    brand: { fontFamily: font.serif, fontSize: 40, lineHeight: 48, color: t.label, marginTop: 10, letterSpacing: -0.4 },
    tagline: { fontFamily: font.serifItalic, fontSize: 19, lineHeight: 24, color: t.secondary, textAlign: 'center' },
    form: { paddingHorizontal: 20, paddingBottom: 24, gap: 12 },
    field: {
      height: 56,
      borderRadius: 18,
      backgroundColor: t.card,
      flexDirection: 'row',
      alignItems: 'center',
      paddingHorizontal: 16,
      gap: 10,
      ...cardShadow(t),
    },
    input: { flex: 1, fontFamily: font.semibold, fontSize: 17, color: t.label, height: '100%' },
    codeInput: {
      letterSpacing: 8,
      textAlign: 'center',
      fontFamily: font.heavy,
      fontSize: 24,
      fontVariant: ['tabular-nums'],
    },
    button: { height: 56, borderRadius: 28, backgroundColor: t.tint, alignItems: 'center', justifyContent: 'center' },
    buttonDim: { opacity: 0.7 },
    buttonText: { color: t.onTint, fontFamily: font.heavy, fontSize: 17 },
    orRow: { flexDirection: 'row', alignItems: 'center', gap: 12, marginVertical: 2 },
    orLine: { flex: 1, height: StyleSheet.hairlineWidth, backgroundColor: t.separator },
    orText: { fontFamily: font.bold, fontSize: 13, color: t.secondary },
    googleButton: {
      height: 56,
      borderRadius: 28,
      backgroundColor: t.card,
      flexDirection: 'row',
      alignItems: 'center',
      justifyContent: 'center',
      gap: 10,
      ...cardShadow(t),
    },
    googleLogo: { width: 20, height: 20 },
    appleButton: { height: 56, width: '100%' },
    linkNote: { gap: 6, marginBottom: 4 },
    linkTitle: { fontFamily: font.serif, fontSize: 24, color: t.label, textAlign: 'center' },
    googleText: { color: t.label, fontFamily: font.heavy, fontSize: 17 },
    footnote: { fontFamily: font.semibold, fontSize: 13.5, lineHeight: 19, color: t.secondary, textAlign: 'center' },
    footLink: { color: t.tintText, fontFamily: font.heavy },
    codeLinks: { alignItems: 'center', gap: 14, marginTop: 8 },
    link: { color: t.tintText, textAlign: 'center', fontFamily: font.heavy, fontSize: 16 },
    linkOff: { color: t.secondary, fontFamily: font.semibold, fontVariant: ['tabular-nums'] },
    codeTitle: { fontFamily: font.serif, fontSize: 28, color: t.label, textAlign: 'center' },
    hint: {
      fontFamily: font.semibold,
      fontSize: 15.5,
      lineHeight: 22,
      color: t.secondary,
      textAlign: 'center',
      marginBottom: 6,
    },
    hintStrong: { color: t.label, fontFamily: font.heavy },
    error: { color: t.danger, textAlign: 'center', fontFamily: font.bold, fontSize: 15 },
  })
}
