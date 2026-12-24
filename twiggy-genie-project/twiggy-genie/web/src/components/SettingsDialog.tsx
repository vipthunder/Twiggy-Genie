import { X } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { api, mcpUrl } from "../api";
import { messageOf } from "../format";
import type { Meta, Profile, ProfileInput, TokenInfo } from "../types";
import { ProfileFields } from "./ProfileFields";

interface Props {
  meta: Meta;
  profile: Profile;
  onClose: () => void;
  onSaved: (profile: Profile) => void;
  onSignOut: () => void;
}

export function SettingsDialog({ meta, profile, onClose, onSaved, onSignOut }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const { email, name: _name, ...initial } = profile;
  const [draft, setDraft] = useState<ProfileInput>(initial);
  const [problem, setProblem] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);

  const save = async (event: FormEvent) => {
    event.preventDefault();
    setSaving(true);
    try {
      onSaved(await api.saveProfile(draft));
      onClose();
    } catch (error) {
      setProblem(messageOf(error));
      setSaving(false);
    }
  };

  return (
    <dialog
      ref={dialog}
      className="settings"
      aria-labelledby="settings-title"
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
    >
      <header>
        <h2 id="settings-title">Your profile</h2>
        <button className="icon-button" aria-label="Close" onClick={onClose}>
          <X size={18} />
        </button>
      </header>
      <form onSubmit={(event) => void save(event)}>
        <ProfileFields meta={meta} value={draft} onChange={setDraft} />
        {problem && (
          <p className="problem" role="alert">
            {problem}
          </p>
        )}
        <button className="button primary" disabled={saving}>
          Save profile
        </button>
      </form>
      <McpAccess />
      <footer>
        <span className="hint">{email}</span>
        <button className="link" onClick={onSignOut}>
          Sign out
        </button>
      </footer>
    </dialog>
  );
}

function McpAccess() {
  const [tokens, setTokens] = useState<TokenInfo[]>([]);
  const [created, setCreated] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const load = useCallback(() => {
    api.tokens().then(setTokens, (error) => setProblem(messageOf(error)));
  }, []);
  useEffect(load, [load]);

  const act = async (request: () => Promise<unknown>) => {
    setProblem(null);
    try {
      await request();
      load();
    } catch (error) {
      setProblem(messageOf(error));
    }
  };

  return (
    <section className="mcp">
      <h2>Use Twiggy from another assistant</h2>
      <p>
        Any MCP client can order for you. Point it at <code>{mcpUrl}</code> over Streamable HTTP and send
        this token as a bearer header.
      </p>
      {created && (
        <div className="token">
          <code>{created}</code>
          <button
            className="button small"
            onClick={() =>
              navigator.clipboard.writeText(created).then(
                () => setCopied(true),
                () => setProblem("Couldn’t copy. Select the token and copy it by hand."),
              )
            }
          >
            {copied ? "Copied" : "Copy"}
          </button>
          <p className="hint">Copy it now. It won’t be shown again.</p>
        </div>
      )}
      {tokens.length > 0 && (
        <ul>
          {tokens.map((token) => (
            <li key={token.id}>
              <span>
                {token.label}, created {new Date(token.created_at).toLocaleDateString("en-IN")}
              </span>
              <button className="link" onClick={() => void act(() => api.revokeToken(token.id))}>
                Revoke
              </button>
            </li>
          ))}
        </ul>
      )}
      <button
        className="button"
        onClick={() =>
          void act(async () => {
            setCreated((await api.createToken("MCP client")).token);
            setCopied(false);
          })
        }
      >
        Create a token
      </button>
      {problem && (
        <p className="problem" role="alert">
          {problem}
        </p>
      )}
    </section>
  );
}
