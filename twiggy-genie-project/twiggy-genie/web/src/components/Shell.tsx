import { MessageCircle, ReceiptText, Settings2, ShoppingBag, UtensilsCrossed } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api";
import { DIET_LABEL, messageOf, words } from "../format";
import type { Cart, Meta, Profile } from "../types";
import { useChat } from "../useChat";
import { Browse } from "./Browse";
import { CartTicket } from "./CartTicket";
import { Chat } from "./Chat";
import { Logo } from "./Logo";
import { Orders } from "./Orders";
import { SettingsDialog } from "./SettingsDialog";

type Tab = "genie" | "menu" | "orders" | "cart";

const TABS = [
  { id: "genie", label: "Genie", Icon: MessageCircle },
  { id: "menu", label: "Menu", Icon: UtensilsCrossed },
  { id: "orders", label: "Orders", Icon: ReceiptText },
] as const;

interface Props {
  meta: Meta;
  profile: Profile;
  onProfile: (profile: Profile) => void;
  onSignOut: () => void;
}

export function Shell({ meta, profile, onProfile, onSignOut }: Props) {
  const [tab, setTab] = useState<Tab>("genie");
  const [cart, setCart] = useState<Cart | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [orderCount, setOrderCount] = useState(0);
  const noticeTimer = useRef(0);

  const say = useCallback((text: string) => {
    setNotice(text);
    clearTimeout(noticeTimer.current);
    noticeTimer.current = window.setTimeout(() => setNotice(null), 6000);
  }, []);

  const chat = useChat(
    setCart,
    useCallback(() => setOrderCount((n) => n + 1), []),
  );
  const { withdraw } = chat;

  const loadCart = useCallback(() => {
    api.cart().then(setCart, (error) => say(messageOf(error)));
  }, [say]);
  useEffect(loadCart, [loadCart]);

  /** Every cart edit outside chat goes through here, so stale previews never stay clickable. */
  const editCart = useCallback(
    async (request: () => Promise<Cart>): Promise<boolean> => {
      try {
        setCart(await request());
        withdraw();
        return true;
      } catch (error) {
        say(messageOf(error));
        loadCart();
        return false;
      }
    },
    [loadCart, say, withdraw],
  );

  const review = () => {
    setTab("genie");
    void chat.review();
  };

  const count = cart?.items.reduce((sum, item) => sum + item.quantity, 0) ?? 0;
  const avoiding = profile.allergens.length ? `, no ${profile.allergens.map(words).join(", ")}` : "";

  return (
    <div className="shell" data-tab={tab}>
      <header className="topbar">
        <Logo />
        <nav className="tabs" aria-label="Sections">
          {TABS.map(({ id, label, Icon }) => (
            <button key={id} aria-current={tab === id ? "page" : undefined} onClick={() => setTab(id)}>
              <Icon size={18} aria-hidden />
              {label}
            </button>
          ))}
          <button
            className="cart-tab"
            aria-current={tab === "cart" ? "page" : undefined}
            onClick={() => setTab("cart")}
          >
            <ShoppingBag size={18} aria-hidden />
            Cart{count > 0 && <span className="badge">{count}</span>}
          </button>
        </nav>
        <button className="profile-button" onClick={() => setSettingsOpen(true)}>
          <span>
            {profile.city} · {DIET_LABEL[profile.diet]}
            {avoiding}
          </span>
          <Settings2 size={18} aria-label="Edit profile and connections" />
        </button>
      </header>

      <main className="stage">
        <div hidden={tab !== "genie"} className="pane chat-pane">
          <Chat chat={chat} meta={meta} profile={profile} editCart={editCart} orderCount={orderCount} />
        </div>
        {tab === "menu" && <Browse meta={meta} cart={cart} editCart={editCart} />}
        {tab === "orders" && <Orders onBrowse={() => setTab("menu")} />}
      </main>

      <aside className="cart-side" aria-label="Your cart">
        <CartTicket cart={cart} busy={chat.busy} editCart={editCart} onReview={review} />
      </aside>

      {settingsOpen && (
        <SettingsDialog
          meta={meta}
          profile={profile}
          onClose={() => setSettingsOpen(false)}
          onSignOut={onSignOut}
          onSaved={(next) => {
            onProfile(next);
            withdraw();
            loadCart();
            say("Profile saved.");
          }}
        />
      )}
      <div className="notice" role="status">
        {notice && <p>{notice}</p>}
      </div>
    </div>
  );
}
