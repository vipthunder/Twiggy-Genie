const LABEL = { veg: "Vegetarian", egg: "Contains egg", nonveg: "Non-vegetarian" };

/** The square-and-dot mark printed on food packaging in India. */
export function DietMark({ type }: { type: keyof typeof LABEL }) {
  return <span className={`diet-mark diet-${type}`} role="img" aria-label={LABEL[type]} title={LABEL[type]} />;
}
