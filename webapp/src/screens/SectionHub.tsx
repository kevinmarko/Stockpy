import { useNavigate } from "react-router";
import { TabGuide } from "../components/TabGuide";
import {
  useNavItems,
  SECTION_BLURB,
  SECTION_HELP_KEY,
  SECTION_ICON,
  SECTION_LABEL,
  type CardHubSection,
} from "../navigation";
import { theme } from "../theme";

/**
 * SectionHub — the one landing page for every nav section with a hub
 * (`/trade`, `/research`, `/system`). Strategies lands on its tabbed screen
 * instead (screens/TabbedScreens.tsx, Phase C2).
 *
 * Its cards are NAV_ITEMS (plus injected custom views, via useNavItems())
 * filtered by section, in nav order, each with the item's own icon, label and
 * one-line `description`. There is no second, hand-kept card list, so a hub
 * cannot drift from the nav: the three hand-written hubs it replaced each
 * missed screens the nav carried (Research listed 10 of 15, Trading 4 of 6).
 * SectionHub.test.tsx pins that every item of a section is on its hub.
 */
export function SectionHub({ section }: { section: CardHubSection }) {
  const nav = useNavigate();
  const items = useNavItems().filter((it) => it.section === section);
  const SectionIcon = SECTION_ICON[section];

  return (
    <div className="screen" data-testid={`hub-${section}`}>
      <div style={{ display: "flex", alignItems: "center", gap: "var(--s-2)" }}>
        <span aria-hidden style={{ display: "inline-flex", color: theme.textSecondary }}>
          <SectionIcon size={22} strokeWidth={2.5} />
        </span>
        <h1 className="screen-title" style={{ margin: 0 }}>
          {SECTION_LABEL[section]}
        </h1>
      </div>
      <p className="screen-sub">{SECTION_BLURB[section]}</p>

      <TabGuide tabKey={SECTION_HELP_KEY[section]} />

      <ul className="hub-grid" aria-label={`${SECTION_LABEL[section]} screens`}>
        {items.map((it) => {
          const Icon = it.ico;
          const descId = `hub-desc-${it.to.replace(/[^a-z0-9]+/gi, "-")}`;
          return (
            <li key={it.to}>
              <button
                type="button"
                className="card card-pad hub-card"
                onClick={() => nav(it.to)}
                aria-label={it.label}
                aria-describedby={it.description ? descId : undefined}
              >
                <span className="hub-card-head">
                  <span aria-hidden className="hub-card-ico">
                    <Icon size={20} strokeWidth={2.5} />
                  </span>
                  <span className="hub-card-label">{it.label}</span>
                </span>
                {it.description && (
                  <span id={descId} className="hub-card-desc">
                    {it.description}
                  </span>
                )}
              </button>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
