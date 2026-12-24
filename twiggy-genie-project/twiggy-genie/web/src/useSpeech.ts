import { useCallback, useEffect, useRef, useState } from "react";

interface Recognition extends EventTarget {
  lang: string;
  interimResults: boolean;
  onresult: (event: { results: ArrayLike<ArrayLike<{ transcript: string }>> }) => void;
  onend: () => void;
  onerror: (event: { error: string }) => void;
  start(): void;
  stop(): void;
}

const Recognizer = (
  window as unknown as Record<string, (new () => Recognition) | undefined>
)[("SpeechRecognition" in window ? "SpeechRecognition" : "webkitSpeechRecognition")];

/** Dictation through the browser. Text lands in the box for the user to check before sending. */
export function useDictation(onText: (text: string) => void) {
  const [listening, setListening] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const recognition = useRef<Recognition | null>(null);

  useEffect(() => () => recognition.current?.stop(), []);

  const toggle = useCallback(() => {
    if (recognition.current) {
      recognition.current.stop();
      return;
    }
    if (!Recognizer) return;
    const next = new Recognizer();
    next.lang = "en-IN";
    next.interimResults = true;
    next.onresult = ({ results }) =>
      onText(Array.from(results, (result) => result[0]?.transcript ?? "").join(" "));
    next.onerror = ({ error }) =>
      setProblem(
        error === "not-allowed"
          ? "Allow microphone access to speak your order."
          : "I didn't catch that. Try again.",
      );
    next.onend = () => {
      recognition.current = null;
      setListening(false);
    };
    setProblem(null);
    recognition.current = next;
    setListening(true);
    next.start();
  }, [onText]);

  return { supported: Boolean(Recognizer), listening, problem, toggle };
}

export const canSpeak = "speechSynthesis" in window;

export function speak(text: string) {
  if (!canSpeak || !text) return;
  speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text.replace(/[*_#`]/g, "").replaceAll("₹", "rupees "));
  utterance.lang = "en-IN";
  speechSynthesis.speak(utterance);
}
