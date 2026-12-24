import Markdown from "react-markdown";
import type { ChatMessage } from "../types";
import { OrderCard } from "./OrderCard";
import { PreviewCard } from "./PreviewCard";
import { Trace } from "./Trace";

interface Props {
  message: ChatMessage;
  busy: boolean;
  onConfirm: (pendingId: string) => void;
  onDecline: () => void;
}

export function Message({ message, busy, onConfirm, onDecline }: Props) {
  if (message.role === "user") {
    return (
      <div className="message user">
        <p>{message.content}</p>
      </div>
    );
  }
  const waiting = message.streaming && !message.content && !message.preview;
  return (
    <article className="message genie" aria-busy={message.streaming}>
      {message.toolCalls.length > 0 && <Trace calls={message.toolCalls} running={message.streaming} />}
      {waiting && (
        <p className="thinking">
          <span className="visually-hidden">Genie is working</span>
          <i />
          <i />
          <i />
        </p>
      )}
      {message.content && (
        <div className="prose">
          <Markdown disallowedElements={["img"]}>{message.content}</Markdown>
        </div>
      )}
      {message.preview && (
        <PreviewCard
          preview={message.preview}
          live={message.awaitingYes}
          busy={busy}
          onConfirm={onConfirm}
          onDecline={onDecline}
        />
      )}
      {message.orderId && <OrderCard orderId={message.orderId} />}
      {message.error && (
        <p className="problem" role="alert">
          {message.error}
        </p>
      )}
    </article>
  );
}
