import { useEffect, useState } from "react";
import {
  Navigate,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router";
import { Dashboard } from "./screens/Dashboard";
import { Home } from "./screens/Home";
import { Onboarding } from "./screens/Onboarding";

import { readOnboarding } from "./onboarding";
import { lazyNamed } from "./lazyScreen";
import { TokenGate } from "./components/TokenGate";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { ExplainTickerProvider } from "./context/ExplainTickerContext";
import { SearchDefaultProvider } from "./context/SearchDefaultContext";
import { TopStatusBar } from "./components/TopStatusBar";
import { ToastProvider } from "./components/ToastProvider";
import { DensityProvider } from "./components/DensityContext";
import { AutoRefreshProvider } from "./components/AutoRefreshContext";
import { ExecutionModeProvider } from "./components/ExecutionModeContext";
import { JobStatusProvider } from "./components/JobStatusContext";
import { ThemeProvider } from "./context/ThemeContext";
import { needsTokenEntry } from "./auth/apiToken";
import { usePwaStatus } from "./hooks/usePwaStatus";
import { useApi } from "./hooks/useApi";
import { api } from "./api/client";
import type { CommandManifest, LlmStatus } from "./api/types";

import { useChat } from "./chat/ChatContext";
import { MessageSquare } from "lucide-react";
import { BottomNav, Sidebar, type SettingsAttention } from "./components/BottomNavigation";
import { LEGACY_REDIRECTS, routeFamilyKey } from "./navigation";

// Route-level code splitting: every screen except the first route (`/` →
// Home/Dashboard) and Onboarding loads in its own chunk on first visit, and the
// shell overlays (chat, palette, drawers) load after first paint.
const Comparison = lazyNamed(() => import("./screens/Comparison"), "Comparison");
const PilotDetail = lazyNamed(() => import("./screens/PilotDetail"), "PilotDetail");
const Portfolio = lazyNamed(() => import("./screens/Portfolio"), "Portfolio");
const SymbolDetail = lazyNamed(() => import("./screens/SymbolDetail"), "SymbolDetail");
const Activity = lazyNamed(() => import("./screens/Activity"), "Activity");
const Models = lazyNamed(() => import("./screens/Models"), "Models");
const Attribution = lazyNamed(() => import("./screens/Attribution"), "Attribution");
const Observability = lazyNamed(() => import("./screens/Observability"), "Observability");
const PipelineDashboard = lazyNamed(() => import("./screens/PipelineDashboard"), "PipelineDashboard");
const SettingsLayout = lazyNamed(() => import("./screens/SettingsLayout"), "SettingsLayout");
const SettingsGeneral = lazyNamed(() => import("./screens/SettingsGeneral"), "SettingsGeneral");
const SettingsData = lazyNamed(() => import("./screens/SettingsData"), "SettingsData");
const SettingsUniverse = lazyNamed(() => import("./screens/SettingsUniverse"), "SettingsUniverse");
const SettingsBrokers = lazyNamed(() => import("./screens/SettingsBrokers"), "SettingsBrokers");
const SettingsModules = lazyNamed(() => import("./screens/SettingsModules"), "SettingsModules");
const StrategyMatrix = lazyNamed(() => import("./screens/StrategyMatrix"), "StrategyMatrix");
const SettingsManager = lazyNamed(() => import("./screens/SettingsManager"), "SettingsManager");
const SentimentSettings = lazyNamed(() => import("./screens/SentimentSettings"), "SentimentSettings");
const SectorSelectionSettings = lazyNamed(() => import("./screens/SectorSelectionSettings"), "SectorSelectionSettings");
const FmpSettings = lazyNamed(() => import("./screens/FmpSettings"), "FmpSettings");
const SettingsReference = lazyNamed(() => import("./screens/SettingsReference"), "SettingsReference");
const FeatureFlagsScreen = lazyNamed(() => import("./screens/FeatureFlagsScreen"), "FeatureFlagsScreen");
const AIControlCenter = lazyNamed(() => import("./screens/AIControlCenter"), "AIControlCenter");
const DataExplorer = lazyNamed(() => import("./screens/DataExplorer"), "DataExplorer");
const SymbolScreener = lazyNamed(() => import("./screens/SymbolScreener"), "SymbolScreener");
const TradeHistory = lazyNamed(() => import("./screens/TradeHistory"), "TradeHistory");
const SignalBreakdown = lazyNamed(() => import("./screens/SignalBreakdown"), "SignalBreakdown");
const SentimentDynamics = lazyNamed(() => import("./screens/SentimentDynamics"), "SentimentDynamics");
const SectorSelection = lazyNamed(() => import("./screens/SectorSelection"), "SectorSelection");
const Commands = lazyNamed(() => import("./screens/Commands"), "Commands");
const Console = lazyNamed(() => import("./screens/Console"), "Console");
const ReportLibrary = lazyNamed(() => import("./screens/ReportLibrary"), "ReportLibrary");
const PromptRegistry = lazyNamed(() => import("./screens/PromptRegistry"), "PromptRegistry");
const AgenticTrading = lazyNamed(() => import("./screens/AgenticTrading"), "AgenticTrading");
const TrendsAttention = lazyNamed(() => import("./screens/TrendsAttention"), "TrendsAttention");
const DiagnosticsBench = lazyNamed(() => import("./screens/DiagnosticsBench"), "DiagnosticsBench");
const SectionHub = lazyNamed(() => import("./screens/SectionHub"), "SectionHub");
const ForecastsScreen = lazyNamed(() => import("./screens/TabbedScreens"), "ForecastsScreen");
const PilotsScreen = lazyNamed(() => import("./screens/TabbedScreens"), "PilotsScreen");
const StrategiesScreen = lazyNamed(() => import("./screens/TabbedScreens"), "StrategiesScreen");
const CustomView = lazyNamed(() => import("./screens/CustomView"), "CustomView");
const Help = lazyNamed(() => import("./screens/Help"), "Help");
const PaperBroker = lazyNamed(() => import("./screens/PaperBroker"), "PaperBroker");
const SettingsPaperBroker = lazyNamed(() => import("./screens/SettingsPaperBroker"), "SettingsPaperBroker");
const LiveTradeApprovals = lazyNamed(() => import("./screens/LiveTradeApprovals"), "LiveTradeApprovals");
const RetrospectiveJournal = lazyNamed(() => import("./screens/RetrospectiveJournal"), "RetrospectiveJournal");
const CreateDataApp = lazyNamed(() => import("./screens/CreateDataApp"), "CreateDataApp");
const CommandPaletteModal = lazyNamed(() => import("./components/CommandPaletteModal"), "CommandPaletteModal", null);
const ReportPreviewModal = lazyNamed(() => import("./components/ReportPreviewModal"), "ReportPreviewModal", null);
const TickerDrawer = lazyNamed(() => import("./components/TickerDrawer"), "TickerDrawer", null);
const ExplainTickerDrawer = lazyNamed(() => import("./components/ExplainTickerDrawer"), "ExplainTickerDrawer", null);
const UniverseTransparency = lazyNamed(() => import("./screens/UniverseTransparency"), "UniverseTransparency");
const AIChatInterface = lazyNamed(() => import("./components/AIChatInterface"), "default", null);

/**
 * Status notes for the Settings nav entry (a waiting app update, an AI
 * capability that needs attention), read once here and shown as dots on the
 * Settings item in the Sidebar and the mobile More sheet (and on the More
 * button itself). They used to ride on a floating gear button that covered
 * screen content; Settings is in the nav now, so the gear is gone.
 */
function useSettingsAttention(): SettingsAttention {
  const pwa = usePwaStatus();
  const { data: llm } = useApi<LlmStatus>(() => api.getLlmStatus(), []);
  return { needRefresh: pwa.needRefresh, llmAttention: llm?.attention === true };
}

/**
 * A LEGACY_REDIRECTS route: `replace` to the new path, keeping the query
 * string and hash, so a deep link such as `/calibration?x=1#y` lands on
 * `/strategies/calibration?x=1#y` (a plain `<Navigate to>` drops both).
 */
function LegacyRedirect({ to }: { to: string }) {
  const { search, hash } = useLocation();
  return <Navigate to={{ pathname: to, search, hash }} replace />;
}

/** Mobile-only floating chat toggle (hidden from 900px, where the Sidebar footer carries it). */
function ChatButton({ isOpen, onOpen, onClose }: { isOpen: boolean; onOpen: () => void; onClose: () => void }) {
  return (
    <button
      className="btn chat-fab"
      onClick={() => (isOpen ? onClose() : onOpen())}
      aria-label="Toggle AI Chat"
      data-testid="chat-button"
    >
      <MessageSquare size={18} />
    </button>
  );
}

export default function App() {
  const [done, setDone] = useState(() => readOnboarding().completed);
  const [tokenGated] = useState(() => needsTokenEntry());
  const { isOpen: isChatOpen, contextText: chatContextText, openChat, closeChat } = useChat();
  const [isPaletteOpen, setIsPaletteOpen] = useState(false);
  const [inspectedTicker, setInspectedTicker] = useState<string | null>(null);
  const [previewReportName, setPreviewReportName] = useState<string | null>(null);
  const location = useLocation();
  const navigate = useNavigate();

  const { data: commandManifest } = useApi<CommandManifest>(() => api.getCommands(), []);
  const settingsAttention = useSettingsAttention();

  useEffect(() => {
    const handleKeyDown = (e: globalThis.KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setIsPaletteOpen((prev) => !prev);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, []);

  if (tokenGated) {
    return <TokenGate />;
  }

  if (!done) {
    return (
      <div className="app app-standalone">
        <Routes>
          <Route path="*" element={<Onboarding onDone={() => setDone(true)} />} />
        </Routes>
      </div>
    );
  }

  return (
    <ThemeProvider>
      <ToastProvider>
        <DensityProvider>
          <AutoRefreshProvider>
          <ExecutionModeProvider>
          <JobStatusProvider>
          <SearchDefaultProvider>
          <ExplainTickerProvider>
          <div className="app app-shell">
            <Sidebar settingsAttention={settingsAttention} />
            <div className="app-main">
              <TopStatusBar />
              <ErrorBoundary key={routeFamilyKey(location.pathname)}>
                <Routes>
                  <Route path="/" element={<Home />} />
                  <Route path="/today" element={<Dashboard />} />
                  <Route path="/marketplace" element={<PilotsScreen />} />
                  <Route path="/marketplace/:tab" element={<PilotsScreen />} />
                  <Route path="/compare" element={<Comparison />} />
                  <Route path="/pilots/:id" element={<PilotDetail />} />
                  <Route path="/symbol/:ticker" element={<SymbolDetail />} />
                  <Route path="/activity" element={<Activity />} />
                  <Route path="/models" element={<Models />} />
                  <Route path="/retrospective" element={<RetrospectiveJournal />} />
                  <Route path="/attribution" element={<Attribution />} />
                  <Route path="/observability" element={<Observability />} />
                  <Route path="/pipeline" element={<PipelineDashboard />} />
                  <Route path="/data-explorer" element={<DataExplorer />} />
                  <Route path="/symbol-screener" element={<SymbolScreener />} />
                  <Route path="/trade-history" element={<TradeHistory />} />
                  <Route path="/signals" element={<SignalBreakdown />} />
                  <Route path="/sentiment" element={<SentimentDynamics />} />
                  <Route path="/forecast" element={<ForecastsScreen />} />
                  <Route path="/forecast/:tab" element={<ForecastsScreen />} />
                  <Route path="/sector-selection" element={<SectorSelection />} />
                  <Route path="/commands" element={<Commands />} />
                  <Route path="/console" element={<Console />} />
                  <Route path="/operations/reports" element={<ReportLibrary />} />
                  <Route path="/agentic" element={<AgenticTrading />} />
                  <Route path="/trade" element={<SectionHub section="trade" />} />
                  <Route path="/strategies" element={<StrategiesScreen />} />
                  <Route path="/strategies/:tab" element={<StrategiesScreen />} />
                  <Route path="/research" element={<SectionHub section="research" />} />
                  <Route path="/system" element={<SectionHub section="system" />} />
                  {Object.entries(LEGACY_REDIRECTS).map(([from, to]) => (
                    <Route key={from} path={from} element={<LegacyRedirect to={to} />} />
                  ))}
                  <Route path="/research/trends" element={<TrendsAttention />} />
                  <Route path="/research/diagnostics" element={<DiagnosticsBench />} />
                  <Route path="/universe" element={<UniverseTransparency />} />
                  <Route path="/portfolio" element={<Portfolio />} />
                  <Route path="/paper-broker" element={<PaperBroker />} />
                  <Route path="/live-trade-approvals" element={<LiveTradeApprovals />} />
                  <Route path="/create-data-app" element={<CreateDataApp />} />
                  <Route path="/app/:slug" element={<CustomView />} />
                  <Route path="/help" element={<Help />} />
                  <Route path="/settings" element={<SettingsLayout />}>
                    <Route index element={<SettingsGeneral />} />
                    <Route path="data" element={<SettingsData />} />
                    <Route path="universe" element={<SettingsUniverse />} />
                    <Route path="brokers" element={<SettingsBrokers />} />
                    <Route path="modules" element={<SettingsModules />} />
                    <Route path="strategy" element={<StrategyMatrix />} />
                    <Route path="tunables" element={<SettingsManager />} />
                    <Route path="sentiment" element={<SentimentSettings />} />
                    <Route path="sector-selection" element={<SectorSelectionSettings />} />
                    <Route path="fmp" element={<FmpSettings />} />
                    <Route path="paper-broker" element={<SettingsPaperBroker />} />
                    <Route path="feature-flags" element={<FeatureFlagsScreen />} />
                    <Route path="reference" element={<SettingsReference />} />
                    <Route path="ai" element={<AIControlCenter />} />
                    <Route path="prompts" element={<PromptRegistry />} />
                  </Route>
                  <Route path="*" element={<Navigate to="/" replace />} />
                </Routes>
              </ErrorBoundary>
            </div>
            <BottomNav settingsAttention={settingsAttention} />
            <ChatButton isOpen={isChatOpen} onOpen={() => openChat()} onClose={closeChat} />
            <AIChatInterface isOpen={isChatOpen} onClose={closeChat} contextText={chatContextText} />

            <CommandPaletteModal
              isOpen={isPaletteOpen}
              onClose={() => setIsPaletteOpen(false)}
              commands={commandManifest?.commands ?? []}
              strategyRegistry={commandManifest?.strategy_registry ?? []}
              onSelectCommandForBuilder={(spec) => {
                setIsPaletteOpen(false);
                navigate(`/commands?builder=${spec.name}`);
              }}
              onInspectTicker={(sym) => {
                setInspectedTicker(sym);
                setIsPaletteOpen(false);
              }}
              onPreviewReport={(name) => {
                setPreviewReportName(name);
                setIsPaletteOpen(false);
              }}
              onNavigate={navigate}
            />

            {inspectedTicker && (
              <TickerDrawer
                symbol={inspectedTicker}
                onClose={() => setInspectedTicker(null)}
              />
            )}

            {previewReportName && (
              <ReportPreviewModal
                name={previewReportName}
                onClose={() => setPreviewReportName(null)}
              />
            )}

            <ExplainTickerDrawer />
          </div>
          </ExplainTickerProvider>
          </SearchDefaultProvider>
          </JobStatusProvider>
          </ExecutionModeProvider>
        </AutoRefreshProvider>
      </DensityProvider>
    </ToastProvider>
    </ThemeProvider>
  );
}
