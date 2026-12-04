import { useState } from 'react'
import type { FormEvent } from 'react'
import { KeyRound, LoaderCircle, Lock } from 'lucide-react'
import { isSupabaseConfigured, supabase } from './lib/supabase'
import './LoginPage.css'

type LoginPageProps = {
  notice?: string
}

function LoginPage({ notice = '' }: LoginPageProps) {
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [passkeySubmitting, setPasskeySubmitting] = useState(false)
  const [error, setError] = useState('')
  const passkeySupported =
    typeof window !== 'undefined' && 'PublicKeyCredential' in window

  async function handlePasskeySignIn() {
    if (!supabase || submitting || passkeySubmitting) return
    setPasskeySubmitting(true)
    setError('')
    try {
      const { error: authError } = await supabase.auth.signInWithPasskey()
      if (authError) {
        setError(authError.message)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Passkey sign-in failed.')
    } finally {
      setPasskeySubmitting(false)
    }
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!supabase || submitting) return

    const trimmedEmail = email.trim()
    if (!trimmedEmail || !password) return

    setSubmitting(true)
    setError('')
    try {
      const { error: authError } = await supabase.auth.signInWithPassword({
        email: trimmedEmail,
        password,
      })
      if (authError) {
        setError(authError.message)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to sign in.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="login-shell">
      <div className="login-card glass-panel">
        <div className="login-brand">
          <span className="brand-mark">
            <span />
            <span />
            <span />
          </span>
          <span>glassfolio</span>
        </div>

        <div className="login-heading">
          <h1>Sign in</h1>
          <p>Enter your account credentials to continue.</p>
        </div>

        {!isSupabaseConfigured ? (
          <div className="login-error" role="alert">
            Authentication is not configured. Set <code>VITE_SUPABASE_URL</code> and{' '}
            <code>VITE_SUPABASE_ANON_KEY</code> in your <code>.env</code> file and
            restart the frontend server.
          </div>
        ) : (
          <form className="login-form" onSubmit={handleSubmit}>
            {notice && !error && (
              <div className="login-error" role="alert">
                {notice}
              </div>
            )}
            {error && (
              <div className="login-error" role="alert">
                {error}
              </div>
            )}

            <label className="login-field">
              <span>Email</span>
              <input
                type="email"
                autoComplete="email"
                placeholder="you@example.com"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                required
              />
            </label>

            <label className="login-field">
              <span>Password</span>
              <input
                type="password"
                autoComplete="current-password"
                placeholder="••••••••••••"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                required
              />
            </label>

            <button
              className="login-submit"
              type="submit"
              disabled={submitting || passkeySubmitting || !email.trim() || !password}
            >
              {submitting ? (
                <>
                  <LoaderCircle size={16} className="spinning" />
                  Signing in…
                </>
              ) : (
                <>
                  <Lock size={15} />
                  Sign in
                </>
              )}
            </button>

            {passkeySupported && (
              <>
                <div className="login-divider">
                  <span>or</span>
                </div>
                <button
                  className="login-passkey"
                  type="button"
                  disabled={submitting || passkeySubmitting}
                  onClick={() => void handlePasskeySignIn()}
                >
                  {passkeySubmitting ? (
                    <>
                      <LoaderCircle size={16} className="spinning" />
                      Verifying passkey…
                    </>
                  ) : (
                    <>
                      <KeyRound size={15} />
                      Sign in with passkey
                    </>
                  )}
                </button>
              </>
            )}
          </form>
        )}
      </div>
    </div>
  )
}

export default LoginPage
