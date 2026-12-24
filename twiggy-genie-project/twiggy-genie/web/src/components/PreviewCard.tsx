import { rupees } from "../format";
import type { Preview } from "../types";
import { DietMark } from "./DietMark";

interface Props {
  preview: Preview;
  live: boolean;
  busy: boolean;
  onConfirm: (pendingId: string) => void;
  onDecline: () => void;
}

export function PreviewCard({ preview, live, busy, onConfirm, onDecline }: Props) {
  const large = preview.status === "recheck_required";
  const pendingId = preview.confirmation_id ?? preview.recheck_token;
  return (
    <section className="preview" aria-label="Order preview" data-live={live}>
      <h3>{preview.restaurant_name}</h3>
      <ul>
        {preview.items.map((item) => (
          <li key={item.dish_id}>
            <DietMark type={item.veg_type} />
            <span>
              {item.quantity} × {item.name}
            </span>
            <span className="price">{rupees(item.line_total)}</span>
          </li>
        ))}
      </ul>
      <p className="preview-total">
        <strong>{rupees(preview.total_amount)}</strong> to {preview.delivery_address}, about{" "}
        {preview.eta_minutes} min
      </p>
      {preview.warnings.map((warning) => (
        <p key={warning} className="warning">
          {warning}
        </p>
      ))}
      {live && pendingId ? (
        <>
          {large && <p className="warning">This is a large order, so you’ll be asked twice.</p>}
          <div className="actions">
            <button className="button primary" disabled={busy} onClick={() => onConfirm(pendingId)}>
              {large ? `Yes, ${rupees(preview.total_amount)} is right` : "Place order"}
            </button>
            <button className="button quiet" disabled={busy} onClick={onDecline}>
              Not now
            </button>
          </div>
        </>
      ) : (
        <p className="hint">This preview is no longer active.</p>
      )}
    </section>
  );
}
