import { ArrowUp, Mic, MicOff, Volume2, VolumeX } from "lucide-react";
import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import type { Cart, Meta, Profile } from "../types";
import type { ChatController } from "../useChat";
import { canSpeak, speak, useDictation } from "../useSpeech";
import { Message } from "./Message";
import { Welcome } from "./Welcome";

interface Props {
  chat: ChatController;
  meta: Meta;
  profile: Profile;
  editCart: (request: () => Promise<Cart>) => Promise<boolean>;
  orderCount: number;
}

export function Chat({ chat, meta, profile, editCart, orderCount }: Props) {
  const [text, setText] = useState("");
  const [voice, setVoice] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  const lastTop = useRef(0);
  const dictation = useDictation(setText);

  // Observed rather than tied to messages: order cards grow on their own as live updates arrive.
  useEffect(() => {
    const box = scroller.current;
    const content = box?.firstElementChild;
    if (!box || !content) return;
    const observer = new ResizeObserver(() => {
      if (following.current) box.scrollTop = box.scrollHeight;
    });
    observer.observe(content);
    return () => observer.disconnect();
  }, []);

  const finish = useCallback(
    async (reply: Promise<string>) => {
      following.current = true;
      const words = await reply;
      if (voice) speak(words);
    },
    [voice],
  );

  const send = (message: string) => {
    const trimmed = message.trim();
    if (!trimmed || chat.busy) return;
    setText("");
    void finish(chat.send(trimmed));
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send(text);
    }
  };

  return (
    <>
      {!meta.genie_ready && (
        <p className="banner" role="note">
          Genie can’t chat yet because this server has no language model key. The menu, cart, and
          checkout all work.
        </p>
      )}
      <div
        ref={scroller}
        className="messages"
        onScroll={({ currentTarget: box }) => {
          // Growing content also moves the bottom away, so only an upward scroll stops following.
          const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
          if (atBottom) following.current = true;
          else if (box.scrollTop < lastTop.current) following.current = false;
          lastTop.current = box.scrollTop;
        }}
      >
        <div className="thread">
          {chat.loaded && chat.messages.length === 0 && (
            <Welcome
              profile={profile}
              genieReady={meta.genie_ready}
              onAsk={send}
              editCart={editCart}
              refresh={orderCount}
            />
          )}
          {chat.messages.map((message) => (
            <Message
              key={message.key}
              message={message}
              busy={chat.busy}
              onConfirm={(id) => void finish(chat.confirm(id))}
              onDecline={() => send("No")}
            />
          ))}
        </div>
      </div>
      <form
        className="composer"
        onSubmit={(event: FormEvent) => {
          event.preventDefault();
          send(text);
        }}
      >
        <textarea
          aria-label="Message Genie"
          rows={1}
          maxLength={2000}
          placeholder={dictation.listening ? "Listening…" : "Ask for a dish"}
          value={text}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={onKeyDown}
        />
        {dictation.supported && (
          <button
            type="button"
            className="icon-button"
            aria-pressed={dictation.listening}
            aria-label={dictation.listening ? "Stop listening" : "Speak your order"}
            onClick={dictation.toggle}
          >
            {dictation.listening ? <MicOff size={18} /> : <Mic size={18} />}
          </button>
        )}
        {canSpeak && (
          <button
            type="button"
            className="icon-button"
            aria-pressed={voice}
            aria-label="Read replies aloud"
            onClick={() => {
              if (voice) speechSynthesis.cancel();
              setVoice(!voice);
            }}
          >
            {voice ? <Volume2 size={18} /> : <VolumeX size={18} />}
          </button>
        )}
        <button className="icon-button send" aria-label="Send" disabled={!text.trim() || chat.busy}>
          <ArrowUp size={18} />
        </button>
      </form>
      <div className="composer-foot">
        {dictation.problem ? (
          <span role="alert">{dictation.problem}</span>
        ) : (
          <span>Genie asks before it orders.</span>
        )}
        {chat.messages.length > 0 && (
          <button className="link" disabled={chat.busy} onClick={() => void chat.clear()}>
            Clear chat
          </button>
        )}
      </div>
    </>
  );
}
