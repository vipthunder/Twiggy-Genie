import { useCallback, useEffect, useState } from "react";
import { api, session } from "./api";
import { AuthScreen } from "./components/AuthScreen";
import { Logo } from "./components/Logo";
import { Shell } from "./components/Shell";
import { messageOf } from "./format";
import type { Meta, Profile } from "./types";

export function App() {
  const [meta, setMeta] = useState<Meta | null>(null);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [problem, setProblem] = useState<string | null>(null);

  const load = useCallback(async () => {
    setProblem(null);
    try {
      const [nextMeta, nextProfile] = await Promise.all([
        api.meta(),
        session.exists() ? api.profile() : null,
      ]);
      setMeta(nextMeta);
      setProfile(nextProfile);
    } catch (error) {
      // An expired token has already been cleared, so the next attempt lands on sign-in.
      if (!session.exists()) setMeta(await api.meta().catch(() => null));
      setProblem(messageOf(error));
    }
  }, []);

  useEffect(() => {
    session.onExpired(() => setProfile(null));
    void load();
  }, [load]);

  if (!meta) {
    return (
      <main className="splash">
        <Logo />
        {problem ? (
          <>
            <p role="alert">{problem}</p>
            <button className="button" onClick={() => void load()}>
              Try again
            </button>
          </>
        ) : (
          <p>Opening the kitchen…</p>
        )}
      </main>
    );
  }

  if (!profile) {
    return <AuthScreen meta={meta} onSignedIn={load} />;
  }

  const signOut = () => {
    void api.logout().catch(() => {});
    session.set(null);
    setProfile(null);
  };

  return <Shell key={profile.email} meta={meta} profile={profile} onProfile={setProfile} onSignOut={signOut} />;
}
