import { useState, type FormEvent } from "react";
import { api, session } from "../api";
import { messageOf } from "../format";
import type { Meta, ProfileInput } from "../types";
import { Logo } from "./Logo";
import { ProfileFields } from "./ProfileFields";

const START: ProfileInput = {
  city: "Bengaluru",
  diet: "veg",
  allergens: [],
  default_budget: null,
  address: null,
  lat: null,
  lng: null,
};

export function AuthScreen({ meta, onSignedIn }: { meta: Meta; onSignedIn: () => Promise<void> }) {
  const [mode, setMode] = useState<"login" | "signup">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [name, setName] = useState("");
  const [profile, setProfile] = useState(START);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const signingUp = mode === "signup";

  const enter = async (request: () => Promise<{ token: string }>) => {
    setBusy(true);
    setProblem(null);
    try {
      session.set((await request()).token);
      await onSignedIn();
    } catch (error) {
      setProblem(messageOf(error));
      setBusy(false);
    }
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void enter(() =>
      signingUp
        ? api.signup({ ...profile, email, password, name: name.trim() || null })
        : api.login(email, password),
    );
  };

  return (
    <main className="auth">
      <section className="auth-pitch">
        <Logo />
        <h1>Say what you feel like eating.</h1>
        <p>Genie finds dishes that fit your diet and your budget. Nothing is ordered until you say yes.</p>
        <ul className="sample" aria-label="Things you can ask">
          <li>Something spicy under ₹300, no peanuts</li>
          <li>Chicken biryani for two</li>
          <li>Kuch meetha, 150 ke andar</li>
        </ul>
      </section>
      <form className="auth-form" onSubmit={submit}>
        <div className="segmented" role="group" aria-label="Sign in or create an account">
          <button type="button" aria-pressed={!signingUp} onClick={() => setMode("login")}>
            Sign in
          </button>
          <button type="button" aria-pressed={signingUp} onClick={() => setMode("signup")}>
            Create account
          </button>
        </div>
        {signingUp && (
          <label className="field">
            Name
            <input autoComplete="name" value={name} onChange={(e) => setName(e.target.value)} />
          </label>
        )}
        <label className="field">
          Email
          <input
            type="email"
            autoComplete="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </label>
        <label className="field">
          Password
          <input
            type="password"
            autoComplete={signingUp ? "new-password" : "current-password"}
            required
            minLength={signingUp ? 8 : undefined}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
          {signingUp && <span className="hint">At least 8 characters.</span>}
        </label>
        {signingUp && <ProfileFields meta={meta} value={profile} onChange={setProfile} />}
        {problem && (
          <p className="problem" role="alert">
            {problem}
          </p>
        )}
        <button className="button primary" disabled={busy}>
          {signingUp ? "Create account" : "Sign in"}
        </button>
        {meta.guest_access && (
          <button type="button" className="button quiet" disabled={busy} onClick={() => void enter(api.guest)}>
            Look around as a guest
          </button>
        )}
      </form>
    </main>
  );
}
