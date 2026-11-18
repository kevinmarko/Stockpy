import { useState } from "react";
import { useLocation, useNavigate } from "react-router";
import { Modal } from "./Modal";
import { theme } from "../theme";
import {
  useNavItems,
  sectionMatches,
  HUB_SECTIONS,
  SECTION_ORDER,
  SECTION_LABEL,
  SECTION_HOME,
  SECTION_ROUTE,
  SECTION_ICON,
  type NavItem,
  type NavSection,
} from "../navigation";
import { Menu, ArrowRight, Compass, MessageSquare } from "lucide-react";
import { useChat } from "../chat/ChatContext";

/**
 * State notes for the Settings entry ("update available", "AI capability
 * needs attention"). App.tsx computes them once and passes them to both nav
 * surfaces, which mark the Settings item (and, on mobile, the More button
 * that opens it) with a dot. They replace the old floating gear button.
 */
export interface SettingsAttention {
  needRefresh: boolean;
  llmAttention: boolean;
}

const NO_ATTENTION: SettingsAttention = { needRefresh: false, llmAttention: false };

function settingsLabel(a: SettingsAttention): string {
  const notes = [a.needRefresh ? "update available" : null, a.llmAttention ? "AI capability needs attention" : null].filter(
    (n): n is string => n != null
  );
  return notes.length > 0 ? `Settings (${notes.join(", ")})` : "Settings";
}

/** The two status dots, positioned over a nav icon. `idSuffix` keeps test ids unique per surface. */
function AttentionDots({ attention, idSuffix }: { attention: SettingsAttention; idSuffix: string }) {
  return (
    <>
      {attention.needRefresh && (
        <span
          aria-hidden
          data-testid={`pwa-update-dot${idSuffix}`}
          style={{
            position: "absolute",
            top: -3,
            right: -4,
            width: 9,
            height: 9,
            borderRadius: "50%",
            background: theme.caution,
            border: `2px solid ${theme.base}`,
          }}
        />
      )}
      {attention.llmAttention && (
        <span
          aria-hidden
          data-testid={`llm-config-dot${idSuffix}`}
          style={{
            position: "absolute",
            top: -3,
            left: -4,
            width: 9,
            height: 9,
            borderRadius: "50%",
            background: "transparent",
            border: `2px solid ${theme.caution}`,
            boxShadow: `0 0 0 1px ${theme.base}`,
          }}
        />
      )}
    </>
  );
}

/** Destinations on the mobile bar besides More: the cockpit and three hubs. */
const BAR_SECTIONS: NavSection[] = ["today", "trade", "strategies", "research"];

/** Section order inside the mobile More sheet: what the bar does not cover comes first. */
export const MORE_SECTION_ORDER: NavSection[] = ["system", "settings", "today", "trade", "strategies", "research"];

const sectionHeadingStyle = (fontSize: number, margin: string) => ({
  margin,
  fontSize,
  fontWeight: 700,
  letterSpacing: "0.04em",
  textTransform: "uppercase" as const,
  color: theme.textMuted,
  display: "flex",
  alignItems: "center",
  gap: 4,
  cursor: "pointer",
  background: "none",
  border: "none",
  padding: 0,
});

/** Mobile-only fixed tab bar: Today, Trade, Strategies, Research, More (hidden above the desktop breakpoint). */
export function BottomNav({ settingsAttention = NO_ATTENTION }: { settingsAttention?: SettingsAttention }) {
  const loc = useLocation();
  const nav = useNavigate();
  const path = loc.pathname;
  const [moreOpen, setMoreOpen] = useState(false);
  const items = useNavItems();
  const todayItem = items.find((it) => it.to === "/");

  const onBar = (section: NavSection) =>
    section === "today" ? !!todayItem?.match(path) : sectionMatches(items, section, path);
  const moreActive = !BAR_SECTIONS.some(onBar);
  const attention = settingsAttention.needRefresh || settingsAttention.llmAttention;

  const go = (to: string) => {
    setMoreOpen(false);
    nav(to);
  };

  return (
    <>
      <nav className="bottom-nav" aria-label="Primary">
        {BAR_SECTIONS.map((section) => {
          const Icon = section === "today" ? (todayItem?.ico ?? Compass) : SECTION_ICON[section as (typeof HUB_SECTIONS)[number]];
          return (
            <button
              key={section}
              className={`nav-item ${onBar(section) ? "active" : ""}`}
              onClick={() => nav(SECTION_HOME[section])}
            >
              <span className="nav-ico" aria-hidden>
                <Icon size={20} strokeWidth={2.5} />
              </span>
              <span className="nav-label">{SECTION_LABEL[section]}</span>
            </button>
          );
        })}
        <button
          className={`nav-item ${moreActive ? "active" : ""}`}
          onClick={() => setMoreOpen(true)}
          aria-haspopup="dialog"
          aria-expanded={moreOpen}
          aria-label={attention ? `More (${settingsLabel(settingsAttention)})` : "More"}
          data-testid="more-nav-button"
        >
          <span className="nav-ico" aria-hidden style={{ position: "relative", display: "inline-flex" }}>
            <Menu size={20} strokeWidth={2.5} />
            <AttentionDots attention={settingsAttention} idSuffix="-more" />
          </span>
          <span className="nav-label">More</span>
        </button>
      </nav>
      {moreOpen && (
        <Modal ariaLabel="More sections" onClose={() => setMoreOpen(false)}>
          <h2 style={{ margin: "0 0 12px", fontSize: "var(--t-title)" }}>More</h2>
          <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
            {MORE_SECTION_ORDER.map((section) => {
              // Today itself is on the bar; everything else is listed here.
              const sectionItems = items.filter((it) => it.section === section && it.to !== "/");
              if (sectionItems.length === 0) return null;
              const home = SECTION_HOME[section];
              return (
                <div key={section}>
                  <h3 style={{ margin: "0 0 8px" }}>
                    <button
                      type="button"
                      onClick={() => go(home)}
                      style={sectionHeadingStyle(12, "0")}
                      data-testid={`more-section-${section}`}
                      aria-label={`Go to ${SECTION_LABEL[section]}`}
                    >
                      {SECTION_LABEL[section]}
                      <span aria-hidden style={{ display: "inline-flex", alignItems: "center" }}>
                        <ArrowRight size={14} strokeWidth={3} />
                      </span>
                    </button>
                  </h3>
                  <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                    {sectionItems.map((it) => {
                      const active = it.match(path);
                      const Icon = it.ico;
                      const isSettings = it.to === "/settings";
                      return (
                        <button
                          key={it.to}
                          onClick={() => go(it.to)}
                          aria-label={isSettings ? settingsLabel(settingsAttention) : undefined}
                          style={{
                            display: "flex",
                            alignItems: "center",
                            gap: 12,
                            width: "100%",
                            justifyContent: "flex-start",
                            padding: "12px 14px",
                            minHeight: 48,
                            background: active ? theme.surface2 : "transparent",
                            border: `1px solid ${active ? theme.borderStrong : theme.border}`,
                            borderRadius: 10,
                            color: active ? theme.textPrimary : theme.textSecondary,
                            fontSize: 15,
                            fontWeight: 600,
                            cursor: "pointer",
                          }}
                        >
                          <span
                            aria-hidden
                            style={{ position: "relative", display: "inline-flex", alignItems: "center", color: active ? theme.growth : undefined }}
                          >
                            <Icon size={20} strokeWidth={2.5} />
                            {isSettings && <AttentionDots attention={settingsAttention} idSuffix="-sheet" />}
                          </span>
                          <span>{it.label}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>
        </Modal>
      )}
    </>
  );
}

/**
 * Desktop-only left sidebar (hidden below the desktop breakpoint — see
 * .sidebar in index.css). Today's items sit at the top with no heading; every
 * other section gets a heading that links to its hub. The AI chat toggle
 * lives in the sidebar footer on desktop, so no floating button covers the
 * content there (mobile keeps a floating chat button above the tab bar).
 */
export function Sidebar({ settingsAttention = NO_ATTENTION }: { settingsAttention?: SettingsAttention }) {
  const loc = useLocation();
  const nav = useNavigate();
  const path = loc.pathname;
  const items = useNavItems();
  const { isOpen: chatOpen, openChat, closeChat } = useChat();

  const renderItem = (it: NavItem) => {
    const Icon = it.ico;
    const isSettings = it.to === "/settings";
    return (
      <button
        key={it.to}
        className={`nav-item ${it.match(path) ? "active" : ""}`}
        onClick={() => nav(it.to)}
        aria-label={isSettings ? settingsLabel(settingsAttention) : undefined}
        data-testid={isSettings ? "sidebar-settings" : undefined}
      >
        <span className="nav-ico" aria-hidden style={{ position: "relative", display: "inline-flex" }}>
          <Icon size={18} strokeWidth={2.5} />
          {isSettings && <AttentionDots attention={settingsAttention} idSuffix="" />}
        </span>
        {it.label}
      </button>
    );
  };

  return (
    <nav className="sidebar" aria-label="Sections">
      <div className="sidebar-brand">
        <span aria-hidden><Compass size={18} strokeWidth={3} /></span> Stockpy Pilots
      </div>
      {SECTION_ORDER.map((section) => {
        const sectionItems = items.filter((it) => it.section === section);
        if (sectionItems.length === 0) return null;
        if (section === "today") return <div key={section}>{sectionItems.map(renderItem)}</div>;
        const hubRoute = section === "settings" ? undefined : SECTION_ROUTE[section];
        return (
          <div key={section} style={{ marginTop: 14 }}>
            {hubRoute ? (
              <button
                type="button"
                className={`sidebar-section ${path === hubRoute ? "active" : ""}`}
                onClick={() => nav(hubRoute)}
                style={sectionHeadingStyle(11, "0 10px 4px")}
              >
                {SECTION_LABEL[section]}
                <span aria-hidden style={{ display: "inline-flex", alignItems: "center" }}>
                  <ArrowRight size={12} strokeWidth={3} />
                </span>
              </button>
            ) : (
              <div style={{ ...sectionHeadingStyle(11, "0 10px 4px"), cursor: "default" }}>{SECTION_LABEL[section]}</div>
            )}
            {sectionItems.map(renderItem)}
          </div>
        );
      })}
      <div className="sidebar-footer">
        <button
          type="button"
          className={`nav-item ${chatOpen ? "active" : ""}`}
          onClick={() => (chatOpen ? closeChat() : openChat())}
          aria-label="Toggle AI Chat"
          aria-pressed={chatOpen}
          data-testid="sidebar-chat-button"
        >
          <span className="nav-ico" aria-hidden>
            <MessageSquare size={18} strokeWidth={2.5} />
          </span>
          AI Chat
        </button>
      </div>
    </nav>
  );
}
