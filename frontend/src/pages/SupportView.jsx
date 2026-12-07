/* Public help page, reachable signed in or out at /support. It's the
 * App Store listing's Support URL, so it must name a way to reach us.
 * Reuses the privacy page's layout classes. */

import { useEffect } from 'react'

const CONTACT = 'info@hindsite.app'

function Brand() {
  return (
    <a href="/" className="privacy-brand" aria-label="Hindsite home">
      <span className="privacy-brand-mark" aria-hidden="true">
        <svg width="24" height="24" viewBox="0 0 32 32" fill="none">
          <circle cx="16" cy="16" r="14" stroke="currentColor" strokeWidth="1.6" />
          <circle cx="16" cy="16" r="2" fill="currentColor" />
          <path d="M16 6 V 13 M22 24 L 17 17" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
        </svg>
      </span>
      <span className="privacy-brand-word">Hindsite</span>
    </a>
  )
}

export default function SupportView() {
  useEffect(() => {
    const prevTitle = document.title
    document.title = 'Support · Hindsite'
    const link = document.querySelector('link[rel="canonical"]')
    const prev = link?.getAttribute('href')
    link?.setAttribute('href', 'https://hindsite.app/support')
    return () => {
      document.title = prevTitle
      if (link && prev) link.setAttribute('href', prev)
    }
  }, [])

  return (
    <main className="privacy-page">
      <Brand />
      <header className="privacy-head">
        <p className="privacy-eyebrow"><span className="pip" /> Support</p>
        <h1 className="privacy-title">Need a hand with <em>Hindsite?</em></h1>
      </header>

      <section className="privacy-block">
        <h2>Contact</h2>
        <p>
          Email <a href={`mailto:${CONTACT}`}>{CONTACT}</a> with questions,
          problems or feedback. A person reads every message, usually within a
          couple of days.
        </p>
      </section>

      <section className="privacy-block">
        <h2>Getting access</h2>
        <p>
          Hindsite is invite-only. A member adds your email address, and then
          you can sign in on the website or in the iPhone app. If you think you
          should have access but can't sign in, ask the person who invited you,
          or email us.
        </p>
      </section>

      <section className="privacy-block">
        <h2>Signing in</h2>
        <ul>
          <li><strong>Email code:</strong> enter the email you were invited with, and we'll send a 6-digit code. Check your spam folder if it doesn't arrive within a minute.</li>
          <li><strong>Google:</strong> use the Google account for the email you were invited with.</li>
          <li><strong>Sign in with Apple</strong> (iPhone app): if your Apple ID hides your email, the app asks once for the email you were invited with and a code, to link the two. After that, Sign in with Apple works on its own.</li>
        </ul>
      </section>

      <section className="privacy-block">
        <h2>Deleting your account</h2>
        <p>
          In the iPhone app, tap your avatar at the top left of the timeline,
          then <em>Delete account</em>. On the website, go to{' '}
          <em>Settings → Devices → Delete account</em>. This permanently
          removes your account and everything in it: moments, photos, videos,
          audio, people and threads. It can't be undone, so export any threads
          you want to keep first (<em>Settings → Threads → Export</em>).
        </p>
      </section>

      <section className="privacy-block">
        <h2>Privacy</h2>
        <p>
          How your data is handled, including which AI providers see it, is
          explained in the <a href="/privacy">privacy policy</a>.
        </p>
      </section>

      <p className="privacy-back">
        <a href="/">← Back to Hindsite</a>
      </p>
    </main>
  )
}
