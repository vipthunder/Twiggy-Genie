import { DIET_LABEL, capitalize, words } from "../format";
import type { Meta, ProfileInput } from "../types";

interface Props {
  meta: Meta;
  value: ProfileInput;
  onChange: (value: ProfileInput) => void;
}

export function ProfileFields({ meta, value, onChange }: Props) {
  const set = (changes: Partial<ProfileInput>) => onChange({ ...value, ...changes });
  return (
    <>
      <fieldset>
        <legend>What do you eat?</legend>
        <div className="choices">
          {meta.diets.map((diet) => (
            <label key={diet} className="choice">
              <input
                type="radio"
                name="diet"
                checked={value.diet === diet}
                onChange={() => set({ diet })}
              />
              {DIET_LABEL[diet]}
            </label>
          ))}
        </div>
      </fieldset>
      <fieldset>
        <legend>Anything to keep out?</legend>
        <p className="hint">Dishes with these are never shown or ordered.</p>
        <div className="choices">
          {meta.allergens.map((allergen) => (
            <label key={allergen} className="choice">
              <input
                type="checkbox"
                checked={value.allergens.includes(allergen)}
                onChange={(event) =>
                  set({
                    allergens: event.target.checked
                      ? [...value.allergens, allergen]
                      : value.allergens.filter((a) => a !== allergen),
                  })
                }
              />
              {capitalize(words(allergen))}
            </label>
          ))}
        </div>
      </fieldset>
      <div className="field-row">
        <label className="field">
          City
          <select
            value={value.city}
            onChange={(event) => set({ city: event.target.value, lat: null, lng: null })}
          >
            {meta.cities.map((city) => (
              <option key={city}>{city}</option>
            ))}
          </select>
        </label>
        <label className="field">
          Usual budget (₹)
          <input
            type="number"
            min={1}
            inputMode="numeric"
            placeholder="Optional"
            value={value.default_budget ?? ""}
            onChange={(event) =>
              set({ default_budget: event.target.value ? Number(event.target.value) : null })
            }
          />
        </label>
      </div>
      <label className="field">
        Delivery address
        <input
          autoComplete="street-address"
          maxLength={300}
          placeholder="Flat, street, area"
          value={value.address ?? ""}
          onChange={(event) => set({ address: event.target.value || null })}
        />
      </label>
    </>
  );
}
