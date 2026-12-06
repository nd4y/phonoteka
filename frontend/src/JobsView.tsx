import { ActivityLog } from "./ActivityLog";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity,
  CheckCheck,
  ChevronDown,
  CircleAlert,
  Clock3,
  FileAudio,
  LoaderCircle,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  Square,
  Wifi,
  WifiOff,
  X,
} from "lucide-react";
import { api, messageFor } from "./api";
import {
  etaText,
  isActiveJob,
  jobNames,
  jobStates,
  jobTone,
  needsJobAuthorization,
  jobErrorMessage,
  jobResultLabel,
} from "./jobs";
import { emptyActivityFeed, subscribeJobActivity } from "./jobActivityFeed";
import {
  JobAuthorizationPanel,
  reauthorizationMessage,
  reauthorizationRequest,
} from "./JobAuthorization";
import type { LiveJob } from "./jobs";
import type { Job } from "./types";
import "./JobsView.css";
import { useBackLayer } from "./useAppHistory";
import { ProcessingStages } from "./ProcessingStages";

type Props = {
  onOpenTrack?: (id: string) => void;
  jobs: Job[];
  refresh: () => Promise<void>;
  onCancel: (id: string) => Promise<void>;
};
const dateOf = (value: string) =>
  new Date(value).toLocaleString("ru-RU", {
    dateStyle: "short",
    timeStyle: "short",
  });
const timeOf = (value: string) =>
  new Date(value).toLocaleTimeString("ru-RU", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
const count = (value: number) => value.toLocaleString("ru-RU");
function rememberedJob() {
  try {
    return sessionStorage.getItem("phonoteka-job-selection") || "";
  } catch {
    return "";
  }
}

function ErrorNotice({ message }: { message: string }) {
  return (
    <div className="notice error" role="alert">
      <CircleAlert size={18} aria-hidden="true" />
      <span>{message}</span>
    </div>
  );
}

function JobResults({ job, onOpenTrack }: { job: Job; onOpenTrack?: (id: string) => void }) {
  const filterKey = "phonoteka-job-problems:" + job.id;
  const [problemsOnly, setProblemsOnly] = useState(() => {
    try {
      return sessionStorage.getItem(filterKey) === "yes";
    } catch {
      return false;
    }
  });
  function filterProblems(value: boolean) {
    setProblemsOnly(value);
    setLimit(40);
    try {
      sessionStorage.setItem(filterKey, value ? "yes" : "no");
    } catch {
      /* Optional preference. */
    }
  }
  const [limit, setLimit] = useState(40);
  const [detail, setDetail] = useState<Job | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  async function load() {
    setLoading(true);
    setError("");
    try {
      const result = await api<Job>(`/jobs/${encodeURIComponent(job.id)}`);
      if (mounted.current) setDetail(result);
    } catch (err) {
      if (mounted.current) setError(messageFor(err));
    } finally {
      if (mounted.current) setLoading(false);
    }
  }
  const rows = (detail?.results || []).filter(
    (row) =>
      !problemsOnly ||
      !["succeeded", "skipped"].includes(String(row.item_state ?? row.state)) ||
      ["no_match", "needs_review"].includes(String(row.state)),
  );
  return (
    <details
      className="job-results"
      onToggle={(event) => {
        if (event.currentTarget.open) void load();
      }}
    >
      <summary>Результаты по файлам</summary>
      {loading ? (
        <span className="loading">
          <LoaderCircle className="spin" size={16} />
          Загрузка результатов
        </span>
      ) : error ? (
        <ErrorNotice message={error} />
      ) : detail?.results?.length ? (
        <>
          <p className="muted small">
            Результаты отдельных попыток. Наличие результата не означает, что все теги найдены и
            подтверждены.
          </p>
          <label>
            <input
              type="checkbox"
              checked={problemsOnly}
              onChange={(event) => filterProblems(event.target.checked)}
            />{" "}
            Только требующие внимания
          </label>
          {rows.length === 0 && <p>Для этого фильтра результатов нет.</p>}
          <ul className="job-active-files">
            {rows.slice(0, limit).map((row, index) => {
              const id = typeof row.catalog_id === "string" ? row.catalog_id : "";
              const reason =
                typeof row.message === "string"
                  ? row.message
                  : typeof row.code === "string"
                    ? row.code
                    : "";
              return (
                <li key={id || index}>
                  <div>
                    <strong>
                      {String(
                        row.relative_path ||
                          (job.kind === "export_ready" ? "Снимок коллекции" : "Операция задания"),
                      )}
                    </strong>
                    <small>
                      {jobResultLabel(row)}
                      {reason ? " · " + reason : ""}
                    </small>
                  </div>
                  {id && onOpenTrack && (
                    <button className="button subtle" onClick={() => onOpenTrack(id)}>
                      Открыть запись
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
          {rows.length > limit && (
            <button className="button subtle" onClick={() => setLimit(limit + 40)}>
              Показать ещё
            </button>
          )}
          <button className="button subtle" onClick={() => void load()}>
            <RefreshCw size={15} />
            Обновить результаты
          </button>
        </>
      ) : (
        <p className="muted small">Результатов по отдельным файлам пока нет.</p>
      )}
    </details>
  );
}

export function JobsView({ jobs, refresh, onCancel, onOpenTrack }: Props) {
  const [selectedId, setSelectedId] = useState(
    () =>
      jobs.find((job) => job.id === rememberedJob())?.id ||
      jobs.find(isActiveJob)?.id ||
      jobs[0]?.id ||
      "",
  );
  const [manualActivity, setManualActivity] = useState(false);
  useBackLayer(manualActivity && !!selectedId, () => {
    setSelectedId("");
    setManualActivity(false);
  });
  const [feedState, setFeedState] = useState(() => emptyActivityFeed(selectedId));
  const { activity, events, connection, error } =
    feedState.jobId === selectedId ? feedState : emptyActivityFeed(selectedId);
  const [controlError, setControlError] = useState("");
  const [pending, setPending] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const refreshSelected = useRef<(() => Promise<void>) | null>(null);
  const selectionInitialized = useRef(jobs.length > 0);
  const currentRefresh = useRef(refresh);
  useEffect(() => {
    currentRefresh.current = refresh;
  }, [refresh]);
  useEffect(() => {
    if (selectedId) {
      try {
        sessionStorage.setItem("phonoteka-job-selection", selectedId);
      } catch {
        /* Optional browser storage. */
      }
    }
  }, [selectedId]);
  useEffect(() => {
    if (!selectionInitialized.current && jobs.length) {
      selectionInitialized.current = true;
      setSelectedId(
        jobs.find((job) => job.id === rememberedJob())?.id ||
          jobs.find(isActiveJob)?.id ||
          jobs[0].id,
      );
    }
  }, [jobs]);

  useEffect(() => {
    if (!selectedId) return;
    const feed = subscribeJobActivity(selectedId, setFeedState, () => {
      void currentRefresh.current().catch(() => undefined);
    });
    refreshSelected.current = feed.refresh;
    return () => {
      feed.stop();
      refreshSelected.current = null;
    };
  }, [selectedId]);

  const control = useCallback(
    async (job: Job, action: "pause" | "resume" | "cancel" | "retry-storage") => {
      setPending(job.id);
      setControlError("");
      try {
        if (action === "cancel") await onCancel(job.id);
        else
          await api(`/jobs/${encodeURIComponent(job.id)}/${action}`, {
            method: "POST",
          });
        await refresh();
        if (selectedId === job.id) await refreshSelected.current?.();
      } catch (err) {
        setControlError(reauthorizationMessage(err));
      } finally {
        setPending("");
      }
    },
    [onCancel, refresh, selectedId],
  );
  async function reauthorize(job: Job, scopes: string[]) {
    const request = reauthorizationRequest(job, scopes);
    if (!request) return;
    setPending(job.id);
    setControlError("");
    try {
      await api(`/jobs/${encodeURIComponent(job.id)}/reauthorize`, request);
      await refresh();
      if (selectedId === job.id) await refreshSelected.current?.();
    } catch (err) {
      setControlError(reauthorizationMessage(err));
    } finally {
      setPending("");
    }
  }
  async function reload() {
    setRefreshing(true);
    setControlError("");
    try {
      await refresh();
      await refreshSelected.current?.();
    } catch (err) {
      setControlError(messageFor(err));
    } finally {
      setRefreshing(false);
    }
  }
  const activeCount = jobs.filter(isActiveJob).length;
  return (
    <section className="panel jobs-panel jobs-live-panel">
      <div className="panel-heading">
        <div>
          <h2>Очередь обработки</h2>
          <p className="muted small">
            {activeCount ? `Активных задач: ${count(activeCount)}. ` : ""}
            Прогресс обновляется автоматически, события поступают в реальном времени.
          </p>
        </div>
        <button
          className="icon-button"
          aria-label="Обновить очередь"
          disabled={refreshing}
          onClick={() => void reload()}
        >
          <RefreshCw className={refreshing ? "spin" : ""} size={18} />
        </button>
      </div>
      <p className="job-attempts-note muted small">
        Процент показывает обработанные попытки. Найденные теги и результаты распознавания
        проверяйте в карточках файлов.
      </p>
      {controlError && (
        <div className="job-control-error">
          <ErrorNotice message={controlError} />
        </div>
      )}
      {!jobs.length ? (
        <div className="empty">
          <div className="icon-surface">
            <Activity size={30} />
          </div>
          <h3>Здесь пока тихо</h3>
          <p>После запуска сканирования или обработки здесь появятся задачи, прогресс и события.</p>
        </div>
      ) : (
        <div className="jobs-list">
          {jobs.map((original) => {
            const job = (activity?.job.id === original.id ? activity.job : original) as LiveJob;
            const active = isActiveJob(job);
            const tone = jobTone(job);
            const expanded = selectedId === job.id;
            const authorizationWaiting = needsJobAuthorization(job);
            const processed = job.processed ?? Math.min(job.total, job.completed + job.failed);
            const emptyScanDone =
              !!job.scan_inventory && job.total === 0 && job.state === "succeeded";
            const percent =
              job.total > 0
                ? Math.max(0, Math.min(100, Math.round((processed / job.total) * 100)))
                : emptyScanDone
                  ? 100
                  : 0;
            const Icon =
              tone === "cancelled"
                ? X
                : tone === "authorization"
                  ? ShieldCheck
                  : tone === "error"
                    ? CircleAlert
                    : tone === "paused"
                      ? Pause
                      : tone === "success"
                        ? CheckCheck
                        : tone === "waiting"
                          ? Clock3
                          : LoaderCircle;
            return (
              <article
                className={`job-card job-card--${tone} ${expanded ? "job-expanded" : ""}`}
                key={job.id}
              >
                <div className="job-top">
                  <div className="job-icon">
                    <Icon
                      className={
                        job.state === "running" &&
                        !authorizationWaiting &&
                        !job.pause_requested &&
                        !job.cancel_requested
                          ? "spin"
                          : ""
                      }
                      size={22}
                      aria-hidden="true"
                    />
                  </div>
                  <div className="job-title">
                    <h3>{jobNames[job.kind] || job.kind}</h3>
                    <time className="muted small" dateTime={job.created_at}>
                      {dateOf(job.created_at)}
                    </time>
                  </div>
                  <span className="badge job-status">
                    {job.cancel_requested && active
                      ? "Отмена запрошена"
                      : authorizationWaiting
                        ? jobStates.waiting_authorization
                        : active &&
                            jobStates[job.stage] &&
                            ["waiting_provider", "waiting_storage"].includes(job.stage)
                          ? jobStates[job.stage]
                          : jobStates[job.state] || job.state}
                  </span>
                  <div className="job-controls">
                    {active && job.stage === "waiting_storage" && (
                      <button
                        className="button subtle"
                        disabled={pending === job.id || job.cancel_requested}
                        onClick={() => void control(job, "retry-storage")}
                      >
                        <RefreshCw size={15} />
                        Проверить место
                      </button>
                    )}
                    {active &&
                      !authorizationWaiting &&
                      ![
                        "scan",
                        "export_ready",
                        "replaygain_album",
                        "release_audit",
                        "publish_sidecars",
                      ].includes(job.kind) && (
                        <button
                          className="button subtle"
                          disabled={
                            job.cancel_requested ||
                            (!!job.pause_requested && job.state !== "paused") ||
                            pending === job.id
                          }
                          onClick={() =>
                            void control(job, job.state === "paused" ? "resume" : "pause")
                          }
                        >
                          {job.state === "paused" ? <Play size={15} /> : <Pause size={15} />}
                          {job.state === "paused"
                            ? "Продолжить"
                            : job.pause_requested
                              ? "Ожидаем паузу"
                              : "Пауза"}
                        </button>
                      )}
                    {job.resume_remaining && (
                      <button
                        className="button subtle"
                        disabled={pending === job.id}
                        onClick={() => void control(job, "resume")}
                      >
                        <Play size={15} />
                        Продолжить оставшиеся файлы
                      </button>
                    )}
                    {(active || job.state === "interrupted") && (
                      <button
                        className="button subtle"
                        disabled={job.cancel_requested || pending === job.id}
                        onClick={() => void control(job, "cancel")}
                      >
                        <Square size={14} />
                        {job.state === "interrupted" ? "Отменить оставшиеся файлы" : "Отменить"}
                      </button>
                    )}
                  </div>
                </div>
                {job.resume_remaining && (
                  <p className="muted small">
                    Обработка продолжится с файлов, которые ещё не начали проверять. Начатые попытки
                    с неизвестным исходом будут отмечены для проверки.
                  </p>
                )}
                {job.scan_inventory && (
                  <p className="muted small">
                    {job.scan_inventory.mode === "incremental"
                      ? "Сканирование изменений"
                      : "Полное сканирование"}
                    {" · "}Найдено: {count(job.scan_inventory.discovered)}
                    {" · "}Без повторного чтения: {count(job.scan_inventory.unchanged)}
                  </p>
                )}
                <div className="job-progress-heading">
                  <strong className="job-percent">
                    {job.total || emptyScanDone ? `${percent}%` : active ? "-" : "0%"}
                  </strong>
                  <div>
                    <span>
                      {job.total
                        ? `${count(processed)} из ${count(job.total)} попыток`
                        : active
                          ? "Определяем объем работы"
                          : emptyScanDone
                            ? "Изменений для проверки нет"
                            : "Файлов для обработки нет"}
                    </span>
                    <small>
                      {count(Math.max(0, job.completed - (job.skipped || 0)))} выполнено ·{" "}
                      {job.skipped ? (
                        <>
                          {count(job.skipped)} без нового подтверждения · {count(job.failed)} ошибок
                        </>
                      ) : (
                        <>{count(job.failed)} ошибок или пропусков</>
                      )}
                    </small>
                  </div>
                  {active && (
                    <span className="job-eta">
                      <Clock3 size={14} aria-hidden="true" />
                      {etaText(job)}
                    </span>
                  )}
                </div>
                <progress
                  max={100}
                  value={job.total || !active ? percent : undefined}
                  aria-label={`Прогресс: ${jobNames[job.kind] || job.kind}`}
                  aria-valuetext={
                    job.total
                      ? `${percent}%, ${processed} из ${job.total} попыток`
                      : emptyScanDone
                        ? "Изменений для проверки нет, завершено"
                        : "Объем определяется"
                  }
                />
                <div className="job-current-action">
                  <Activity size={15} aria-hidden="true" />
                  <span>
                    {job.current_action ||
                      jobStates[job.stage] ||
                      jobStates[job.state] ||
                      "Подготовка"}
                    {job.active_count ? ` · файлов одновременно: ${job.active_count}` : ""}
                  </span>
                </div>
                {active && !authorizationWaiting && !!job.retry_at && (
                  <p className="muted small job-retry">
                    Автоматический повтор после{" "}
                    {dateOf(new Date(job.retry_at * 1000).toISOString())}. Выполненные попытки
                    сохраняются.
                  </p>
                )}
                {authorizationWaiting && (
                  <JobAuthorizationPanel
                    key={`${job.id}:${job.authorization?.version}`}
                    job={job}
                    pending={pending === job.id}
                    onGrant={(scopes) => {
                      void reauthorize(job, scopes);
                    }}
                  />
                )}
                {jobErrorMessage(job) &&
                  !authorizationWaiting &&
                  (job.error === "partial_scan" ? (
                    <p className="muted small job-retry">
                      Сканирование завершилось не полностью. Обработанные записи сохранены.
                    </p>
                  ) : (
                    <ErrorNotice message={jobErrorMessage(job)} />
                  ))}
                {job.cancel_requested && (
                  <p className="muted small job-retry">
                    Уже выполненные изменения сохраняются. Текущая операция с файлом завершается
                    безопасно.
                  </p>
                )}
                <button
                  className="button subtle job-activity-toggle"
                  aria-expanded={expanded}
                  aria-controls={`job-activity-${job.id}`}
                  onClick={() => {
                    setSelectedId(expanded ? "" : job.id);
                    setManualActivity(!expanded);
                  }}
                >
                  <ChevronDown className={expanded ? "is-expanded" : ""} size={17} />
                  {expanded ? "Скрыть действия и события" : "Действия и события"}
                </button>
                {expanded && (
                  <div className="job-activity" id={`job-activity-${job.id}`}>
                    {activity?.job.id === job.id && (
                      <details
                        className="workflow-job-details"
                        open={
                          activity.current_stages?.some((stage) => stage.no_progress_suspected) ||
                          undefined
                        }
                      >
                        <summary>
                          {activity.current_stages?.some((stage) => stage.no_progress_suspected)
                            ? "Возможная остановка прогресса - этапы и трассы"
                            : "Этапы обработки и трассы"}
                        </summary>
                        <ProcessingStages activity={activity} />
                      </details>
                    )}
                    <div className="job-activity-heading">
                      <h4>Текущие действия</h4>
                      <span className={`job-connection connection-${connection}`} role="status">
                        {connection === "idle" ? (
                          <CheckCheck size={14} />
                        ) : connection === "paused" ? (
                          <Pause size={14} />
                        ) : connection === "live" ? (
                          <Wifi size={14} />
                        ) : connection === "offline" ? (
                          <WifiOff size={14} />
                        ) : (
                          <LoaderCircle className="spin" size={14} />
                        )}
                        {connection === "idle"
                          ? "Снимок состояния"
                          : connection === "paused"
                            ? "Обновление приостановлено"
                            : connection === "live"
                              ? "В реальном времени"
                              : connection === "offline"
                                ? "Нет сети"
                                : connection === "connecting"
                                  ? "Подключение"
                                  : "Переподключение"}
                      </span>
                    </div>
                    {error && <ErrorNotice message={error} />}
                    {!activity && !error ? (
                      <p className="muted small">Загружаем состояние задачи...</p>
                    ) : activity?.active_items.length ? (
                      <ul className="job-active-files">
                        {activity.active_items.map((item, index) => (
                          <li key={`${item.track_id || item.filename}:${index}`}>
                            <FileAudio size={17} aria-hidden="true" />
                            <div>
                              <strong title={item.filename}>{item.filename}</strong>
                              {item.track_id && onOpenTrack && (
                                <button
                                  className="button subtle"
                                  onClick={() => onOpenTrack(item.track_id!)}
                                >
                                  Открыть запись
                                </button>
                              )}
                              <small>
                                {item.action}
                                {item.started_at ? ` · с ${timeOf(item.started_at)}` : ""}
                              </small>
                            </div>
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <p className="muted small job-no-active">
                        {active
                          ? job.current_action || "Ожидаем следующую операцию"
                          : "Активных операций нет"}
                      </p>
                    )}
                    {activity?.active_items_truncated && (
                      <p className="muted small">Показаны первые 100 активных файлов.</p>
                    )}
                    <ActivityLog key={job.id} events={events} />
                  </div>
                )}
                <JobResults job={job} onOpenTrack={onOpenTrack} />
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
