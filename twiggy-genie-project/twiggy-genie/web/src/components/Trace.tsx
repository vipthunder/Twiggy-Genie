import { Check, LoaderCircle, X } from "lucide-react";
import { describeTool } from "../format";
import type { ToolCall } from "../types";

/** What Genie did, one line per tool call. Raw input and output sit one click deeper. */
export function Trace({ calls, running }: { calls: ToolCall[]; running: boolean }) {
  const total = calls.reduce((sum, call) => sum + (call.ms ?? 0), 0);
  return (
    <details className="trace" open={running || undefined}>
      <summary>
        {running
          ? "Working on it"
          : `What Genie did: ${calls.length} ${calls.length === 1 ? "step" : "steps"}, ${total} ms`}
      </summary>
      <ol>
        {calls.map((call) => {
          const { action, outcome } = describeTool(call);
          return (
            <li key={call.id}>
              <details>
                <summary>
                  {call.ok === undefined ? (
                    <LoaderCircle size={15} className="spin" aria-label="Running" />
                  ) : call.ok ? (
                    <Check size={15} className="ok" aria-label="Done" />
                  ) : (
                    <X size={15} className="refused" aria-label="Refused" />
                  )}
                  <span>
                    {action}
                    {outcome && <small>{outcome}</small>}
                  </span>
                </summary>
                <pre tabIndex={0}>
                  {call.name} {JSON.stringify(call.arguments, null, 2)}
                  {call.result && `\n\n${JSON.stringify(call.result, null, 2)}`}
                </pre>
              </details>
            </li>
          );
        })}
      </ol>
    </details>
  );
}
