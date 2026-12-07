import { requestId } from "./api";
import { reviewNextAction } from "./reviewNextAction";
import { ReviewQueuePanel, reviewLabels } from "./ReviewQueuePanel";
import { EnrichmentGaps, GapSummary } from "./EnrichmentGaps";
import { musicGapFilters } from "./musicGapFilters";
import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import {
  Activity,
  ArrowDown,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  AudioLines,
  BookOpen,
  Check,
  CheckCheck,
  ChevronRight,
  CircleAlert,
  CircleHelp,
  Clock3,
  Disc3,
  FolderCheck,
  FolderSearch,
  Library,
  ListMusic,
  LoaderCircle,
  LockKeyhole,
  LogOut,
  Moon,
  Music2,
  Plus,
  RefreshCw,
  Save,
  Search,
  Settings2,
  ShieldCheck,
  SlidersHorizontal,
  Sun,
  Trash2,
  WandSparkles,
  X,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { api, ApiError, messageFor, setSession } from "./api";
import { OperationsPanel } from "./OperationsPanel";
import { ProvidersPanel } from "./ProvidersPanel";
import { AutomationPanel } from "./AutomationPanel";
import { RecordingTypePanel, recordingLabel, recordingPanelKey } from "./RecordingTypePanel";
import { SchedulePanel } from "./SchedulePanel";
import { DeliveryPanel } from "./DeliveryPanel";
import { ReportView } from "./ReportView";
import { WorkflowOverview } from "./WorkflowOverview";
import { awaitReviewWrite, nextReviewId } from "./workflow";
import { GettingStarted, HelpPage } from "./GettingStarted";
import { clearGuideState, readGuideState, saveGuideState } from "./guideState";
import type { GuideStep } from "./guideState";
import type { CollectionFilter } from "./CollectionOverview";
import { AnalysisPanel } from "./AnalysisPanel";
import { YouTubePanel } from "./YouTubePanel";
import { CueView } from "./CueView";
import { AudioPlayer } from "./AudioPlayer";
import { PublishedTrackSearch, TrackFilters } from "./TrackFilters";
import AudioAuditSummary from "./AudioAuditSummary";
import { formatScannedFileSize } from "./scannedFileSize";
import PwaStatus from "./PwaStatus";
import { createPwaReloadGuard } from "./pwaReloadGuard";
import { acceptDetailNavigation, loadLatestResult, loadOrderedResult } from "./detailNavigation";
import { followAppEvents, observeForeground } from "./foregroundActivity";
import { useOwnerActivity } from "./ownerActivity";
import { JobsView } from "./JobsView";
import { clearView, readSourcesOpen, readView, saveSourcesOpen } from "./viewState";
import { AppBackContext, useAppHistory, useBackLayer } from "./useAppHistory";
import { navigationKey } from "./appHistory";
import type { Page, ViewState } from "./viewState";
import { useViewPersistence } from "./useViewPersistence";
import {
  clearPlaybackSession,
  playbackSessionFor,
  readPlaybackSession,
  restorePlaybackSession,
  savePlaybackSession,
} from "./playbackSession";
import TimingReview from "./TimingReview";
import { TrackPolicyPanel } from "./TrackPolicyPanel";
import { SourcePriorityPanel } from "./SourcePriorityPanel";
import LyricsReviewPanel from "./LyricsReviewPanel";
import { ProviderPolicyPanel } from "./ProviderPolicyPanel";
import PublicationPanel from "./PublicationPanel";
import { SidecarPublicationPanel } from "./SidecarPublicationPanel";
import { WebhooksPanel } from "./WebhooksPanel";
import RetentionPanel from "./RetentionPanel";
import { jobNames } from "./jobs";
import { changedTags, editorBaseline, editorDraftChanged, lyricsDraftChanged } from "./edits";
import { formatTime, parseLyrics, parseTime, serializeLyrics, validateLyrics } from "./lyrics";
import type { LyricLine } from "./lyrics";
import { editDocument } from "./lyrics-document";
import LyricsDocumentEditor from "./LyricsDocumentEditor";
import LyricsImport from "./LyricsImport";
import MediaSlotsPanel from "./MediaSlotsPanel";
import type { SlotSelection } from "./MediaSlotsPanel";
import ArtworkImport from "./ArtworkImport";
import SavedArtwork from "./SavedArtwork";
import type { ArtworkReceipt } from "./ArtworkImport";
import { reconcileImportedLines } from "./lyrics-document";
import { Pagination } from "./Pagination";
import type { Job, Session, Summary, Tags, Track, TrackPage, CueTrack } from "./types";

type Playback = {
  track: Track;
  cue?: CueTrack;
  autoPlay: boolean;
  initialPosition?: number;
  restored?: boolean;
  search: string;
  filter: string;
  serial: number;
};
type Neighbors = {
  catalog_position: number | null;
  previous_id: string | null;
  next_id: string | null;
  position: number | null;
  total: number;
};
const navigation: Array<{ id: Page; title: string; icon: LucideIcon }> = [
  { id: "reports", title: "Обзор", icon: BookOpen },
  { id: "library", title: "Коллекция", icon: Library },
  { id: "jobs", title: "Обработка", icon: Activity },
  { id: "ready", title: "Готовые файлы", icon: FolderCheck },
];
const states: Record<string, string> = {
  paused: "Приостановлено",
  waiting_provider: "Пауза внешнего источника",
  deferred: "Ожидает повтора",
  queued: "В очереди",
  running: "В работе",
  completed: "Завершено",
  completed_with_errors: "Завершено с ошибками",
  succeeded: "Завершено",
  failed: "Ошибка",
  canceled: "Отменено",
  cancelled: "Отменено",
  cancelled_partial: "Отменено частично",
  interrupted: "Прервано",
  needs_review: "Нужно решение",
  pending: "Ожидание",
  partial: "Частично",
  idle: "Ожидает работу",
  online: "В сети",
  offline: "Нет связи",
  ready: "Готово",
  ok: "Проверено",
  indexed: "В каталоге",
  accepted: "Принято",
  missing: "Файл недоступен",
  conflict: "Конфликт версий",
  error: "Ошибка",
  scanned: "В каталоге",
  unsupported: "Только чтение",
};
const activeStates = [
  "queued",
  "running",
  "pending",
  "paused",
  "waiting_provider",
  "waiting_authorization",
  "deferred",
];
const detailAnalysisKinds = new Set(["analyze", "recognize", "align", "transcribe"]);
const fields = [
  { key: "title", title: "Название" },
  { key: "artist", title: "Исполнитель" },
  { key: "album", title: "Альбом" },
  { key: "date", title: "Год / дата" },
  { key: "tracknumber", title: "Номер трека" },
];
const textTag = (tags: Tags | undefined, key: string) => {
  const value = tags?.[key];
  return Array.isArray(value) ? value.join("; ") : value == null ? "" : String(value);
};
const titleOf = (track: Track) =>
  textTag(track.tags, "title") ||
  track.filename ||
  track.relative_path.split("/").pop() ||
  "Без названия";
const artistOf = (track: Track) => textTag(track.tags, "artist") || "Исполнитель не указан";
function tracksWithMatchingLabels(items: Track[]) {
  const firstByLabel = new Map<string, string>();
  const matching = new Set<string>();
  for (const track of items) {
    const label = JSON.stringify([titleOf(track), artistOf(track)]);
    const first = firstByLabel.get(label);
    if (first === undefined) firstByLabel.set(label, track.id);
    else {
      matching.add(first);
      matching.add(track.id);
    }
  }
  return matching;
}
const durationOf = (value?: number) =>
  value && Number.isFinite(value)
    ? `${Math.floor(value / 60)}:${String(Math.floor(value % 60)).padStart(2, "0")}`
    : "-";
const dateOf = (value?: string | null) =>
  value
    ? new Date(value).toLocaleString("ru-RU", {
        dateStyle: "short",
        timeStyle: "short",
      })
    : "Нет данных";
const countOf = (value?: number) => (value == null ? "-" : value.toLocaleString("ru-RU"));

function Spinner({ label = "Загрузка" }: { label?: string }) {
  return (
    <span className="loading">
      <LoaderCircle className="spin" size={20} aria-hidden="true" />
      {label}
    </span>
  );
}
function ErrorBox({ message, retry }: { message: string; retry?: () => void }) {
  return (
    <div className="notice error" role="alert">
      <CircleAlert size={20} aria-hidden="true" />
      <div>{message}</div>
      {retry && (
        <button className="text-button" onClick={retry}>
          Повторить
        </button>
      )}
    </div>
  );
}
function Badge({ children, tone = "" }: { children: React.ReactNode; tone?: string }) {
  return <span className={`badge ${tone}`}>{children}</span>;
}
function Cover({
  track,
  large = false,
  preview,
}: {
  track: Track;
  large?: boolean;
  preview?: string;
}) {
  const [failed, setFailed] = useState(false);
  const source =
    preview ||
    (track.has_art ? `/api/tracks/${encodeURIComponent(track.id)}/art?v=${track.sha256}` : "");
  useEffect(() => setFailed(false), [source]);
  return (
    <div className={`cover ${large ? "large" : ""}`}>
      {source && !failed ? (
        <img src={source} alt={`Обложка: ${titleOf(track)}`} onError={() => setFailed(true)} />
      ) : (
        <Disc3 size={large ? 56 : 24} strokeWidth={1.4} aria-label="Нет обложки" />
      )}
    </div>
  );
}

function Login({ onLogin, initialError }: { onLogin: () => Promise<void>; initialError?: string }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(initialError || "");
  useEffect(() => {
    if (initialError) setError(initialError);
  }, [initialError]);
  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api("/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
      setPassword("");
      await onLogin();
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="login-layout">
      <div className="login-story">
        <div className="brand">
          <span className="brand-mark">
            <AudioLines />
          </span>
          Фонотека
        </div>
        <div>
          <div className="eyebrow">ВАША МУЗЫКА. В ПОРЯДКЕ.</div>
          <h1>
            У каждой песни
            <br />
            свое место.
          </h1>
          <p>
            Метаданные, обложки и слова, которые звучат вовремя. Ваша коллекция под вашим контролем.
          </p>
          <div className="record-illustration" aria-hidden="true">
            <div className="record">
              <div />
            </div>
            <span className="record-label">
              <Music2 size={19} />
              Личная коллекция
            </span>
          </div>
        </div>
        <span className="story-foot">
          <ShieldCheck size={16} />
          Ваша музыка в порядке.
        </span>
      </div>
      <main className="login-main">
        <form className="login-card" onSubmit={submit}>
          <div className="icon-surface">
            <LockKeyhole size={27} />
          </div>
          <h2>С возвращением</h2>
          <p className="muted">Войдите, чтобы открыть свою фонотеку.</p>
          {error && <ErrorBox message={error} />}
          <label>
            Логин
            <input
              autoComplete="username"
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              required
              autoFocus
            />
          </label>
          <label>
            Пароль
            <input
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </label>
          <button
            className="button primary wide"
            type="submit"
            disabled={busy || !username || !password}
          >
            {busy ? (
              <Spinner label="Входим" />
            ) : (
              <>
                Открыть фонотеку
                <ArrowRight size={18} />
              </>
            )}
          </button>
          <p className="login-note">
            Для работы нужен вход. Учетная запись настраивается при установке.
          </p>
        </form>
        <span className="muted small">Фонотека · первая рабочая версия</span>
      </main>
    </div>
  );
}

export default function App() {
  const initialView = useRef(readView()).current;
  const pwaReloadGuard = useRef(createPwaReloadGuard()).current;
  const [pwaActivating, setPwaActivating] = useState(false);
  const initialPlayback = useRef(readPlaybackSession()).current;
  const savedPlayback = useRef(initialPlayback);
  const [session, updateSession] = useState<Session | null>(null);
  const [sessionError, setSessionError] = useState("");
  const [page, setPage] = useState<Page>(initialView.page);
  const [guideStep, setGuideStep] = useState<GuideStep>(
    initialView.guideStep || readGuideState().step,
  );
  useEffect(() => {
    if (session?.authenticated) saveGuideState({ step: guideStep, history: [] });
  }, [guideStep, session?.authenticated]);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [trackPage, setTrackPage] = useState<{
    key: string;
    data: TrackPage;
  } | null>(null);
  const [catalogError, setCatalogError] = useState("");
  const tracks = trackPage?.data ?? null;
  const [jobs, setJobs] = useState<Job[]>([]);
  const [search, setSearch] = useState(initialView.query);
  const [query, setQuery] = useState(initialView.query);
  const [filter, setFilter] = useState(initialView.filter);
  const retryScope = Object.hasOwn(musicGapFilters, filter) ? filter : "pending";
  const [pageNumber, setPageNumber] = useState(initialView.pageNumber);
  const trackRequest = `/tracks?search=${encodeURIComponent(query)}&page=${pageNumber}&page_size=30&filter=${encodeURIComponent(filter)}`;
  const resultsUpdating =
    search !== query || (trackPage !== null && trackPage.key !== trackRequest);
  const [selected, setSelected] = useState<Track | null>(null);
  const [selectedId, setSelectedId] = useState(initialView.selectedId);
  const [dirty, setDirty] = useState(false);
  const [policyDirty, setPolicyDirty] = useState(false);
  const [showReports, setShowReports] = useState(false);
  const [writtenTrack, setWrittenTrack] = useState<{
    id: string;
    name: string;
  } | null>(null);
  const [focusSection, setFocusSection] = useState<{
    id: string;
    kind: "quality" | "plan";
  } | null>(null);
  const [reviewVersion, setReviewVersion] = useState(0);
  const qualityElement = useRef<HTMLDetailsElement>(null),
    planElement = useRef<HTMLDetailsElement>(null);
  const publicationRevision =
    jobs
      .filter(
        (job) =>
          job.kind === "publish" ||
          job.kind === "audit" ||
          job.kind === "apply" ||
          job.kind === "rollback_ready",
      )
      .slice(0, 4)
      .map((job) => job.id + job.state)
      .join("|") + reviewVersion;
  useEffect(() => {
    if (!focusSection) return;
    const node =
      focusSection.kind === "plan" && page === "ready"
        ? planElement.current
        : focusSection.kind === "quality" && page === "review" && selected?.id === focusSection.id
          ? qualityElement.current
          : null;
    if (node) {
      node.open = true;
      node.querySelector("summary")?.focus({ preventScroll: true });
      node.scrollIntoView?.({ block: "start" });
      setFocusSection(null);
    }
  }, [page, selected?.id, focusSection]);
  function showPlan() {
    navigate("ready");
    setFocusSection({ kind: "plan", id: "" });
  }
  async function fixTrack(id: string, reason = "accepted_file_revision_required") {
    if (
      await openTrack({ id }, "review", {
        context: { search: "", filter: "all" },
      })
    ) {
      setWrittenTrack((current) => (current?.id === id ? null : current));
      if (
        ![
          "missing_title",
          "missing_artist",
          "missing_album",
          "missing_cover",
          "critical_file_conflict",
          "cue_read_only",
          "possible_mix_requires_manual_review",
        ].includes(reason)
      )
        setFocusSection({ kind: "quality", id });
    }
  }
  const pendingReviewWrites = useRef(
    new Map<string, { job: Job; nextId: string | null; nextPage: number; coverOnly: boolean }>(),
  );
  const [reviewMoveAction, setReviewMoveAction] = useState<"write" | "skip" | null>(null);
  const reviewMoving = reviewMoveAction !== null;
  const reviewLock = useRef(false);
  const [reviewDirty, setReviewDirty] = useState(false);
  const [settingsDirty, setSettingsDirty] = useState(false);
  const [loading, setLoading] = useState(false);
  const [openingTrackId, setOpeningTrackId] = useState("");
  const detailLoading = Boolean(openingTrackId);
  const [detailJob, setDetailJob] = useState<{
    id: string;
    trackId: string;
    revision: string;
    writeKey?: string;
  } | null>(null);
  const [sourceSelectionActive, setSourceSelectionActive] = useState(false);
  const [error, setError] = useState("");
  const [statusError, setStatusError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [theme, setTheme] = useState(() => {
    try {
      return localStorage.getItem("phonoteka-theme") || "system";
    } catch {
      return "system";
    }
  });
  const [playback, setPlayback] = useState<Playback | null>(null);
  const playbackRequests = useRef(0);
  const authenticated = useRef(false);
  authenticated.current = !!session?.authenticated;
  const ownerActivity = useOwnerActivity(
    session,
    () => authenticated.current,
    (value) => {
      setSession(value);
      updateSession(value);
    },
  );
  const currentPlayback = useRef(playback);
  currentPlayback.current = playback;
  const playbackPosition = useRef(initialPlayback?.position || 0);
  const lastPlaybackWrite = useRef(0);
  const audioReady = useRef(false);
  const [restoringPlayback, setRestoringPlayback] = useState(!!initialPlayback);
  const [audioTime, setAudioTime] = useState(0);
  const [audioSupported, setAudioSupported] = useState(false);
  const audioRef = useRef<HTMLAudioElement>(null);
  const [neighbors, setNeighbors] = useState<Neighbors | null>(null);
  const [playerNavigating, setPlayerNavigating] = useState(false);
  const navigationLock = useRef(false);
  const [restoringDetail, setRestoringDetail] = useState(
    !!initialView.selectedId && ["review", "lyrics"].includes(initialView.page),
  );
  const saveCurrentView = useViewPersistence(
    { page, query: search, filter, pageNumber, selectedId, guideStep },
    initialView,
    !!tracks && !loading && !detailLoading && !restoringDetail && !restoringPlayback,
    !!session?.authenticated,
  );
  const navigationHistory = useAppHistory({
    authenticated: !!session?.authenticated,
    view: { page, query: search, filter, pageNumber, selectedId, guideStep },
    capture: saveCurrentView.capture,
    approve: (target) =>
      (["review", "lyrics"].includes(page) &&
        ["review", "lyrics"].includes(target.page) &&
        selectedId === target.selectedId) ||
      clearDirty(),
    apply: restoreNavigation,
  });
  useBackLayer(
    detailLoading,
    () => {
      ++detailSequence.current;
      setOpeningTrackId("");
      setRestoringDetail(false);
    },
    10,
    navigationHistory.layers,
  );
  function resetNavigation() {
    ++requestSequence.current;
    catalogRead.current?.abort();
    setCatalogError("");
    statusSequence.current.committed = ++statusSequence.current.issued;
    ++detailSequence.current;
    setLoading(false);
    setOpeningTrackId("");
    setRestoringDetail(false);
    navigationHistory.clear();
    clearView();
    clearGuideState();
    setGuideStep("folder");
    setPage("reports");
    setSearch("");
    setQuery("");
    setFilter("all");
    setPageNumber(1);
    setSelectedId("");
    setSelected(null);
    setTrackPage(null);
    setSummary(null);
    setJobs([]);
    setStatusError("");
    setDirty(false);
    setPolicyDirty(false);
    setReviewDirty(false);
    setSettingsDirty(false);
  }
  function restoreNavigation(target: ViewState) {
    setGuideStep(target.guideStep || "folder");
    const keepEditor =
      selected?.id === target.selectedId &&
      ["review", "lyrics"].includes(page) &&
      ["review", "lyrics"].includes(target.page);
    ++detailSequence.current;
    setRestoringDetail(false);
    setOpeningTrackId("");
    setError("");
    if (query !== target.query || filter !== target.filter || pageNumber !== target.pageNumber) {
      ++requestSequence.current;
      setTrackPage(null);
    }
    setPage(target.page);
    setSearch(target.query);
    setQuery(target.query);
    setFilter(target.filter);
    setPageNumber(target.pageNumber);
    setSelectedId(target.selectedId);
    saveCurrentView.restore(target);
    if (!keepEditor) {
      setSelected(null);
      setDirty(false);
      setPolicyDirty(false);
      setReviewDirty(false);
      setSettingsDirty(false);
      if (target.selectedId && ["review", "lyrics"].includes(target.page)) {
        setOpeningTrackId(target.selectedId);
        void loadLatestResult(
          detailSequence,
          () => api<Track>(`/tracks/${encodeURIComponent(target.selectedId)}`),
          (result) => setSelected(result),
          (problem) => {
            setSelectedId("");
            setError(messageFor(problem));
          },
          () => setOpeningTrackId(""),
        );
      }
    }
  }
  function recordCatalogStep(patch: Partial<ViewState>, group?: string) {
    const before = saveCurrentView.capture();
    const pending = detailLoading || restoringDetail;
    const currentId = pending && !selected ? "" : selectedId;
    // A filter/search action supersedes a pending card request. Its late reply
    // must not replace this newer action or overwrite its history snapshot.
    if (pending) {
      acceptDetailNavigation(detailSequence, () => true);
      setOpeningTrackId("");
      setRestoringDetail(false);
      setSelectedId(currentId);
    }
    navigationHistory.push({ ...before, ...patch, selectedId: currentId }, group, before);
  }
  function changeSearch(value: string) {
    recordCatalogStep({ query: value, pageNumber: 1, scroll: 0, queueScroll: 0 }, "search");
    setSearch(value);
    setPageNumber(1);
  }
  function changeFilter(value: string) {
    recordCatalogStep({
      filter: value,
      pageNumber: 1,
      scroll: 0,
      queueScroll: 0,
    });
    setFilter(value);
    setPageNumber(1);
  }
  function changePageNumber(value: number) {
    recordCatalogStep({ pageNumber: value, scroll: 0, queueScroll: 0 });
    setPageNumber(value);
  }
  function saveCurrentPlayback() {
    const value = currentPlayback.current;
    if (!authenticated.current || !value) return;
    const position =
      audioReady.current && audioRef.current
        ? audioRef.current.currentTime
        : playbackPosition.current;
    const saved = playbackSessionFor(value.track, position, value, value.cue);
    if (saved) {
      savePlaybackSession(saved);
      lastPlaybackWrite.current = Date.now();
    }
  }
  function rememberPlaybackPosition(seconds: number) {
    playbackPosition.current = seconds;
    setAudioTime(seconds);
    if (Date.now() - lastPlaybackWrite.current >= 1000) saveCurrentPlayback();
  }
  function forgetPlayback() {
    ++playbackRequests.current;
    ++detailSequence.current;
    savedPlayback.current = null;
    currentPlayback.current = null;
    clearPlaybackSession();
    audioRef.current?.pause();
    audioReady.current = false;
    setRestoringPlayback(false);
    setRestoringDetail(false);
    setOpeningTrackId("");
    setPlayback(null);
    setAudioSupported(false);
    setAudioTime(0);
  }
  useEffect(() => {
    if (!playback) return;
    playbackPosition.current = playback.initialPosition ?? playback.cue?.start_seconds ?? 0;
    saveCurrentPlayback();
  }, [playback]);
  useEffect(() => {
    const remember = () => saveCurrentPlayback();
    window.addEventListener("pagehide", remember);
    return () => window.removeEventListener("pagehide", remember);
  }, []);
  useEffect(() => {
    setNeighbors(null);
    if (!playback || playback.cue) return;
    let disposed = false;
    void api<Neighbors>(
      `/tracks/${encodeURIComponent(playback.track.id)}/neighbors?search=${encodeURIComponent(playback.search)}&filter=${encodeURIComponent(playback.filter)}`,
    )
      .then((value) => {
        if (!disposed) {
          setNeighbors(value);
          if (
            !playback.restored &&
            value.catalog_position &&
            playback.search === query &&
            playback.filter === filter &&
            selectedId === playback.track.id
          )
            setPageNumber(Math.ceil(value.catalog_position / 30));
        }
      })
      .catch((err) => {
        if (!disposed) setError(messageFor(err));
      });
    return () => {
      disposed = true;
    };
  }, [
    playback?.track.id,
    playback?.track.sha256,
    playback?.cue?.number,
    playback?.search,
    playback?.filter,
  ]);
  function selectPlayback(
    track: Track,
    autoPlay = false,
    cue?: CueTrack,
    context = { search: query, filter },
  ) {
    savedPlayback.current = null;
    setRestoringPlayback(false);
    audioReady.current = false;
    playbackPosition.current = cue?.start_seconds || 0;
    ++playbackRequests.current;
    setAudioSupported(false);
    setAudioTime(cue?.start_seconds || 0);
    setPlayback((previous) => ({
      track,
      cue,
      autoPlay,
      ...context,
      serial: (previous?.serial || 0) + 1,
    }));
  }
  const requestSequence = useRef(0);
  const catalogRead = useRef<AbortController | null>(null);
  const detailSequence = useRef(0);
  const statusSequence = useRef({ issued: 0, committed: 0 });
  const statusAvailable = useRef(true);
  const appEvents = useRef<ReturnType<typeof followAppEvents> | null>(null);
  const refreshSession = useCallback(async () => {
    try {
      const value = await api<Session>("/auth/session");
      if (!value.authenticated) {
        authenticated.current = false;
        ownerActivity.stop();
        forgetPlayback();
        resetNavigation();
      }
      setSession(value);
      updateSession(value);
      setSessionError("");
    } catch (err) {
      setSessionError(messageFor(err));
    }
  }, []);
  useEffect(() => {
    void refreshSession();
  }, [refreshSession]);
  useEffect(() => {
    if (!session?.authenticated || !restoringPlayback) return;
    const saved = savedPlayback.current;
    if (!saved) {
      setRestoringPlayback(false);
      return;
    }
    const current = ++playbackRequests.current;
    let disposed = false;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    const isCurrent = () =>
      !disposed && authenticated.current && current === playbackRequests.current;
    void restorePlaybackSession(
      saved,
      (id) =>
        api<Track>(`/tracks/${encodeURIComponent(id)}`, {
          signal: controller.signal,
        }),
      isCurrent,
    )
      .then((value) => {
        if (!isCurrent()) return;
        savedPlayback.current = null;
        if (value) {
          audioReady.current = false;
          setAudioSupported(false);
          playbackPosition.current = value.initialPosition;
          setAudioTime(value.initialPosition);
          setPlayback((previous) => ({
            ...value,
            restored: true,
            serial: (previous?.serial || 0) + 1,
          }));
        } else {
          clearPlaybackSession();
          setNotice("Сохраненный трек или композиция CUE изменились. Откройте аудио заново.");
        }
      })
      .catch((err) => {
        if (!isCurrent()) return;
        if (err instanceof ApiError && [404, 410].includes(err.status)) {
          savedPlayback.current = null;
          clearPlaybackSession();
        }
        setError(
          err instanceof DOMException && err.name === "AbortError"
            ? "Плеер не успел восстановиться. Проверьте соединение и откройте аудио заново."
            : messageFor(err),
        );
      })
      .finally(() => {
        window.clearTimeout(timeout);
        if (!disposed) setRestoringPlayback(false);
      });
    return () => {
      disposed = true;
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [session?.authenticated, restoringPlayback]);
  useEffect(() => {
    if (!session?.authenticated || !restoringDetail) return;
    let disposed = false;
    const current = ++detailSequence.current;
    setOpeningTrackId(initialView.selectedId);
    void api<Track>(`/tracks/${encodeURIComponent(initialView.selectedId)}`)
      .then((track) => {
        if (disposed || current !== detailSequence.current || !authenticated.current) return;
        setSelected(track);
      })
      .catch((err) => {
        if (!disposed && current === detailSequence.current && authenticated.current) {
          setSelectedId("");
          setError(messageFor(err));
        }
      })
      .finally(() => {
        if (!disposed && current === detailSequence.current && authenticated.current) {
          setRestoringDetail(false);
          setOpeningTrackId("");
        }
      });
    return () => {
      disposed = true;
    };
  }, [session?.authenticated, restoringDetail, initialView]);
  useEffect(() => {
    const expired = () => {
      authenticated.current = false;
      ownerActivity.stop();
      forgetPlayback();
      resetNavigation();
      updateSession({ authenticated: false });
      setSession({ authenticated: false });
      setSessionError("Сессия завершилась. Войдите снова.");
    };
    window.addEventListener("session-expired", expired);
    return () => window.removeEventListener("session-expired", expired);
  }, []);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem("phonoteka-theme", theme);
    } catch {
      /* Theme still works without storage. */
    }
  }, [theme]);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      if (search !== query) {
        setQuery(search);
        setPageNumber(1);
      }
    }, 300);
    return () => clearTimeout(timer);
  }, [search, query]);
  useEffect(() => {
    const beforeUnload = (event: BeforeUnloadEvent) =>
      pwaReloadGuard.beforeUnload(event, dirty || policyDirty || reviewDirty || settingsDirty);
    window.addEventListener("beforeunload", beforeUnload);
    return () => window.removeEventListener("beforeunload", beforeUnload);
  }, [dirty, policyDirty, reviewDirty, settingsDirty, pwaReloadGuard]);
  const loadTracks = useCallback(async () => {
    if (!session?.authenticated) return;
    catalogRead.current?.abort();
    const controller = new AbortController();
    catalogRead.current = controller;
    let timedOut = false;
    const timeout = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 25_000);
    setLoading(true);
    setCatalogError("");
    try {
      await loadLatestResult(
        requestSequence,
        () => api<TrackPage>(trackRequest, { signal: controller.signal }),
        (data) => setTrackPage({ key: trackRequest, data }),
        (err) =>
          setCatalogError(timedOut ? "Каталог не загрузился за 25 секунд." : messageFor(err)),
        () => setLoading(false),
      );
    } finally {
      window.clearTimeout(timeout);
      if (catalogRead.current === controller) catalogRead.current = null;
    }
  }, [session?.authenticated, trackRequest]);
  const loadStatus = useCallback(
    async (signal?: AbortSignal) => {
      if (!session?.authenticated) return;
      await loadOrderedResult(
        statusSequence.current,
        () =>
          Promise.allSettled([
            api<Summary>("/summary", { signal }),
            api<{ items: Job[] }>("/jobs?active_first=true&recoverable_first=true", { signal }),
          ]),
        (results) => {
          if (signal?.aborted || !authenticated.current) return;
          if (results[0].status === "fulfilled") setSummary(results[0].value);
          if (results[1].status === "fulfilled") {
            setJobs(results[1].value.items);
          }
          const failures = results.flatMap((result) =>
            result.status === "rejected" ? [messageFor(result.reason)] : [],
          );
          statusAvailable.current = failures.length === 0;
          setStatusError([...new Set(failures)].join(" "));
        },
        (err) => {
          if (!signal?.aborted && authenticated.current) {
            statusAvailable.current = false;
            setStatusError(messageFor(err));
          }
        },
      );
    },
    [session?.authenticated],
  );
  const refreshStatus = useCallback(() => {
    appEvents.current?.reconnect();
    return loadStatus();
  }, [loadStatus]);
  useEffect(() => {
    if (!session?.authenticated) return;
    statusAvailable.current = true;
    const observer = observeForeground(
      loadStatus,
      () => statusAvailable.current,
      document,
      window,
      undefined,
      false,
    );
    const stream = followAppEvents();
    appEvents.current = stream;
    return () => {
      stream.stop();
      observer.stop();
      if (appEvents.current === stream) appEvents.current = null;
    };
  }, [loadStatus, session?.authenticated]);
  const completedJobs = jobs
    .filter((job) => !activeStates.includes(job.state))
    .map((job) => `${job.id}:${job.state}`)
    .join(",");
  useEffect(() => {
    void loadTracks();
  }, [completedJobs, loadTracks]);
  const trackedDetailJob = jobs.find((job) => job.id === detailJob?.id);
  const detailJobFinished = !!trackedDetailJob && !activeStates.includes(trackedDetailJob.state);
  const detailWriteSucceeded =
    trackedDetailJob?.state === "succeeded" &&
    trackedDetailJob.completed === 1 &&
    trackedDetailJob.failed === 0;
  useEffect(() => {
    if (
      !detailJobFinished ||
      !detailJob ||
      !selected ||
      detailJob.trackId !== selected.id ||
      detailJob.revision !== selected.sha256 ||
      (page !== "review" && page !== "lyrics") ||
      !session?.authenticated ||
      detailLoading ||
      busy ||
      reviewMoving ||
      dirty ||
      sourceSelectionActive ||
      policyDirty ||
      reviewDirty
    )
      return;

    const { id, trackId, revision, writeKey } = detailJob;
    if (writeKey && !detailWriteSucceeded) {
      pendingReviewWrites.current.delete(writeKey);
      setNotice("");
      setError("Изменения не записаны полностью. Причина доступна в обработке.");
      setDetailJob((previous) => (previous?.id === id ? null : previous));
      return;
    }
    const controller = new AbortController();
    const detailRequest = detailSequence.current;
    void api<Track>(`/tracks/${encodeURIComponent(trackId)}`, {
      signal: controller.signal,
    })
      .then((track) => {
        if (
          !controller.signal.aborted &&
          authenticated.current &&
          detailRequest === detailSequence.current &&
          track.id === trackId &&
          (writeKey || track.sha256 === revision)
        ) {
          setSelected((previous) =>
            previous?.id === trackId && previous.sha256 === revision ? track : previous,
          );
          if (writeKey) {
            pendingReviewWrites.current.delete(writeKey);
            setWrittenTrack({ id: trackId, name: track.relative_path });
            setNotice("");
          }
        }
      })
      .catch(() => {
        if (writeKey && !controller.signal.aborted && detailRequest === detailSequence.current)
          setNotice("Запись завершилась. Обновите карточку, чтобы увидеть текущую версию файла.");
      })
      .finally(() => {
        if (!controller.signal.aborted)
          setDetailJob((previous) => (previous?.id === id ? null : previous));
      });
    return () => controller.abort();
  }, [
    detailJobFinished,
    detailWriteSucceeded,
    detailJob,
    selected?.id,
    selected?.sha256,
    page,
    session?.authenticated,
    detailLoading,
    busy,
    reviewMoving,
    dirty,
    sourceSelectionActive,
    policyDirty,
    reviewDirty,
  ]);
  const clearDirty = () =>
    !(dirty || policyDirty || reviewDirty || settingsDirty) ||
    window.confirm("Есть несохраненные изменения. Перейти и потерять этот черновик?");
  function navigate(next: Page, preserveScroll = false) {
    if (
      !acceptDetailNavigation(
        detailSequence,
        () =>
          next === page ||
          (["review", "lyrics"].includes(page) && ["review", "lyrics"].includes(next)) ||
          clearDirty(),
      )
    )
      return;
    const editor = next === "review" || next === "lyrics";
    const target: ViewState = {
      ...saveCurrentView.capture(),
      page: next,
      selectedId: editor ? selectedId : "",
      filter: next === "ready" ? "published" : page === "ready" ? "all" : filter,
      pageNumber: next === "ready" || page === "ready" ? 1 : pageNumber,
      scroll: next === page || preserveScroll ? window.scrollY : 0,
      queueScroll: 0,
    };
    navigationHistory.push(target);
    setOpeningTrackId("");
    setRestoringDetail(false);
    if (next !== "settings") setSettingsDirty(false);
    setPage(next);
    setFilter(target.filter);
    setPageNumber(target.pageNumber);
    setError("");
    if (!editor) {
      setDirty(false);
      setPolicyDirty(false);
      setReviewDirty(false);
      setSelected(null);
      setSelectedId("");
    }
    if (next !== page && !preserveScroll) saveCurrentView.restore(target);
  }
  function browseCollection(
    nextFilter: CollectionFilter | "published" | "review",
    nextPage: "library" | "review" | "ready" = "library",
  ) {
    if (!acceptDetailNavigation(detailSequence, clearDirty)) return;
    const target: ViewState = {
      ...saveCurrentView.capture(),
      page: nextPage,
      query: "",
      filter: nextFilter,
      pageNumber: 1,
      selectedId: "",
      scroll: 0,
      queueScroll: 0,
    };
    navigationHistory.push(target);
    restoreNavigation(target);
  }
  async function openTrack(
    track: Pick<Track, "id">,
    target: Page = "review",
    options: {
      autoPlay?: boolean;
      context?: { search: string; filter: string };
      catalogPage?: number;
      confirmed?: boolean;
      preservePlayback?: boolean;
    } = {},
  ) {
    if (!options.confirmed && !clearDirty()) return false;
    navigationHistory.endGroup();
    setRestoringDetail(false);
    setOpeningTrackId(track.id);
    setError("");
    return loadLatestResult(
      detailSequence,
      () => api<Track>(`/tracks/${encodeURIComponent(track.id)}`),
      (result) => {
        const before = saveCurrentView.capture();
        const next = {
          ...before,
          page: target,
          selectedId: result.id,
          query: options.context?.search ?? before.query,
          filter: options.context?.filter ?? before.filter,
          pageNumber: options.catalogPage ?? before.pageNumber,
          scroll: 0,
          queueScroll: 0,
        };
        navigationHistory.push(next, undefined, before);
        if (navigationKey(before) !== navigationKey(next)) saveCurrentView.restore(next);
        if (options.context) {
          setSearch(options.context.search);
          setQuery(options.context.search);
          setFilter(options.context.filter);
        }
        if (options.catalogPage) setPageNumber(options.catalogPage);
        setPage(target);
        setSelectedId(result.id);
        setSelected(result);
        setDirty(false);
        setPolicyDirty(false);
        setReviewDirty(false);
        setSettingsDirty(false);
        if (
          options.autoPlay &&
          !options.preservePlayback &&
          result.format !== "cue" &&
          !result.input_error &&
          result.status !== "missing"
        ) {
          const context =
            options.context ??
            (tracks?.items.some((item) => item.id === result.id)
              ? { search: query, filter }
              : { search: "", filter: "all" });
          selectPlayback(result, !!options.autoPlay, undefined, context);
        }
      },
      (err) => setError(messageFor(err)),
      () => setOpeningTrackId(""),
    );
  }
  async function movePlayback(direction: -1 | 1, continuePlaying: boolean) {
    if (!playback || navigationLock.current) return;
    if (playback.cue) {
      const items = playback.track.cue!.tracks.filter((item) => item.available);
      const index = items.findIndex((item) => item.number === playback.cue!.number);
      const item = items[index + direction];
      if (item)
        selectPlayback(playback.track, continuePlaying, item, {
          search: playback.search,
          filter: playback.filter,
        });
      return;
    }
    const id = direction === -1 ? neighbors?.previous_id : neighbors?.next_id;
    if (!id) return;
    navigationLock.current = true;
    setPlayerNavigating(true);
    const request = ++playbackRequests.current;
    try {
      const track = await api<Track>(`/tracks/${encodeURIComponent(id)}`);
      if (authenticated.current && request === playbackRequests.current)
        selectPlayback(track, continuePlaying, undefined, {
          search: playback.search,
          filter: playback.filter,
        });
    } catch (problem) {
      if (authenticated.current && request === playbackRequests.current)
        setError(messageFor(problem));
    } finally {
      navigationLock.current = false;
      setPlayerNavigating(false);
    }
  }
  async function advanceReview(track: Track, apply = false, coverOnly = false) {
    if (reviewLock.current || busy || loading || resultsUpdating || !tracks || !clearDirty())
      return;
    reviewLock.current = true;
    setReviewMoveAction(apply ? "write" : "skip");
    setError("");
    const generation = detailSequence.current;
    let appliedKey: string | null = null;
    try {
      // Review includes CUE and files with errors; the player's neighbor endpoint
      // intentionally excludes these and must not silently skip them here.
      let nextId = nextReviewId(
        tracks.items.map((item) => item.id),
        track.id,
      );
      let nextPage = pageNumber;
      if (
        !nextId &&
        tracks.items.some((item) => item.id === track.id) &&
        pageNumber * tracks.page_size < tracks.total
      ) {
        nextPage++;
        const nextTracks = await api<TrackPage>(
          `/tracks?search=${encodeURIComponent(query)}&filter=${encodeURIComponent(filter)}&page=${nextPage}&page_size=30`,
        );
        nextId = nextTracks.items[0]?.id || null;
      }
      if (!authenticated.current || generation !== detailSequence.current) return;
      if (apply) {
        const key = `${track.id}:${track.proposal?.id}`;
        const pending = pendingReviewWrites.current.get(key);
        if (pending && pending.coverOnly !== coverOnly) {
          setNotice("Эта версия уже записывается. Проверьте результат первоначального действия.");
          return;
        }
        const job =
          pending?.job ||
          (await submitJob("apply", [track.id], {
            proposal_id: track.proposal?.id,
            ...(coverOnly ? { cover_only: true } : {}),
          }));
        if (!job) return;
        if (pending) {
          nextId = pending.nextId;
          nextPage = pending.nextPage;
        } else
          pendingReviewWrites.current.set(key, {
            job,
            nextId,
            nextPage,
            coverOnly,
          });
        setDetailJob({
          id: job.id,
          trackId: track.id,
          revision: track.sha256,
          writeKey: key,
        });
        setNotice("");
        const result = await awaitReviewWrite(
          job,
          (id) => api<Job>(`/jobs/${encodeURIComponent(id)}`),
          () => authenticated.current && generation === detailSequence.current,
        );
        if (result === "abandoned") return;
        if (result === "pending") {
          setNotice(
            coverOnly
              ? "Запись обложки продолжается. Карточка обновится после завершения."
              : "Запись продолжается. Карточка обновится после завершения. Ход задачи доступен в обработке.",
          );
          return;
        }
        if (result === "failed") {
          pendingReviewWrites.current.delete(key);
          setDetailJob((previous) => (previous?.id === job.id ? null : previous));
          setNotice("");
          setError(
            "Изменения не записаны полностью. Карточка сохранена; причина доступна в обработке.",
          );
          return;
        }
        appliedKey = key;
        setWrittenTrack({ id: track.id, name: track.relative_path });
        if (coverOnly) {
          const fresh = await api<Track>(`/tracks/${encodeURIComponent(track.id)}`);
          if (!authenticated.current || generation !== detailSequence.current) return;
          setSelected(fresh);
          pendingReviewWrites.current.delete(key);
          setNotice(
            fresh.proposal?.input_sha256 === fresh.sha256 && fresh.proposal.lrc
              ? "Обложка записана. Черновик текста сохранён для отдельной проверки."
              : "Обложка записана. Предыдущий черновик относится к прежней версии файла.",
          );
          void loadTracks();
          return;
        }
        if (nextId && nextPage !== pageNumber) {
          // Applying the last item of a filtered page can move the next item
          // onto that page. Keep the editor and the visible queue together.
          const currentPage = await api<TrackPage>(
            `/tracks?search=${encodeURIComponent(query)}&filter=${encodeURIComponent(filter)}&page=${pageNumber}&page_size=30`,
          );
          if (currentPage.items.some((item) => item.id === nextId)) nextPage = pageNumber;
        }
        setNotice(
          "Изменения записаны. Предыдущая версия доступна в истории; готовая коллекция сохраняется отдельно.",
        );
      }
      if (!authenticated.current || generation !== detailSequence.current) return;
      if (nextId) {
        const opened = await openTrack({ id: nextId }, "review", {
          catalogPage: nextPage,
          confirmed: true,
          preservePlayback: true,
        });
        if (opened && appliedKey) pendingReviewWrites.current.delete(appliedKey);
      } else {
        if (appliedKey) pendingReviewWrites.current.delete(appliedKey);
        navigate("library");
        setNotice(
          apply
            ? "Последняя запись списка сохранена. Результаты доступны в обработке."
            : "Вы дошли до конца этого списка. Пропущенные записи остаются в коллекции.",
        );
      }
    } catch (problem) {
      if (authenticated.current) setError(messageFor(problem));
    } finally {
      reviewLock.current = false;
      setReviewMoveAction(null);
    }
  }
  async function submitJob(kind: string, ids: string[] = [], params: Record<string, unknown> = {}) {
    setBusy(true);
    setError("");
    try {
      const job = await api<Job>("/jobs", {
        method: "POST",
        headers: { "Idempotency-Key": requestId() },
        body: JSON.stringify({ kind, track_ids: ids, params }),
      });
      setNotice(
        kind === "export_ready" ? "" : `${jobNames[kind] || kind}: задача добавлена в очередь.`,
      );
      await loadStatus();
      return job;
    } catch (err) {
      setError(messageFor(err));
      return null;
    } finally {
      setBusy(false);
    }
  }
  async function logout(all = false) {
    if (!acceptDetailNavigation(detailSequence, clearDirty)) return;
    ownerActivity.stop();
    setOpeningTrackId("");
    setRestoringDetail(false);
    try {
      await api(all ? "/auth/logout-all" : "/auth/logout", { method: "POST" });
      authenticated.current = false;
      forgetPlayback();
      resetNavigation();
      setSession({ authenticated: false });
      updateSession({ authenticated: false });
      setSelected(null);
      setTrackPage(null);
      setSummary(null);
      setDirty(false);
      setPolicyDirty(false);
      setReviewDirty(false);
      setSettingsDirty(false);
    } catch (err) {
      if (authenticated.current) ownerActivity.resume();
      setError(messageFor(err));
    }
  }
  if (!session)
    return (
      <>
        <PwaStatus showInstall={false} />
        <main className="loading-page">
          <div className="brand">
            <AudioLines />
            Фонотека
          </div>
          {sessionError ? (
            <ErrorBox message={sessionError} retry={() => void refreshSession()} />
          ) : (
            <Spinner label="Подключаемся к фонотеке" />
          )}
        </main>
      </>
    );
  if (!session.authenticated)
    return (
      <>
        <PwaStatus />
        <Login onLogin={refreshSession} initialError={sessionError} />
      </>
    );
  const activeJobs = jobs.filter((job) => activeStates.includes(job.state));
  const isEditor = page === "review" || page === "lyrics";
  const cueItems = playback?.cue ? playback.track.cue!.tracks.filter((item) => item.available) : [];
  const cueIndex = cueItems.findIndex((item) => item.number === playback?.cue?.number);
  const previousAvailable = playback?.cue ? cueIndex > 0 : !!neighbors?.previous_id;
  const nextAvailable = playback?.cue
    ? cueIndex >= 0 && cueIndex < cueItems.length - 1
    : !!neighbors?.next_id;
  const sectionTitle =
    page === "review"
      ? "Проверка записи"
      : page === "lyrics"
        ? "Текст записи"
        : page === "settings"
          ? "Настройки"
          : page === "guide"
            ? "Мастер настройки"
            : page === "help"
              ? "Справка"
              : navigation.find((item) => item.id === page)?.title || "Фонотека";
  const headings: Record<Page, [string, string]> = {
    guide: [
      "От папки к готовой музыке",
      "Понятный маршрут, без автоматической записи сомнительных данных.",
    ],
    help: ["Все по шагам", "Ответы на основные вопросы и быстрый путь к результату."],
    reports: ["Моя музыка", "Что готово, что требует решения и что делать дальше."],
    library: ["Все, что звучит", "Ваша коллекция, по одному треку за раз."],
    review: ["Внимание к деталям", "Проверьте изменения перед записью в файл."],
    lyrics: ["Слова в нужный момент", "Построчная синхронизация с полным аудиофайлом."],
    jobs: ["Обработка", "Текущие действия, оставшееся время и результаты."],
    ready: ["Готовые файлы", "Сохраненные версии и перенос музыки на устройство."],
    settings: ["Под вашим контролем", "Подключения, обработка и параметры приложения."],
  };
  const matchingLabels = tracksWithMatchingLabels(tracks?.items ?? []);
  return (
    <AppBackContext.Provider value={navigationHistory.layers}>
      <div
        className={`app-shell ${playback ? "has-player" : ""} ${isEditor && selected ? "review-mode" : ""}`}
        inert={pwaActivating || undefined}
        aria-busy={pwaActivating || undefined}
      >
        <a className="skip-link" href="#main-content">
          Перейти к содержимому
        </a>
        <aside className="sidebar">
          <a
            className="brand"
            href="#"
            onClick={(event) => {
              event.preventDefault();
              navigate("reports");
            }}
          >
            <span className="brand-mark">
              <AudioLines size={25} />
            </span>
            <span>Фонотека</span>
          </a>
          <span className="sidebar-label">МОЯ БИБЛИОТЕКА</span>
          <nav aria-label="Основная навигация">
            {navigation.map((item) => (
              <button
                key={item.id}
                aria-label={item.title}
                onClick={() => navigate(item.id)}
                aria-current={
                  page === item.id || (isEditor && item.id === "library") ? "page" : undefined
                }
              >
                <item.icon size={21} />
                <span>{item.title}</span>
                {item.id === "jobs" && activeJobs.length > 0 && (
                  <span className="nav-count">{activeJobs.length}</span>
                )}
              </button>
            ))}
            <button
              className="mobile-settings-nav"
              aria-label="Настройки"
              aria-current={page === "settings" ? "page" : undefined}
              onClick={() => navigate("settings")}
            >
              <Settings2 size={21} />
              <span>Настройки</span>
            </button>
          </nav>
          <div className="sidebar-bottom">
            <nav className="sidebar-utilities" aria-label="Дополнительная навигация">
              <button
                aria-label="Настройки"
                aria-current={page === "settings" ? "page" : undefined}
                onClick={() => navigate("settings")}
              >
                <Settings2 size={21} />
                <span>Настройки</span>
              </button>
            </nav>
            {session.auth_enabled !== false ? (
              <div className="sidebar-account">
                <div className="avatar">{(session.username || "В")[0].toUpperCase()}</div>
                <div>
                  <strong>
                    {session.username && session.username.toLowerCase() !== "owner"
                      ? session.username
                      : "Аккаунт"}
                  </strong>
                </div>
                <button
                  className="icon-button"
                  aria-label="Выйти"
                  title="Выйти"
                  onClick={() => void logout()}
                >
                  <LogOut size={18} />
                </button>
              </div>
            ) : (
              <p className="muted small">Вход отключен</p>
            )}
          </div>
        </aside>
        <div className="main-shell">
          <header className="topbar">
            <div className="topbar-leading">
              <button
                className="icon-button app-back"
                data-app-back
                aria-label="Назад в приложении"
                title="На шаг назад"
                disabled={!navigationHistory.canBack}
                onClick={navigationHistory.back}
              >
                <ArrowLeft size={21} />
              </button>
              <span className="breadcrumb">
                <span className="breadcrumb-home">Моя фонотека</span>
                <span className="breadcrumb-divider" aria-hidden="true">
                  /
                </span>
                {sectionTitle}
              </span>
            </div>
            <div className="topbar-actions">
              <button
                className="icon-button"
                aria-label="Открыть справку"
                title="Справка и мастер настройки"
                onClick={() => navigate("help")}
              >
                <CircleHelp size={21} />
              </button>
              <Badge>{summary?.version || "Alpha"}</Badge>
              <button
                className="icon-button"
                title="Сменить тему"
                aria-label="Сменить светлую или темную тему"
                onClick={() =>
                  setTheme(
                    theme === "dark"
                      ? "light"
                      : theme === "light"
                        ? "dark"
                        : matchMedia("(prefers-color-scheme: dark)").matches
                          ? "light"
                          : "dark",
                  )
                }
              >
                {theme === "dark" ? <Sun size={20} /> : <Moon size={20} />}
              </button>
            </div>
          </header>
          <PwaStatus
            beforeUpdate={clearDirty}
            onBeforeActivate={() => {
              saveCurrentView.freezeForReload();
              setPwaActivating(true);
            }}
            onActivationFailed={() => {
              pwaReloadGuard.reset();
              setPwaActivating(false);
              saveCurrentView.releaseReload();
            }}
            onBeforeReload={() =>
              pwaReloadGuard.prepareReload(() => {
                saveCurrentPlayback();
                saveCurrentView();
              })
            }
          />
          <main id="main-content" tabIndex={-1}>
            <div className="page-heading">
              <div>
                <div className="eyebrow">
                  {page === "library" ? "МУЗЫКА, КОТОРУЮ ВЫ СОБРАЛИ" : sectionTitle.toUpperCase()}
                </div>
                <h1>{headings[page][0]}</h1>
                <p>{headings[page][1]}</p>
              </div>
              {page === "library" && (
                <button
                  className="button primary"
                  onClick={() => void submitJob("scan")}
                  disabled={busy || activeJobs.some((job) => job.kind === "scan")}
                >
                  <FolderSearch size={19} />
                  {activeJobs.some((job) => job.kind === "scan")
                    ? "Сканирование идет"
                    : "Сканировать изменения"}
                </button>
              )}
            </div>
            {error && (
              <ErrorBox
                message={error}
                retry={() => {
                  setError("");
                  void loadTracks();
                  void loadStatus();
                }}
              />
            )}
            {statusError && (
              <ErrorBox
                message={`Статус не обновлён: ${statusError}`}
                retry={() => void refreshStatus()}
              />
            )}
            {notice && (
              <div className="notice success" role="status">
                <Check size={20} />
                <span>{notice}</span>
                <button
                  className="icon-button"
                  aria-label="Закрыть сообщение"
                  onClick={() => setNotice("")}
                >
                  <X size={17} />
                </button>
              </div>
            )}
            {writtenTrack && (
              <div className="notice info">
                <div>
                  <strong>Рабочий файл записан</strong>
                  <p>{writtenTrack.name}</p>
                  <button
                    className="button secondary"
                    onClick={() => void fixTrack(writtenTrack.id)}
                  >
                    Проверить и добавить в готовую коллекцию
                  </button>
                </div>
                <button
                  className="icon-button"
                  aria-label="Скрыть переход к записанному файлу"
                  onClick={() => setWrittenTrack(null)}
                >
                  <X size={16} />
                </button>
              </div>
            )}
            {summary?.read_only && (
              <div className="notice warning">
                <LockKeyhole size={20} />
                <span>
                  Хранилище открыто для чтения. Запись и публикация недоступны. Причина и режим
                  показаны в настройках.
                </span>
              </div>
            )}
            {page === "guide" && (
              <GettingStarted
                step={guideStep}
                onStep={(next) => {
                  if (next === guideStep) return;
                  const before = saveCurrentView.capture();
                  const target = { ...before, guideStep: next };
                  navigationHistory.push(target, undefined, before);
                  saveCurrentView.restore(target);
                  setGuideStep(next);
                }}
                onBack={navigationHistory.back}
                canBack={navigationHistory.canBack}
                summary={summary}
                jobs={jobs}
                busy={busy}
                onNavigate={(next) =>
                  next === "review"
                    ? browseCollection("review")
                    : next === "ready"
                      ? browseCollection("published", "ready")
                      : navigate(next)
                }
                onReviewPreparation={() => browseCollection("preparation", "review")}
                onStart={submitJob}
              />
            )}
            {page === "help" && <HelpPage onNavigate={navigate} />}
            {page === "library" && (
              <>
                <details className="workflow-library-tools">
                  <summary>Действия с коллекцией</summary>
                  {retryScope !== "pending" && (
                    <p className="muted small">
                      В задание войдут записи выбранной категории, для которых этап ещё не завершён.
                      Текстовый поиск сужает только список. Результаты требуют проверки.
                    </p>
                  )}
                  <div className="button-row">
                    <button
                      className="button secondary"
                      disabled={busy || activeJobs.some((job) => job.kind === "scan")}
                      onClick={() => void submitJob("scan", [], { scan_mode: "full" })}
                    >
                      Полное сканирование
                    </button>
                    <button className="button secondary" onClick={() => navigate("guide")}>
                      Подключение папки и поиск данных
                      <ArrowRight size={18} />
                    </button>
                    <button
                      className="button subtle"
                      disabled={
                        busy ||
                        !summary?.capabilities.metadata_search ||
                        activeJobs.some((job) => job.kind === "analyze")
                      }
                      onClick={() => void submitJob("analyze", [], { scope: retryScope })}
                    >
                      {retryScope === "pending"
                        ? "Повторить незавершенный поиск"
                        : "Повторить поиск по выбранной категории"}
                    </button>
                    <button
                      className="button subtle"
                      disabled={
                        busy ||
                        !summary?.capabilities.recognition ||
                        activeJobs.some((job) => job.kind === "recognize")
                      }
                      onClick={() => void submitJob("recognize", [], { scope: retryScope })}
                    >
                      {retryScope === "pending"
                        ? "Продолжить распознавание"
                        : "Продолжить распознавание в выбранной категории"}
                    </button>
                  </div>
                  <p className="muted small">
                    По умолчанию читаются новые, изменившиеся и ещё не проверенные файлы. Полное
                    сканирование повторно читает всю коллекцию и заново сверяет SHA-256.
                  </p>
                  <details>
                    <summary>Повторить поиск во всей коллекции</summary>
                    <p className="muted small">
                      Новые запросы ко всем записям. Результаты сохраняются как предложения.
                    </p>
                    <div className="button-row">
                      <button
                        className="button secondary"
                        disabled={
                          busy ||
                          !summary?.capabilities.metadata_search ||
                          activeJobs.some((job) => job.kind === "analyze")
                        }
                        onClick={() => void submitJob("analyze", [], { scope: "all" })}
                      >
                        Найти данные для всей коллекции
                      </button>
                      <button
                        className="button secondary"
                        disabled={
                          busy ||
                          !summary?.capabilities.recognition ||
                          activeJobs.some((job) => job.kind === "recognize")
                        }
                        onClick={() => void submitJob("recognize", [], { scope: "all" })}
                      >
                        Распознать всю коллекцию
                      </button>
                    </div>
                  </details>
                </details>
                <div className="workflow-chips" aria-label="Быстрый выбор записей">
                  {[
                    ["all", "Все записи"],
                    ["review", "Нужно проверить"],
                    ["missing_art", "Все без обложки"],
                    ["no_match", "Поиск без совпадений"],
                    ["preparation", "Последняя подготовленная папка"],
                    ["missing_lyrics", "Все без текста"],
                    ["music_gaps", "Пробелы в музыке"],
                    ["audit_errors", "Ошибки"],
                  ].map(([key, label]) => (
                    <button
                      key={key}
                      aria-pressed={filter === key}
                      onClick={() => changeFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                {filter.startsWith("review") && (
                  <ReviewQueuePanel
                    filter={filter}
                    refreshKey={activeJobs.map((job) => `${job.id}:${job.state}`).join("|")}
                    onFilter={changeFilter}
                    onRefresh={() => {
                      void loadTracks();
                      void loadStatus();
                    }}
                    onOpen={(id) => {
                      void openTrack({ id }, "review");
                    }}
                    onJobs={() => navigate("jobs")}
                  />
                )}
                <section className="panel collection-panel">
                  <div className="panel-heading">
                    <div>
                      <h2>Ваша музыка</h2>
                      <span className="muted small">
                        Теги, обложки и тексты вашей коллекции
                        {summary?.cue_sheets
                          ? ` · CUE: ${summary.cue_sheets} альбомов, ${summary.cue_tracks} композиций`
                          : ""}
                      </span>
                    </div>
                    <button
                      className="icon-button"
                      aria-label="Обновить коллекцию"
                      onClick={() => {
                        void loadTracks();
                        void loadStatus();
                      }}
                    >
                      <RefreshCw size={18} />
                    </button>
                  </div>
                  <TrackFilters
                    search={search}
                    onSearch={changeSearch}
                    filter={filter}
                    onFilter={changeFilter}
                  />
                  {catalogError && (
                    <ErrorBox message={catalogError} retry={() => void loadTracks()} />
                  )}
                  <TrackList
                    tracks={tracks}
                    matchingLabels={matchingLabels}
                    loading={loading || search !== query}
                    selectionDisabled={resultsUpdating}
                    selectedId={selectedId}
                    openingTrackId={openingTrackId}
                    filter={filter}
                    onSelect={(track) => void openTrack(track)}
                  />
                  <Pagination
                    tracks={tracks}
                    page={pageNumber}
                    onPage={changePageNumber}
                    loading={loading}
                  />
                </section>
                <div className="quiet-note">
                  <ShieldCheck size={17} />
                  Изменения сначала сохраняются как предложение. Запись в файл запускается отдельным
                  действием.
                </div>
              </>
            )}
            {isEditor && (
              <div className={`editor-layout ${selected ? "has-selection" : ""}`}>
                <section className="panel track-queue">
                  <div className="panel-heading">
                    <h2>Треки</h2>
                    <span className="muted small">{countOf(tracks?.total)}</span>
                  </div>
                  <TrackFilters
                    compact
                    search={search}
                    onSearch={changeSearch}
                    filter={filter}
                    onFilter={changeFilter}
                  />
                  {catalogError && (
                    <ErrorBox message={catalogError} retry={() => void loadTracks()} />
                  )}
                  <div className="queue-tracks" aria-busy={loading || search !== query}>
                    {tracks?.items.map((track) => (
                      <button
                        key={track.id}
                        className={`queue-track ${selectedId === track.id ? "selected" : ""}`}
                        disabled={resultsUpdating}
                        aria-busy={openingTrackId === track.id || undefined}
                        onClick={() => void openTrack(track, page)}
                      >
                        <Cover track={track} />
                        <span>
                          <strong>{titleOf(track)}</strong>
                          <small>{artistOf(track)}</small>
                          {matchingLabels.has(track.id) && (
                            <small className="track-path-hint">{track.relative_path}</small>
                          )}
                          <span className="queue-meta">
                            {track.format.toUpperCase()}
                            {recordingLabel(track) && ` · ${recordingLabel(track)}`}
                            {(
                              track.review
                                ? track.review.proposal_state === "pending"
                                : track.proposal?.input_sha256 === track.sha256
                            )
                              ? " · Предложение"
                              : ""}
                            {track.review?.category && ` · ${reviewLabels[track.review.category]}`}
                          </span>
                          {openingTrackId === track.id && <small>Открываем карточку…</small>}
                        </span>
                        {(track.review
                          ? track.review.proposal_state === "pending"
                          : track.proposal?.input_sha256 === track.sha256) && (
                          <span className="proposal-dot" aria-label="Есть предложение" />
                        )}
                      </button>
                    ))}
                    {(loading || search !== query) && <Spinner />}
                    {!loading && !resultsUpdating && tracks?.items.length === 0 && (
                      <div className="empty compact">
                        <Search size={25} />
                        <p>Треков не найдено</p>
                      </div>
                    )}
                  </div>
                  <Pagination
                    compact
                    tracks={tracks}
                    page={pageNumber}
                    onPage={changePageNumber}
                    loading={loading}
                  />
                </section>
                <section className="editor-content" inert={detailLoading || undefined}>
                  {selected?.cue_sheets?.length ? (
                    <div className="notice info cue-links">
                      <Disc3 size={20} />
                      <div>
                        {selected.cue_album_image && (
                          <p>
                            Это альбомный образ. Изменение и публикация файла заблокированы, чтобы
                            сохранить все композиции.
                          </p>
                        )}
                        {selected.cue_sheets.map((sheet) => (
                          <button
                            className="button subtle"
                            key={sheet.id}
                            onClick={() => {
                              void openTrack({ id: sheet.id }, page);
                            }}
                          >
                            Открыть CUE: {sheet.title} ({sheet.track_count})
                          </button>
                        ))}
                      </div>
                    </div>
                  ) : null}
                  {detailLoading && !selected ? (
                    <div className="panel empty">
                      <Spinner label="Открываем карточку" />
                    </div>
                  ) : selected ? (
                    selected.format === "cue" ? (
                      <CueView
                        selectedNumber={
                          playback?.track.id === selected.id ? playback.cue?.number : undefined
                        }
                        onPlay={(item) => selectPlayback(selected, true, item)}
                        enabled={!!summary?.capabilities.cue_export}
                        busy={busy}
                        onExtract={() => void submitJob("extract_cue", [selected.id])}
                        key={`${selected.id}:${selected.sha256}:${selected.revision}`}
                        track={selected}
                        onBack={navigationHistory.back}
                        onRefresh={() => {
                          void openTrack(selected, page);
                        }}
                      />
                    ) : (
                      <>
                        <TrackEditor
                          onPlay={() => selectPlayback(selected, true)}
                          onSkip={() => void advanceReview(selected)}
                          onApplyNext={() => advanceReview(selected, true)}
                          onApplyCover={() => advanceReview(selected, true, true)}
                          moveAction={reviewMoveAction}
                          editingBlocked={policyDirty || reviewDirty}
                          audioRef={audioRef}
                          audioTime={audioTime}
                          audioSupported={
                            audioSupported && playback?.track.id === selected.id && !playback.cue
                          }
                          key={`${selected.id}:${selected.proposal?.id || ""}:${selected.sha256}:${selected.lyrics_document?.version || 0}`}
                          track={selected}
                          page={page}
                          summary={summary}
                          busy={busy}
                          onDirty={setDirty}
                          onTab={navigate}
                          onBack={navigationHistory.back}
                          onRefresh={() => {
                            void openTrack(selected, page);
                          }}
                          onClassified={(track) => {
                            setSelected((current) => (current?.id === track.id ? track : current));
                            setDirty(false);
                            void loadTracks();
                          }}
                          onSave={async (body) => {
                            await api(`/tracks/${encodeURIComponent(selected.id)}/proposal`, {
                              method: "POST",
                              headers: { "If-Match": `"${selected.sha256}"` },
                              body: JSON.stringify(body),
                            });
                            setDirty(false);
                            const result = await api<Track>(
                              `/tracks/${encodeURIComponent(selected.id)}`,
                            );
                            setSelected(result);
                            setNotice(
                              `Предложение сохранено для «${result.relative_path}». Файл пока не изменён.`,
                            );
                            void loadTracks();
                          }}
                          onJob={async (kind, params) => {
                            const job = await submitJob(kind, [selected.id], params);
                            if (job) {
                              if (detailAnalysisKinds.has(kind)) {
                                setDetailJob({
                                  id: job.id,
                                  trackId: selected.id,
                                  revision: selected.sha256,
                                });
                              }
                              setNotice(
                                `${jobNames[kind]}: задача принята. Результат появится в разделе «Обработка».`,
                              );
                            }
                          }}
                          onSourceSelectionActive={setSourceSelectionActive}
                        />
                        <details className="panel policy-details">
                          <summary>Закрепленные поля и источники</summary>
                          <TrackPolicyPanel
                            key={selected.id + selected.sha256}
                            track={selected}
                            disabled={busy || dirty || reviewDirty}
                            onDirtyChange={setPolicyDirty}
                            onChanged={() => {
                              void loadTracks();
                            }}
                          />
                        </details>
                        <details className="panel policy-details" ref={qualityElement}>
                          <summary>Проверить профиль и добавить в готовую коллекцию</summary>
                          <button
                            className="button secondary"
                            disabled={busy || dirty || reviewDirty || !summary?.capabilities.audit}
                            onClick={() => void submitJob("audit", [selected.id])}
                          >
                            Проверить декодирование аудио
                          </button>
                          <LyricsReviewPanel
                            key={selected.id + selected.sha256}
                            track={selected}
                            disabled={busy || dirty || policyDirty}
                            onDirtyChange={setReviewDirty}
                            onSeek={
                              audioSupported && playback?.track.id === selected.id && !playback.cue
                                ? (seconds) => {
                                    if (audioRef.current) audioRef.current.currentTime = seconds;
                                  }
                                : undefined
                            }
                            onChanged={() => {
                              setReviewVersion((n) => n + 1);
                              void loadTracks();
                            }}
                          />
                          <PublicationPanel
                            key={`${selected.id}:${selected.sha256}`}
                            jobs={jobs}
                            trackId={selected.id}
                            revision={publicationRevision}
                            onFix={(id, reason) => void fixTrack(id, reason)}
                            disabled={
                              busy ||
                              dirty ||
                              policyDirty ||
                              reviewDirty ||
                              settingsDirty ||
                              !summary?.capabilities.publish
                            }
                            onJobQueued={() => {
                              void loadStatus();
                            }}
                          />
                          <SidecarPublicationPanel
                            ids={[selected.id]}
                            disabled={
                              busy ||
                              dirty ||
                              policyDirty ||
                              reviewDirty ||
                              !summary?.capabilities.publish
                            }
                            onQueued={() => {
                              void loadStatus();
                            }}
                          />
                        </details>
                      </>
                    )
                  ) : (
                    <div className="panel empty editor-empty">
                      <div className="icon-surface">
                        <SlidersHorizontal size={30} />
                      </div>
                      <h2>Выберите трек</h2>
                      <p>
                        Откройте карточку слева, чтобы проверить теги,
                        <br />
                        обложку и синхронизированный текст.
                      </p>
                    </div>
                  )}
                </section>
              </div>
            )}
            {page === "jobs" && (
              <JobsView
                onOpenTrack={(id) =>
                  void openTrack({ id }, "review", {
                    context: { search: "", filter: "all" },
                  })
                }
                jobs={jobs}
                refresh={refreshStatus}
                onCancel={async (id) => {
                  await api(`/jobs/${encodeURIComponent(id)}/cancel`, {
                    method: "POST",
                  });
                  setNotice(
                    "Запрошена отмена. Текущая запись файла завершится безопасно. Уже завершенные изменения сохранятся.",
                  );
                }}
              />
            )}
            {page === "ready" && (
              <>
                <DeliveryPanel
                  busy={busy}
                  revision={publicationRevision}
                  onPlan={showPlan}
                  onExport={(layout) => submitJob("export_ready", [], { layout })}
                />
                <details className="panel policy-details">
                  <summary>Обложки и тексты рядом с аудио текущей страницы</summary>
                  <SidecarPublicationPanel
                    ids={tracks?.items.map((track) => track.id) || []}
                    disabled={busy || !summary?.capabilities.publish}
                    onQueued={() => {
                      void loadStatus();
                    }}
                  />
                </details>
                <details ref={planElement} className="panel policy-details">
                  <summary>План сохранения и история версий</summary>
                  <PublicationPanel
                    jobs={jobs}
                    revision={publicationRevision}
                    onFix={(id, reason) => void fixTrack(id, reason)}
                    disabled={busy || !summary?.capabilities.publish}
                    onJobQueued={() => {
                      void loadStatus();
                    }}
                  />
                </details>
                <div className="notice info">
                  <FolderCheck size={21} />
                  <span>
                    Здесь показаны опубликованные версии. Передача на телефон и проверка в Poweramp
                    выполняются отдельно.
                  </span>
                </div>
                <section className="panel collection-panel">
                  <div className="panel-heading">
                    <h2>Текущие версии в готовой коллекции</h2>
                    <Badge>{countOf(tracks?.total)}</Badge>
                  </div>
                  <PublishedTrackSearch
                    search={search}
                    onSearch={changeSearch}
                    onPage={setPageNumber}
                  />
                  {catalogError && (
                    <ErrorBox message={catalogError} retry={() => void loadTracks()} />
                  )}
                  <TrackList
                    tracks={tracks}
                    matchingLabels={matchingLabels}
                    loading={loading || search !== query}
                    selectionDisabled={resultsUpdating}
                    selectedId=""
                    openingTrackId={openingTrackId}
                    onSelect={(track) => void openTrack(track)}
                    emptyTitle={
                      search.trim() ? "По запросу ничего не найдено" : "Готовых файлов пока нет"
                    }
                    emptyDescription={
                      tracks?.total
                        ? "Перейдите на предыдущую страницу."
                        : search.trim()
                          ? "Измените или очистите поисковый запрос."
                          : "Откройте план сохранения выше. Выберите принятые записи или перейдите к исправлению причин блокировки."
                    }
                  />
                  <Pagination
                    tracks={tracks}
                    page={pageNumber}
                    onPage={changePageNumber}
                    loading={loading}
                  />
                </section>
              </>
            )}
            {page === "reports" && (
              <>
                <WorkflowOverview
                  canRecognize={summary?.capabilities.recognition}
                  canAnalyze={summary?.capabilities.metadata_search}
                  jobs={jobs}
                  onAction={(action) => {
                    if (action === "review") browseCollection("review");
                    else if (action === "errors") browseCollection("audit_errors");
                    else if (action === "no_match") browseCollection("no_match");
                    else if (action === "plan") showPlan();
                    else if (action === "prepare") {
                      navigate("guide");
                      setGuideStep("folder");
                    } else
                      navigate(action === "jobs" ? "jobs" : action === "ready" ? "ready" : "guide");
                  }}
                />
                <details
                  className="panel workflow-report-details"
                  onToggle={(event) => setShowReports(event.currentTarget.open)}
                >
                  <summary>Подробный отчет, альбомы и дубликаты</summary>
                  {showReports && (
                    <ReportView
                      onGuide={() => navigate("guide")}
                      onBrowse={browseCollection}
                      onPreview={(id, aligned, revisions) => {
                        const current = ++playbackRequests.current;
                        const position =
                          aligned &&
                          playback &&
                          !playback.cue &&
                          revisions[playback.track.id] === playback.track.sha256
                            ? audioRef.current?.currentTime || 0
                            : 0;
                        void api<Track>(`/tracks/${encodeURIComponent(id)}`)
                          .then((track) => {
                            if (current !== playbackRequests.current) return;
                            selectPlayback(track, true, undefined, {
                              search: "",
                              filter: "all",
                            });
                            setPlayback((previous) =>
                              previous
                                ? {
                                    ...previous,
                                    initialPosition:
                                      revisions[track.id] === track.sha256 ? position : 0,
                                  }
                                : previous,
                            );
                          })
                          .catch((err) => {
                            if (current === playbackRequests.current) setError(messageFor(err));
                          });
                      }}
                      onJob={submitJob}
                      onOpen={(id) => {
                        void openTrack({ id });
                      }}
                    />
                  )}
                </details>
              </>
            )}
            {page === "settings" && (
              <SettingsView
                summary={summary}
                theme={theme}
                setTheme={setTheme}
                onDirtyChange={setSettingsDirty}
                onLogoutAll={session.auth_enabled === false ? undefined : () => void logout(true)}
              />
            )}
            <footer className="app-footer">
              <span>
                <ShieldCheck size={14} />
                Личная коллекция
              </span>
              <span>
                {summary?.version || "Подключение к серверу"} ·{" "}
                {summary?.worker?.state
                  ? `Обработчик: ${states[summary.worker.state] || summary.worker.state}`
                  : "Состояние обработчика неизвестно"}
              </span>
            </footer>
          </main>
        </div>
        {playback && (
          <AudioPlayer
            key={`${playback.track.id}:${playback.track.sha256}:${playback.cue?.number || 0}:${playback.serial}`}
            mediaRef={audioRef}
            src={
              playback.cue
                ? `/api/tracks/${encodeURIComponent(playback.track.id)}/cue/${playback.cue.number}/audio`
                : `/api/tracks/${encodeURIComponent(playback.track.id)}/audio?v=${playback.track.sha256}`
            }
            title={playback.cue?.title || titleOf(playback.track)}
            subtitle={
              playback.cue?.performer ||
              textTag(playback.track.tags, "artist") ||
              "Исполнитель не указан"
            }
            cover={
              playback.track.has_art
                ? `/api/tracks/${encodeURIComponent(playback.track.id)}/art?v=${playback.track.sha256}`
                : undefined
            }
            initialPosition={playback.initialPosition}
            duration={playback.track.duration}
            start={playback.cue?.start_seconds}
            end={playback.cue?.end_seconds}
            autoPlay={playback.autoPlay}
            onPosition={rememberPlaybackPosition}
            onReady={(ready) => {
              audioReady.current = ready;
              setAudioSupported(ready);
            }}
            navigationBusy={playerNavigating}
            navigationLabel={
              playback.cue
                ? `CUE · ${cueIndex + 1} из ${cueItems.length}`
                : neighbors?.position
                  ? `${neighbors.position} из ${neighbors.total} в списке`
                  : "Текущая версия файла"
            }
            onPrevious={
              previousAvailable ? (keepPlaying) => void movePlayback(-1, keepPlaying) : undefined
            }
            onNext={nextAvailable ? (keepPlaying) => void movePlayback(1, keepPlaying) : undefined}
            onOpen={() => {
              if (selectedId === playback.track.id && selected) navigate("review");
              else
                void openTrack(playback.track, "review", {
                  preservePlayback: true,
                });
            }}
            onClose={forgetPlayback}
          />
        )}
      </div>
    </AppBackContext.Provider>
  );
}

function TrackList({
  tracks,
  matchingLabels,
  loading,
  selectionDisabled,
  selectedId,
  openingTrackId,
  filter,
  onSelect,
  emptyTitle = "Пока ничего не найдено",
  emptyDescription = "Измените фильтр или запустите сканирование рабочей коллекции.",
}: {
  tracks: TrackPage | null;
  matchingLabels: ReadonlySet<string>;
  loading: boolean;
  selectionDisabled: boolean;
  selectedId: string;
  openingTrackId: string;
  filter?: string;
  onSelect: (track: Track) => void;
  emptyTitle?: string;
  emptyDescription?: string;
}) {
  return (
    <div className="track-list" aria-busy={loading}>
      <div className="track-table-head">
        <span>ТРЕК / ИСПОЛНИТЕЛЬ</span>
        <span>ФОРМАТ</span>
        <span>ТЕГИ</span>
        <span>ОБЛОЖКА</span>
        <span>ТЕКСТ</span>
        <span />
      </div>
      {!tracks ? (
        <div className="empty">
          <Spinner />
        </div>
      ) : tracks.items.length === 0 ? (
        <div className="empty">
          <div className="icon-surface">
            <Library size={30} />
          </div>
          <h3>{tracks.total ? "Нет треков на этой странице" : emptyTitle}</h3>
          <p>{emptyDescription}</p>
        </div>
      ) : (
        tracks.items.map((track) => (
          <button
            className={`track-row ${selectedId === track.id ? "selected" : ""}`}
            key={track.id}
            disabled={selectionDisabled}
            aria-busy={openingTrackId === track.id || undefined}
            onClick={() => onSelect(track)}
          >
            <span className="track-name">
              <Cover track={track} />
              <span>
                <strong>{titleOf(track)}</strong>
                <small>
                  {artistOf(track)}
                  {textTag(track.tags, "album") && ` · ${textTag(track.tags, "album")}`}
                </small>
                {matchingLabels.has(track.id) && (
                  <small className="track-path-hint">{track.relative_path}</small>
                )}
                <span className="track-mobile-meta">
                  {track.format.toUpperCase()} · {durationOf(track.duration)}
                  {recordingLabel(track) && ` · ${recordingLabel(track)}`}
                  {(
                    track.review
                      ? track.review.proposal_state === "pending"
                      : track.proposal?.input_sha256 === track.sha256
                  )
                    ? " · Предложение"
                    : ""}
                </span>
                {track.review?.category && (
                  <span className="review-reason">
                    {reviewLabels[track.review.category]}: {track.review.message}
                  </span>
                )}
                <GapSummary gaps={track.enrichment_gaps} filter={filter} />
                {openingTrackId === track.id && <small>Открываем карточку…</small>}
              </span>
            </span>
            <span className="format-cell">
              {track.format.toUpperCase()}
              <small>{durationOf(track.duration)}</small>
              {recordingLabel(track) && (
                <small className={track.possible_mix ? "warning-text" : ""}>
                  {recordingLabel(track)}
                </small>
              )}
            </span>
            <span className="state-cell">
              <StatusMark
                ok={
                  !!textTag(track.tags, "title") &&
                  !!textTag(track.tags, "artist") &&
                  !!textTag(track.tags, "album")
                }
                label="Теги"
              />
            </span>
            <span className="state-cell">
              <StatusMark ok={track.has_art} label="Обложка" />
            </span>
            <span className="lyric-state">
              <Badge tone={track.lrc ? "good" : track.lyrics ? "warm" : ""}>
                {track.lrc ? "С таймкодами" : track.lyrics ? "Без таймкодов" : "Нет текста"}
              </Badge>
            </span>
            {openingTrackId === track.id ? (
              <LoaderCircle className="row-arrow spin" size={18} aria-hidden="true" />
            ) : (
              <ChevronRight className="row-arrow" size={18} aria-hidden="true" />
            )}
          </button>
        ))
      )}
    </div>
  );
}
function StatusMark({ ok, label }: { ok: boolean; label: string }) {
  return (
    <span
      className={`status-mark ${ok ? "good" : ""}`}
      aria-label={`${label}: ${ok ? "есть" : "не указаны"}`}
    >
      {ok ? <Check size={18} /> : <span>-</span>}
    </span>
  );
}
type EditorProps = {
  onPlay: () => void;
  onSkip: () => void;
  onApplyNext: () => Promise<void>;
  onApplyCover: () => Promise<void>;
  moveAction: "write" | "skip" | null;
  editingBlocked?: boolean;
  audioRef: React.RefObject<HTMLAudioElement | null>;
  audioTime: number;
  audioSupported: boolean;
  track: Track;
  page: Page;
  summary: Summary | null;
  busy: boolean;
  onDirty: (value: boolean) => void;
  onSourceSelectionActive: (value: boolean) => void;
  onTab: (page: Page, preserveScroll?: boolean) => void;
  onBack: () => void;
  onRefresh: () => void;
  onClassified: (track: Track) => void;
  onSave: (body: Record<string, unknown>) => Promise<void>;
  onJob: (kind: string, params?: Record<string, unknown>) => Promise<void>;
};
function TrackEditor({
  onPlay,
  onSkip,
  onApplyNext,
  onApplyCover,
  moveAction,
  editingBlocked = false,
  audioRef,
  audioTime,
  audioSupported,
  track,
  page,
  summary,
  busy,
  onDirty,
  onSourceSelectionActive,
  onTab,
  onBack,
  onRefresh,
  onClassified,
  onSave,
  onJob,
}: EditorProps) {
  const moving = moveAction !== null;
  const activeProposal = (
    track.review
      ? track.review.proposal_state === "pending"
      : track.proposal?.input_sha256 === track.sha256
  )
    ? track.proposal
    : null;
  const lyricDocument = track.lyrics_document;
  const [baseline] = useState(() =>
    editorBaseline(
      track,
      fields.map((field) => field.key),
    ),
  );
  const [lyricRows, setLyricRows] = useState(baseline.lines);
  const [lyricMetadata, setLyricMetadata] = useState(baseline.metadata);
  const [draft, setDraft] = useState(baseline.tags);
  const [lrc, setLrc] = useState(baseline.lrc);
  const [cover, setCover] = useState("");
  const [saving, setSaving] = useState(false);
  const [localError, setLocalError] = useState("");
  const [draftPolicyDenied, setDraftPolicyDenied] = useState(false);
  const restoreDraftButton = useRef<HTMLButtonElement>(null);
  const [slotSelection, setSlotSelection] = useState<SlotSelection | undefined>(
    baseline.slotSelection,
  );
  const [artworkReceipt, setArtworkReceipt] = useState<ArtworkReceipt | undefined>();
  const currentDraft = {
    tags: draft,
    lrc,
    lines: lyricRows,
    metadata: lyricMetadata,
    cover,
    slotSelection,
    artworkReceipt,
  };
  const lyricsTouched = lyricsDraftChanged(baseline, currentDraft);
  const changed = editorDraftChanged(baseline, currentDraft, activeProposal);
  const [classificationDirty, setClassificationDirty] = useState(false);
  const [sourcesOpen, setSourcesOpen] = useState(readSourcesOpen);
  const lyricsEditorContainer = useRef<HTMLDivElement>(null);
  const mediaSlotsContainer = useRef<HTMLDetailsElement>(null);
  const [showAllFields, setShowAllFields] = useState(false);
  useBackLayer(sourcesOpen, () => setSourcesOpen(false));
  useEffect(() => {
    saveSourcesOpen(sourcesOpen);
  }, [sourcesOpen]);
  useEffect(() => {
    onDirty(changed || classificationDirty);
  }, [changed, classificationDirty, onDirty]);
  useEffect(() => {
    if (draftPolicyDenied) restoreDraftButton.current?.focus();
  }, [draftPolicyDenied]);
  const writable = track.can_write && !summary?.read_only;
  let hasUntimed = false;
  let lyricsInvalid = "";
  try {
    const parsed = parseLyrics(lrc);
    hasUntimed = parsed.lines.some((line) => line.time === null && line.text.trim());
    lyricsInvalid = validateLyrics(parsed.lines, track.duration) || "";
  } catch (err) {
    lyricsInvalid = messageFor(err);
  }
  async function save() {
    setSaving(true);
    setLocalError("");
    setDraftPolicyDenied(false);
    try {
      const tags = changedTags(track.tags, draft, activeProposal?.tags);
      const body: Record<string, unknown> = { tags };
      if (activeProposal) body.base_proposal_id = activeProposal.id;
      if (lyricsTouched || activeProposal?.lrc != null) {
        body.lrc = lrc;
        if (lyricDocument && lyricRows)
          body.lyrics_document = editDocument(lyricDocument.version, lyricRows, lyricMetadata);
      }
      if (cover) {
        body.cover = cover;
        if (artworkReceipt) {
          body.artwork_preview_id = artworkReceipt.preview_id;
          body.confirm_smaller_cover = artworkReceipt.confirm_smaller_cover;
        }
      }
      if (slotSelection) body.slot_selection = slotSelection;
      if (
        (cover && !slotSelection?.cover_slot_id) ||
        (lyricsTouched && !slotSelection?.lyrics_slot_id)
      )
        throw new Error("Выберите целевой встроенный слот ниже перед сохранением.");
      await onSave(body);
      onDirty(false);
    } catch (err) {
      const denied = err instanceof ApiError && err.code === "provider_policy_denied";
      setDraftPolicyDenied(denied);
      setLocalError(
        denied
          ? "Источник ограничивает сохранение этих данных. Верните сохранённые значения и выберите доступный вариант во вкладке «Источники»."
          : messageFor(err),
      );
    } finally {
      setSaving(false);
    }
  }
  function restoreDraftAndShowSources() {
    setDraft(baseline.tags);
    setLrc(baseline.lrc);
    setLyricRows(baseline.lines);
    setLyricMetadata(baseline.metadata);
    setCover(baseline.cover);
    setSlotSelection(baseline.slotSelection);
    setArtworkReceipt(baseline.artworkReceipt);
    setLocalError("");
    setDraftPolicyDenied(false);
    setSourcesOpen(true);
  }
  async function changeLyricLock(line: LyricLine, kind: "words" | "timing") {
    if (!lyricDocument || changed) return;
    setSaving(true);
    setLocalError("");
    try {
      await api(`/tracks/${encodeURIComponent(track.id)}/lyrics-document/locks`, {
        method: "PUT",
        headers: { "If-Match": track.sha256 },
        body: JSON.stringify({
          base_version: lyricDocument.version,
          lines: [
            {
              line_id: line.id,
              words_locked: kind === "words" ? !line.wordsLocked : !!line.wordsLocked,
              timing_locked: kind === "timing" ? !line.timingLocked : !!line.timingLocked,
            },
          ],
        }),
      });
      onRefresh();
    } catch (err) {
      setLocalError(messageFor(err));
    } finally {
      setSaving(false);
    }
  }
  function acceptTiming(index: number, proposedMs: number) {
    try {
      const parsed = { lines: lyricRows || parseLyrics(lrc).lines };
      const reference = track.analysis?.alignment?.lines[index];
      const lineIndex = reference?.line_id
        ? parsed.lines.findIndex((item) => item.id === reference.line_id)
        : index;
      const line = parsed.lines[lineIndex];
      if (
        !reference ||
        !line ||
        reference.text.trim() !== line.text.trim() ||
        line.time !== reference.original_ms
      )
        throw new Error(
          "Эта строка черновика уже отличается от исходной. Сохраните предложение и повторите сопоставление.",
        );
      if (line.timingLocked)
        throw new Error("Время этой строки закреплено. Сначала снимите закрепление времени.");
      const next = parsed.lines.map((item, i) =>
        i === lineIndex ? { ...item, time: proposedMs } : item,
      );
      if (
        !Number.isFinite(proposedMs) ||
        proposedMs < 0 ||
        (track.duration && proposedMs > track.duration * 1000)
      )
        throw new Error("Предложенное время выходит за границы аудио.");
      setLyricRows(next);
      setLrc(serializeLyrics(next));
      setLocalError("");
    } catch (err) {
      setLocalError(messageFor(err));
    }
  }
  function suggestTimingShift(deltaMs: number) {
    try {
      const parsed = { lines: lyricRows || parseLyrics(lrc).lines };
      const original = track.proposal?.lrc ?? track.lrc ?? "";
      if (lrc !== original)
        throw new Error("Черновик уже изменен. Проверьте строки отдельно перед общим сдвигом.");
      const next = parsed.lines.map((line) => ({
        ...line,
        time: line.time === null || line.timingLocked ? line.time : line.time + deltaMs,
      }));
      const invalid = validateLyrics(next, track.duration);
      if (invalid) throw new Error(invalid);
      setLyricRows(next);
      setLrc(serializeLyrics(next));
      setLocalError("");
    } catch (err) {
      setLocalError(messageFor(err));
    }
  }
  const invalidEditorLyrics = hasUntimed || !!lyricsInvalid;
  const savedMetadataOnly =
    !!activeProposal && !activeProposal.lrc && !activeProposal.lyrics_document;
  const applyBlocked =
    !writable ||
    !summary?.capabilities.apply ||
    !activeProposal ||
    changed ||
    (invalidEditorLyrics && !savedMetadataOnly) ||
    busy ||
    saving;
  const canWriteCoverSeparately =
    !!activeProposal?.cover &&
    !!activeProposal.lrc &&
    !Object.keys(activeProposal.tags || {}).length &&
    !track.possible_mix &&
    !track.can_recover &&
    track.review?.category !== "file";
  const nextAction = reviewNextAction({
    changed,
    savedProposal: !!activeProposal,
    savedMetadataOnly,
    invalidLyrics: invalidEditorLyrics,
    canRecover: track.can_recover,
    preparation: !!track.review?.action,
    possibleMix: !!track.possible_mix,
    fileProblem: track.review?.category === "file",
  });
  const nextHint = ["prepare", "recording", "file"].includes(nextAction)
    ? track.review?.message || "Проверьте причину блокировки записи."
    : nextAction === "save"
      ? "Сохраните черновик, затем проверьте его перед записью. Аудиофайл пока не изменится."
      : nextAction === "recover"
        ? "Декодер обнаружил ошибку. Создайте отдельную читаемую копию. Исходный файл сохранится, утраченные участки звука не восстанавливаются."
        : nextAction === "lyrics"
          ? "В тексте есть строки без таймкодов или ошибки. Исправьте их перед записью."
          : nextAction === "write"
            ? !writable
              ? "Файл недоступен для записи. Причина показана ниже."
              : !summary?.capabilities.apply
                ? "Запись сейчас недоступна. Проверьте состояние хранилища в настройках."
                : savedMetadataOnly && invalidEditorLyrics
                  ? "Черновик меняет только теги или обложку. Текст в файле сохранится."
                  : "Проверьте значения ниже. Запись применит сохранённое предложение и откроет следующий трек."
            : track.analysis?.candidates?.length
              ? "Найдены варианты. Выберите подходящие данные или заполните поля вручную."
              : "Найдите данные по аудио или заполните поля вручную. Исходный файл пока не изменяется.";
  const reviewStep = sourcesOpen || nextAction === "find" ? 1 : nextAction === "write" ? 3 : 2;
  return (
    <div inert={editingBlocked || moving || undefined}>
      <div inert={classificationDirty || undefined}>
        <div className="panel editor-panel">
          <div className="track-detail-heading">
            <button
              className="icon-button mobile-back"
              data-app-back
              onClick={onBack}
              aria-label="Назад к списку"
            >
              <ArrowLeft size={21} />
            </button>
            <Cover track={track} large preview={cover} />
            <div className="track-detail-title">
              <span className="eyebrow">
                {track.format.toUpperCase()} · {durationOf(track.duration)}
              </span>
              <h2>{titleOf(track)}</h2>
              <p>{textTag(track.tags, "artist") || "Исполнитель не указан"}</p>
              <div className="badge-row">
                <Badge tone={changed ? "warm" : activeProposal ? "purple" : ""}>
                  {changed
                    ? "Есть несохраненные изменения"
                    : activeProposal
                      ? "Предложение сохранено"
                      : "Данные из файла"}
                </Badge>
                {!track.can_write && <Badge>Только чтение</Badge>}
              </div>
            </div>
            <button
              className="icon-button refresh-detail"
              aria-label="Обновить карточку"
              title="Обновить данные файла"
              onClick={onRefresh}
            >
              <RefreshCw size={18} />
            </button>
          </div>
          <ol className="review-steps" aria-label="Порядок проверки записи">
            {["Найти данные", "Проверить", "Записать"].map((label, i) => (
              <li key={label} aria-current={reviewStep === i + 1 ? "step" : undefined}>
                <span>{i + 1}</span>
                {label}
              </li>
            ))}
          </ol>
          <div hidden={sourcesOpen}>
            <div className="editor-actions review-next-action">
              <div className="action-hint">
                <ShieldCheck size={17} />
                <span>{nextHint}</span>
              </div>
              <div className="button-row">
                <button
                  className="button primary"
                  disabled={
                    saving ||
                    busy ||
                    moving ||
                    (nextAction === "save" && !writable) ||
                    (nextAction === "write" && applyBlocked)
                  }
                  onClick={() => {
                    if (nextAction === "save") void save();
                    else if (nextAction === "prepare" && track.review?.action)
                      void onJob(track.review.action.kind, {
                        review_tokens: {
                          [track.id]: track.review.action.token,
                        },
                      });
                    else if (nextAction === "recording") {
                      const heading = document.getElementById(`recording-type-${track.id}`);
                      const details = heading?.closest("details");
                      if (details) details.open = true;
                      heading?.scrollIntoView({
                        block: "center",
                        behavior: "auto",
                      });
                    } else if (nextAction === "file") {
                      const details = document.getElementById(`track-file-details-${track.id}`);
                      if (details instanceof HTMLDetailsElement) {
                        details.open = true;
                        details.querySelector("summary")?.focus({ preventScroll: true });
                        details.scrollIntoView({
                          block: "start",
                          behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches
                            ? "auto"
                            : "smooth",
                        });
                      }
                    } else if (nextAction === "write") void onApplyNext();
                    else if (nextAction === "recover") void onJob("normalize_audio");
                    else if (nextAction === "lyrics") {
                      onTab("lyrics", true);
                      window.requestAnimationFrame(() => {
                        lyricsEditorContainer.current?.focus({
                          preventScroll: true,
                        });
                        lyricsEditorContainer.current?.scrollIntoView({
                          block: "start",
                          behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches
                            ? "auto"
                            : "smooth",
                        });
                      });
                    } else setSourcesOpen(true);
                  }}
                >
                  {saving ? (
                    <Spinner label="Сохраняем" />
                  ) : (
                    <>
                      {nextAction === "save" ? (
                        <Save size={18} />
                      ) : nextAction === "write" ? (
                        <CheckCheck size={18} />
                      ) : nextAction === "lyrics" ? (
                        <Clock3 size={18} />
                      ) : (
                        <Search size={18} />
                      )}
                      {nextAction === "prepare"
                        ? "Подготовить автоматически"
                        : nextAction === "recording"
                          ? "Проверить состав записи"
                          : nextAction === "file"
                            ? "Проверить файл"
                            : nextAction === "save"
                              ? "Сохранить черновик"
                              : nextAction === "write"
                                ? moveAction === "write"
                                  ? "Записываем..."
                                  : "Записать и дальше"
                                : nextAction === "recover"
                                  ? "Создать читаемую копию"
                                  : nextAction === "lyrics"
                                    ? "Проверить текст"
                                    : track.analysis?.candidates?.length
                                      ? "Выбрать данные"
                                      : "Найти данные"}
                    </>
                  )}
                </button>
                {canWriteCoverSeparately && (
                  <button
                    className="button secondary"
                    disabled={
                      !writable ||
                      !summary?.capabilities.apply ||
                      changed ||
                      busy ||
                      saving ||
                      moving
                    }
                    onClick={() => void onApplyCover()}
                  >
                    Записать только обложку
                  </button>
                )}
              </div>
            </div>
          </div>
          {draftPolicyDenied && changed && (
            <>
              <ErrorBox message={localError} />
              <button
                ref={restoreDraftButton}
                className="button secondary"
                disabled={busy || saving || moving}
                onClick={restoreDraftAndShowSources}
              >
                Вернуть сохранённые значения и открыть источники
              </button>
            </>
          )}
          {sourcesOpen && (
            <p className="review-guidance">
              Выберите подходящие теги, обложку и текст, затем проверьте изменения перед записью.
            </p>
          )}
          <div className="workflow-listen">
            <button
              className="button secondary"
              onClick={onPlay}
              disabled={!!track.input_error || track.status === "missing"}
            >
              <AudioLines size={18} />
              Прослушать эту запись
            </button>
            <button
              className="button subtle"
              onClick={onSkip}
              disabled={busy || saving || changed || moving}
            >
              {moveAction === "skip" ? "Открываем следующую запись…" : "Пропустить и дальше"}
              <ArrowRight size={17} />
            </button>
          </div>
          <EnrichmentGaps
            gaps={track.enrichment_gaps}
            disabled={busy || saving || changed || editingBlocked}
            onAction={(gap) => {
              if (gap.action === "settings") onTab("settings");
              else if (gap.action === "review" || gap.action === "lyrics") {
                setSourcesOpen(false);
                onTab(gap.action === "lyrics" ? "lyrics" : "review");
              } else if (gap.action === "search" && summary?.capabilities.metadata_search) {
                void onJob("analyze");
              } else if (gap.action === "recognize" && summary?.capabilities.recognition) {
                void onJob("recognize");
              } else setSourcesOpen(true);
            }}
          />
          <div className="editor-tabs" role="tablist" aria-label="Редактор трека">
            <button
              role="tab"
              aria-selected={page === "review" && !sourcesOpen}
              onClick={() => {
                setSourcesOpen(false);
                onTab("review");
              }}
            >
              <SlidersHorizontal size={17} />
              Теги и обложка
            </button>
            <button
              role="tab"
              aria-selected={page === "lyrics" && !sourcesOpen}
              onClick={() => {
                setSourcesOpen(false);
                onTab("lyrics");
              }}
            >
              <ListMusic size={18} />
              Текст
            </button>
            <button role="tab" aria-selected={sourcesOpen} onClick={() => setSourcesOpen(true)}>
              <Search size={17} />
              Источники
            </button>
          </div>
          {sourcesOpen && (
            <div className="workflow-sources">
              {track.derived_from?.recovery && (
                <p className="callout">
                  Копия создана из аудио с ошибками декодирования. Декодированный звук совпадает с
                  исходником, но утраченные участки не восстановлены. Требуется прослушивание.
                </p>
              )}
              {!track.possible_mix &&
                (!track.can_write || track.can_recover) &&
                !track.input_error &&
                !track.cue_album_image &&
                !summary?.read_only && (
                  <section className="panel settings-panel">
                    <h2>{track.can_recover ? "Читаемая копия аудио" : "Редактируемая копия"}</h2>
                    <p className="muted small">
                      Создать FLAC или PCM WAV для тегов, обложки и текста. Декодированное аудио
                      проверяется по SHA-256. Исходный файл сохраняется; размер копии может
                      увеличиться.
                    </p>
                    {track.can_recover && (
                      <p className="muted small">
                        Копия сохранит звук, который удалось декодировать. Потерянные или
                        повреждённые участки она не восстановит. Результат нужно прослушать.
                      </p>
                    )}
                    <button
                      className="button secondary"
                      disabled={busy}
                      onClick={() => void onJob("normalize_audio")}
                    >
                      {track.can_recover ? "Создать читаемую копию" : "Создать редактируемую копию"}
                    </button>
                  </section>
                )}
              <YouTubePanel
                track={track}
                enabled={!!summary?.capabilities.youtube}
                busy={busy}
                changed={changed}
                onJob={onJob}
                onRefresh={onRefresh}
              />
              <AnalysisPanel
                track={track}
                enabled={!!summary?.capabilities.metadata_search}
                recognitionEnabled={!!summary?.capabilities.recognition}
                asrEnabled={!!summary?.capabilities.asr}
                busy={busy}
                changed={changed}
                onJob={onJob}
                onRefresh={onRefresh}
                onSourceSelectionActive={onSourceSelectionActive}
              />
            </div>
          )}
          {localError && !draftPolicyDenied && <ErrorBox message={localError} />}
          {track.proposal && !activeProposal && (
            <div className="notice info">
              <RefreshCw size={19} />
              <span>
                {track.review?.proposal_state === "no_changes"
                  ? "В сохранённом предложении нет новых изменений для этой версии файла. Заполните нужные поля или выберите другие данные в источниках."
                  : "Предыдущее предложение относится к другой версии файла. Для новых изменений создайте актуальное предложение."}
              </span>
            </div>
          )}
          {!writable && (
            <div className="notice warning">
              <LockKeyhole size={19} />
              <span>
                Редактирование этого файла недоступно. Запись зависит от формата, состояния файла и
                проверки хранилища.
              </span>
            </div>
          )}
          <div hidden={sourcesOpen}>
            {page === "review" && (
              <div className="metadata-content">
                <div className="section-intro">
                  <h3>Проверьте метаданные</h3>
                  <Badge tone="purple">
                    {activeProposal ? "Изменения из предложения" : "Текущие значения"}
                  </Badge>
                </div>
                <p className="muted small">
                  Исходные значения остаются видимыми. Сохранение предложения еще не изменяет
                  аудиофайл.
                </p>
                <div className="workflow-field-list">
                  {fields
                    .filter(
                      (field) =>
                        showAllFields ||
                        (!activeProposal && ["title", "artist", "album"].includes(field.key)) ||
                        draft[field.key] !== textTag(track.tags, field.key),
                    )
                    .map((field) => (
                      <div
                        key={field.key}
                        className={`workflow-field ${draft[field.key] !== textTag(track.tags, field.key) ? "modified" : ""}`}
                      >
                        <label htmlFor={`tag-${field.key}`}>{field.title}</label>
                        <div className="workflow-field-values">
                          <div>
                            <span>В файле</span>
                            <p>{textTag(track.tags, field.key) || "Не указано"}</p>
                          </div>
                          <ArrowRight size={17} aria-hidden="true" />
                          <div>
                            <label htmlFor={`tag-${field.key}`}>Будет записано</label>
                            <input
                              id={`tag-${field.key}`}
                              value={draft[field.key]}
                              disabled={!writable || saving}
                              onChange={(event) =>
                                setDraft({
                                  ...draft,
                                  [field.key]: event.target.value,
                                })
                              }
                            />
                          </div>
                        </div>
                        {draft[field.key] !== textTag(track.tags, field.key) && (
                          <button
                            className="text-button"
                            disabled={!writable || saving}
                            onClick={() => {
                              setDraft({
                                ...draft,
                                [field.key]: textTag(track.tags, field.key),
                              });
                              setShowAllFields(true);
                            }}
                          >
                            Оставить значение из файла
                          </button>
                        )}
                      </div>
                    ))}
                </div>
                <button
                  className="text-button"
                  aria-expanded={showAllFields}
                  onClick={() => setShowAllFields((value) => !value)}
                >
                  {showAllFields
                    ? activeProposal
                      ? "Только изменённые поля"
                      : "Скрыть дополнительные поля"
                    : "Показать все поля"}
                </button>
                <details
                  className="review-artwork"
                  open={!!cover || !!activeProposal?.cover || undefined}
                >
                  <summary>Обложка и загрузка изображения</summary>
                  <div className="cover-editor">
                    <div>
                      <h3>Обложка</h3>
                      <p className="muted small">
                        {cover
                          ? "Новое изображение добавлено к черновику."
                          : activeProposal?.cover
                            ? "Ниже показана сохранённая обложка. Она попадёт в аудиофайл после записи изменений."
                            : track.has_art
                              ? "Изображение уже встроено в файл."
                              : "В файле нет обложки."}{" "}
                        Исходник JPEG или PNG до 20 МиБ и 25 мегапикселей.
                      </p>
                    </div>
                    {!cover && activeProposal?.cover && (
                      <div className="artwork-comparison">
                        <SavedArtwork
                          key={activeProposal.id}
                          trackId={track.id}
                          proposalId={activeProposal.id}
                        />
                        <figure>
                          {track.has_art ? (
                            <img
                              src={`/api/tracks/${encodeURIComponent(track.id)}/art?v=${track.sha256}`}
                              alt="Обложка текущего аудиофайла"
                            />
                          ) : (
                            <p className="muted">В текущем файле нет обложки.</p>
                          )}
                          <figcaption>Сейчас в аудиофайле</figcaption>
                        </figure>
                      </div>
                    )}
                    <ArtworkImport
                      trackId={track.id}
                      sha256={track.sha256}
                      selection={slotSelection}
                      current={track.artwork_transform}
                      disabled={!writable || saving}
                      onApply={(value, receipt) => {
                        setCover(value);
                        setArtworkReceipt(receipt);
                      }}
                    />
                    {!slotSelection?.cover_slot_id && (
                      <button
                        className="button subtle"
                        disabled={!writable || saving}
                        onClick={() => {
                          const section = mediaSlotsContainer.current;
                          const inventory =
                            section?.querySelector<HTMLDetailsElement>("details.media-slots");
                          if (!section || !inventory) return;
                          section.open = true;
                          inventory.open = true;
                          inventory.querySelector("summary")?.focus();
                        }}
                      >
                        Выбрать слот для обложки
                      </button>
                    )}
                  </div>
                </details>
                <div className="notice info">
                  <ShieldCheck size={19} />
                  <span>
                    Остальные теги и изображения сохраняются. Варианты поиска находятся во вкладке
                    «Источники». Таймкоды требуют проверки по аудио.
                  </span>
                </div>
              </div>
            )}
            <details className="workflow-slots" ref={mediaSlotsContainer}>
              <summary>Куда записывать обложку и текст</summary>
              <MediaSlotsPanel
                trackId={track.id}
                sha256={track.sha256}
                selection={slotSelection}
                disabled={!writable || saving}
                onChange={(value) => {
                  setSlotSelection(value);
                }}
                onLoadLyrics={(value) => {
                  try {
                    const parsed = parseLyrics(value);
                    const next = reconcileImportedLines(lyricRows || [], parsed.lines);
                    setLyricRows(next);
                    setLyricMetadata(parsed.metadata);
                    setLrc(serializeLyrics(next));
                  } catch (problem) {
                    setLocalError(messageFor(problem));
                  }
                }}
              />
            </details>
            {page === "lyrics" && (
              <TimingReview
                alignment={track.analysis?.alignment}
                duration={track.duration}
                stale={track.analysis?.alignment?.stale ?? track.analysis?.stale}
                disabled={busy || saving}
                onAcceptLine={acceptTiming}
                onSuggestShift={suggestTimingShift}
                onPreview={
                  audioSupported
                    ? (seconds) => {
                        if (audioRef.current) audioRef.current.currentTime = seconds;
                      }
                    : undefined
                }
              />
            )}
            <div
              ref={lyricsEditorContainer}
              className="review-lyrics-region"
              role="region"
              aria-label="Редактор текста"
              tabIndex={-1}
              hidden={page !== "lyrics"}
            >
              {page === "lyrics" &&
                (lyricDocument ? (
                  <LyricsDocumentEditor
                    value={lrc}
                    lines={lyricRows}
                    metadata={lyricMetadata}
                    onChange={(value, rows, metadata) => {
                      setLrc(value);
                      setLyricRows(rows);
                      if (metadata) setLyricMetadata(metadata);
                    }}
                    disabled={!writable || saving}
                    lockDisabled={changed || busy}
                    onLock={(line, kind) => {
                      void changeLyricLock(line, kind);
                    }}
                    duration={track.duration}
                    currentTime={audioTime}
                    canStamp={audioSupported}
                    onSeek={(seconds) => {
                      if (audioRef.current) audioRef.current.currentTime = seconds;
                    }}
                  />
                ) : (
                  <LyricsEditor
                    value={lrc}
                    onChange={(value) => {
                      setLrc(value);
                      setLyricRows(undefined);
                    }}
                    disabled={!writable || saving}
                    duration={track.duration}
                    currentTime={audioTime}
                    canStamp={audioSupported}
                    onSeek={(seconds) => {
                      if (audioRef.current) audioRef.current.currentTime = seconds;
                    }}
                  />
                ))}
            </div>
            {hasUntimed && (
              <div className="notice warning">
                <Clock3 size={19} />
                <span>
                  Есть строки без таймкодов. Черновик можно сохранить, но записать
                  синхронизированный текст в файл пока нельзя.
                </span>
              </div>
            )}
            {lyricsInvalid && <ErrorBox message={lyricsInvalid} />}
          </div>
        </div>
        <details id={`track-file-details-${track.id}`} className="panel detail-tools">
          <summary>Файл, сохранение результата и история</summary>
          <dl className="file-facts">
            <div>
              <dt>Путь</dt>
              <dd className="break-word">{track.relative_path}</dd>
            </div>
            <div>
              <dt>Ревизия</dt>
              <dd className="mono break-word">{track.sha256}</dd>
            </div>
            <div>
              <dt>Размер при сканировании</dt>
              <dd>{formatScannedFileSize(track.size)}</dd>
            </div>
            <div>
              <dt>Полная проверка файла</dt>
              <dd>
                {track.hash_verified_at
                  ? new Date(track.hash_verified_at).toLocaleString("ru-RU", {
                      dateStyle: "medium",
                      timeStyle: "medium",
                    })
                  : "Дата еще не зафиксирована. Выполните сканирование или проверку аудио."}
              </dd>
            </div>
            <div>
              <dt>Статус</dt>
              <dd>{states[track.status] || track.status}</dd>
            </div>
          </dl>
          <div className="button-row">
            <button
              className="button secondary"
              onClick={() => void onJob("audit")}
              disabled={busy || !summary?.capabilities.audit}
            >
              <Activity size={17} />
              Проверить аудио
            </button>
            <button
              className="button subtle"
              onClick={() => {
                if (
                  window.confirm(
                    "Восстановить предыдущую сохраненную версию этого файла? Текущий хеш будет проверен перед откатом.",
                  )
                )
                  void onJob("rollback");
              }}
              disabled={
                busy ||
                changed ||
                !writable ||
                !track.history?.some(
                  (item) => item.rollback_available && item.after_sha256 === track.sha256,
                )
              }
            >
              <Clock3 size={17} />
              Откатить запись
            </button>
          </div>
          <p className="muted small">
            Это действие копирует текущую версию в готовую коллекцию. Сохраненное предложение
            сначала нужно записать в файл.
          </p>
          <AudioAuditSummary
            track={track}
            onSeek={
              audioSupported
                ? (seconds) => {
                    const audio = audioRef.current;
                    if (audio) {
                      audio.pause();
                      audio.currentTime = seconds;
                    }
                  }
                : undefined
            }
          />
          {!!track.history?.length && (
            <details>
              <summary>История операций ({track.history.length})</summary>
              <pre className="diagnostic">{JSON.stringify(track.history, null, 2)}</pre>
            </details>
          )}
        </details>
      </div>
      <details className="panel policy-details" open={track.possible_mix || undefined}>
        <summary>Тип записи: песня, инструментальная музыка или сборник</summary>
        <RecordingTypePanel
          key={recordingPanelKey(track)}
          track={track}
          disabled={busy || saving || changed}
          onDirtyChange={setClassificationDirty}
          onChanged={onClassified}
        />
      </details>
    </div>
  );
}

function LyricsEditor({
  value,
  onChange,
  disabled,
  duration,
  currentTime,
  canStamp,
  onSeek,
}: {
  value: string;
  onChange: (value: string) => void;
  disabled: boolean;
  duration?: number;
  currentTime: number;
  canStamp: boolean;
  onSeek: (seconds: number) => void;
}) {
  const lastEmitted = useRef(value);
  const initial = useRef<{
    lines: LyricLine[];
    warnings: string[];
    error: string;
  } | null>(null);
  if (!initial.current) {
    try {
      initial.current = { ...parseLyrics(value), error: "" };
    } catch (err) {
      initial.current = { lines: [], warnings: [], error: messageFor(err) };
    }
  }
  const [lines, setLines] = useState<LyricLine[]>(initial.current.lines);
  const [warnings, setWarnings] = useState<string[]>(initial.current.warnings);
  const [error, setError] = useState(initial.current.error);
  const [raw, setRaw] = useState(value);
  const [showRaw, setShowRaw] = useState(!!initial.current.error);
  const [shift, setShift] = useState("0.5");
  const undoStack = useRef<LyricLine[][]>([]);
  const redoStack = useRef<LyricLine[][]>([]);
  const applyLines = (next: LyricLine[]) => {
    setLines(next);
    const serialized = serializeLyrics(next);
    lastEmitted.current = serialized;
    setRaw(serialized);
    onChange(serialized);
    setError("");
  };
  const update = (next: LyricLine[]) => {
    undoStack.current = [...undoStack.current.slice(-99), lines];
    redoStack.current = [];
    applyLines(next);
  };
  function undoLines() {
    const previous = undoStack.current.pop();
    if (previous) {
      redoStack.current.push(lines);
      applyLines(previous);
    }
  }
  function redoLines() {
    const next = redoStack.current.pop();
    if (next) {
      undoStack.current.push(lines);
      applyLines(next);
    }
  }
  useEffect(() => {
    if (value === lastEmitted.current) return;
    lastEmitted.current = value;
    try {
      const parsed = parseLyrics(value);
      undoStack.current = [...undoStack.current.slice(-99), lines];
      redoStack.current = [];
      setLines(parsed.lines);
      setWarnings(parsed.warnings);
      setRaw(value);
      setError("");
    } catch (err) {
      setRaw(value);
      setError(messageFor(err));
    }
  }, [value]);
  function importText(text: string) {
    try {
      const parsed = parseLyrics(text);
      setWarnings(parsed.warnings);
      update(parsed.lines);
      setShowRaw(false);
    } catch (err) {
      setError(messageFor(err));
    }
  }
  function shiftLines(direction: number) {
    const seconds = Number(shift.replace(",", "."));
    if (!Number.isFinite(seconds) || seconds < 0) {
      setError("Укажите положительный сдвиг в секундах.");
      return;
    }
    const next = lines.map((line) => ({
      ...line,
      time: line.time === null ? null : Math.round(line.time + direction * seconds * 1000),
    }));
    const validation = validateLyrics(next, duration);
    if (validation) setError(validation);
    else update(next);
  }
  function move(index: number, delta: number) {
    const next = [...lines];
    [next[index], next[index + delta]] = [next[index + delta], next[index]];
    update(next);
  }
  const active = lines.reduce(
    (result, line, index) =>
      line.time !== null && line.time <= currentTime * 1000 ? index : result,
    -1,
  );
  return (
    <div className="lyrics-editor">
      <div className="section-intro">
        <div>
          <h3>Синхронизированный текст</h3>
          <p className="muted small">
            {lines.filter((line) => line.time !== null).length} из {lines.length} строк с временем
          </p>
        </div>
        <div className="button-row">
          <button
            className="button subtle"
            disabled={disabled || !undoStack.current.length || showRaw}
            onClick={undoLines}
          >
            Отменить
          </button>
          <button
            className="button subtle"
            disabled={disabled || !redoStack.current.length || showRaw}
            onClick={redoLines}
          >
            Повторить
          </button>
          <LyricsImport disabled={disabled} onImport={importText} />
          <button className="button subtle" onClick={() => setShowRaw(!showRaw)}>
            <BookOpen size={17} />
            {showRaw ? "Строки" : "Вставить текст"}
          </button>
        </div>
      </div>
      {error && <ErrorBox message={error} />}
      {warnings.map((warning) => (
        <p className="small warning-text" key={warning}>
          {warning}
        </p>
      ))}
      {showRaw ? (
        <div className="raw-editor">
          <label>
            Текст или LRC
            <textarea
              value={raw}
              disabled={disabled}
              onChange={(event) => {
                lastEmitted.current = event.target.value;
                setRaw(event.target.value);
                onChange(event.target.value);
              }}
              placeholder="[00:12.500]Первая строка"
              rows={12}
            />
          </label>
          <button className="button secondary" disabled={disabled} onClick={() => importText(raw)}>
            Применить к черновику
          </button>
          <p className="muted small">
            При импорте положительный offset вычитается из времени строки. Например, 10.000 с с
            offset +500 станет 9.500 с.
          </p>
        </div>
      ) : (
        <>
          <div className="lyrics-toolbar">
            <span className="muted small">Сдвинуть все таймкоды</span>
            <div className="shift-controls">
              <button
                className="icon-button"
                disabled={disabled || !lines.length}
                onClick={() => shiftLines(-1)}
                title="Сдвинуть раньше"
                aria-label="Сдвинуть таймкоды раньше"
              >
                <ArrowLeft size={17} />
              </button>
              <input
                aria-label="Размер сдвига в секундах"
                inputMode="decimal"
                value={shift}
                onChange={(event) => setShift(event.target.value)}
              />
              <span>с</span>
              <button
                className="icon-button"
                disabled={disabled || !lines.length}
                onClick={() => shiftLines(1)}
                title="Сдвинуть позже"
                aria-label="Сдвинуть таймкоды позже"
              >
                <ArrowRight size={17} />
              </button>
            </div>
          </div>
          <div className="lyric-lines">
            {lines.length === 0 ? (
              <div className="empty compact">
                <ListMusic size={30} />
                <p>
                  Добавьте текст или импортируйте LRC.
                  <br />
                  Строки без времени останутся черновиком.
                </p>
              </div>
            ) : (
              lines.map((line, index) => (
                <div className={`lyric-line ${active === index ? "current" : ""}`} key={line.id}>
                  <span className="line-index">{String(index + 1).padStart(2, "0")}</span>
                  <TimeInput
                    time={line.time}
                    disabled={disabled}
                    index={index}
                    onChange={(time) =>
                      update(lines.map((item, i) => (i === index ? { ...item, time } : item)))
                    }
                    onError={setError}
                  />
                  <button
                    className="icon-button stamp-button"
                    aria-label={`Отметить строку ${index + 1} текущим временем аудио`}
                    title={canStamp ? "Текущее время аудио" : "Сначала загрузите аудио"}
                    disabled={disabled || !canStamp}
                    onClick={() =>
                      update(
                        lines.map((item, i) =>
                          i === index ? { ...item, time: Math.round(currentTime * 1000) } : item,
                        ),
                      )
                    }
                  >
                    <Clock3 size={16} />
                  </button>
                  <input
                    className="lyric-text"
                    aria-label={`Текст строки ${index + 1}`}
                    value={line.text}
                    disabled={disabled}
                    onChange={(event) =>
                      update(
                        lines.map((item, i) =>
                          i === index ? { ...item, text: event.target.value } : item,
                        ),
                      )
                    }
                    placeholder="Пустая строка"
                  />
                  <div className="line-actions">
                    <button
                      className="icon-button"
                      aria-label={`Перейти к строке ${index + 1}`}
                      disabled={!canStamp || line.time === null}
                      onClick={() => onSeek((line.time || 0) / 1000)}
                    >
                      <Music2 size={16} />
                    </button>
                    <button
                      className="icon-button"
                      aria-label={`Переместить строку ${index + 1} вверх`}
                      disabled={disabled || index === 0}
                      onClick={() => move(index, -1)}
                    >
                      <ArrowUp size={15} />
                    </button>
                    <button
                      className="icon-button"
                      aria-label={`Переместить строку ${index + 1} вниз`}
                      disabled={disabled || index === lines.length - 1}
                      onClick={() => move(index, 1)}
                    >
                      <ArrowDown size={15} />
                    </button>
                    <button
                      className="icon-button"
                      aria-label={`Удалить строку ${index + 1}`}
                      disabled={disabled}
                      onClick={() => update(lines.filter((_, i) => i !== index))}
                    >
                      <Trash2 size={15} />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
          <button
            className="button subtle"
            disabled={disabled}
            onClick={() => update([...lines, { id: requestId(), time: null, text: "" }])}
          >
            <Plus size={17} />
            Добавить строку
          </button>
        </>
      )}
      <div className="quiet-note">
        <AudioLines size={17} />
        Таймкоды относятся к полному файлу. Задержка Bluetooth не добавляется к ним автоматически.
      </div>
    </div>
  );
}
function TimeInput({
  time,
  index,
  disabled,
  onChange,
  onError,
}: {
  time: number | null;
  index: number;
  disabled: boolean;
  onChange: (time: number | null) => void;
  onError: (message: string) => void;
}) {
  const [value, setValue] = useState(formatTime(time));
  useEffect(() => setValue(formatTime(time)), [time]);
  return (
    <input
      className="time-input mono"
      aria-label={`Время строки ${index + 1}`}
      placeholder="Без времени"
      value={value}
      disabled={disabled}
      onChange={(event) => setValue(event.target.value)}
      onBlur={() => {
        try {
          const next = parseTime(value);
          if (next !== time) onChange(next);
        } catch (err) {
          onError(messageFor(err));
          setValue(formatTime(time));
        }
      }}
      onKeyDown={(event) => {
        if (event.key === "Enter") event.currentTarget.blur();
      }}
    />
  );
}

function SettingsView({
  summary,
  theme,
  setTheme,
  onDirtyChange,
  onLogoutAll,
}: {
  summary: Summary | null;
  theme: string;
  setTheme: (value: string) => void;
  onDirtyChange: (dirty: boolean) => void;
  onLogoutAll?: () => void;
}) {
  const [acoustidDirty, setAcoustidDirty] = useState(false);
  const [retentionDirty, setRetentionDirty] = useState(false);
  useEffect(
    () => onDirtyChange(acoustidDirty || retentionDirty),
    [acoustidDirty, retentionDirty, onDirtyChange],
  );
  useEffect(() => () => onDirtyChange(false), [onDirtyChange]);
  return (
    <div className="settings-grid">
      <OperationsPanel />
      <ProvidersPanel onDirtyChange={setAcoustidDirty} />
      <ProviderPolicyPanel />
      <SourcePriorityPanel />
      <SchedulePanel />
      <AutomationPanel />
      <WebhooksPanel />
      <RetentionPanel onDirtyChange={setRetentionDirty} />
      <section className="panel settings-panel">
        <div className="section-icon">
          <Settings2 size={21} />
        </div>
        <h2>Приложение</h2>
        {onLogoutAll ? (
          <>
            <button className="button secondary" onClick={onLogoutAll}>
              <LogOut size={17} />
              Выйти на всех устройствах
            </button>
            <p className="muted small">
              Завершает все сеансы. Уже одобренные задачи и отдельные API-токены сохраняются; токены
              отзываются ниже в автоматизации.
            </p>
          </>
        ) : (
          <p className="muted small">
            Вход отключен в конфигурации Docker. Приложением может пользоваться каждый, у кого есть
            доступ к его адресу.
          </p>
        )}
        <dl className="file-facts">
          <div>
            <dt>Версия</dt>
            <dd>{summary?.version || "Нет данных"}</dd>
          </div>
          <div>
            <dt>Доступ к файлам</dt>
            <dd>
              {summary
                ? summary.read_only
                  ? "Только чтение"
                  : "Рабочая копия: запись разрешена"
                : "Нет данных"}
            </dd>
          </div>
          <div>
            <dt>Обработчик</dt>
            <dd>
              {summary?.worker?.state
                ? states[summary.worker.state] || summary.worker.state
                : "Нет данных"}
            </dd>
          </div>
          <div>
            <dt>Последний сигнал</dt>
            <dd>{dateOf(summary?.worker.last_seen)}</dd>
          </div>
          {summary?.roots?.work && (
            <div>
              <dt>Рабочая коллекция</dt>
              <dd className="break-word">{summary.roots.work}</dd>
            </div>
          )}
        </dl>
        <div className="settings-field">
          <label htmlFor="theme">Оформление</label>
          <select id="theme" value={theme} onChange={(event) => setTheme(event.target.value)}>
            <option value="system">Как в системе</option>
            <option value="light">Светлое</option>
            <option value="dark">Темное</option>
          </select>
        </div>
        <p className="muted small">
          Пути, ресурсы обработчика и учетная запись задаются в конфигурации Docker.
        </p>
      </section>
      <section className="panel settings-panel">
        <div className="section-icon purple">
          <WandSparkles size={21} />
        </div>
        <h2>Возможности</h2>
        <div className="capability-list">
          {[
            {
              label: "Каталог и проверка аудио",
              ready: summary?.capabilities.audit,
            },
            {
              label: "Ручные предложения тегов и LRC",
              ready: summary?.capabilities.edit,
            },
            {
              label: "Запись MP3 / FLAC / M4A / OGG / OPUS / WAV / AIFF",
              ready: summary?.capabilities.apply,
            },
            {
              label: "Публикация готовой коллекции",
              ready: summary?.capabilities.publish,
            },
            {
              label: "Поиск метаданных и текстов",
              ready: summary?.capabilities.metadata_search,
            },
            {
              label: "Распознавание по аудиоотпечатку",
              ready: summary?.capabilities.recognition,
            },
            {
              label: "ASR и выравнивание текста",
              ready: summary?.capabilities.asr,
            },
          ].map((item) => (
            <div key={item.label}>
              <span>{item.label}</span>
              <Badge tone={item.ready ? "good" : ""}>
                {item.ready ? "Доступно" : "Недоступно"}
              </Badge>
            </div>
          ))}
        </div>
        <p className="muted small">
          MusicBrainz, LRCLIB и Cover Art Archive подготавливают предложения. ShazamIO распознает
          локально подготовленные аудиоотпечатки без API-ключа, если отправка включена в
          конфигурации. Для дополнительного поиска AcoustID добавьте ключ приложения в форме
          подключения выше. Платные запросы отключены.
        </p>
      </section>
      <section className="panel settings-panel settings-wide">
        <div className="section-icon">
          <ShieldCheck size={21} />
        </div>
        <h2>Три отдельных результата</h2>
        <div className="safety-columns">
          <div>
            <span className="step-number">01</span>
            <h3>Рабочая копия</h3>
            <p>
              Изменения записываются после сохранения предложения. Предыдущая версия нужна для
              отката.
            </p>
          </div>
          <div>
            <span className="step-number">02</span>
            <h3>Готовая коллекция</h3>
            <p>
              Публикация создает отдельную копию принятой версии. Она еще не означает доставку на
              телефон.
            </p>
          </div>
          <div>
            <span className="step-number">03</span>
            <h3>Poweramp</h3>
            <p>
              Проверьте теги, обложку, подсветку и перемотку офлайн. Проверка относится к конкретной
              версии файла.
            </p>
          </div>
        </div>
        <div className="notice info">
          <CircleAlert size={19} />
          <span>
            Резервные версии на том же хранилище не заменяют независимый backup музыкальной
            коллекции.
          </span>
        </div>
      </section>
    </div>
  );
}
