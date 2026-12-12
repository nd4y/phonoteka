import { useRef, useState } from "react";
import { api, messageFor, requestId } from "./api";
import { useForegroundRefresh } from "./foregroundActivity";

const groups = {
  timing: "Таймкоды",
  instrumental: "Возможные инструменталы",
  cover: "Обложки издания",
};
type Group = keyof typeof groups;
type Line = {
  line: number;
  reference_ms: number | null;
  matched_ms: number | null;
  delta_ms: number | null;
  words: number;
  matched_words: number;
};
type Item = {
  track_id: string;
  file: string;
  outcome: string;
  code?: string;
  recovery_code?: string;
  timing?: { anchored?: number; lines?: number; offset_ms?: number | null; line_details?: Line[] };
};
type Report = {
  state: string;
  stage?: string;
  round?: number;
  recovery?: boolean;
  retryable?: number;
  retry_at?: number;
  total?: number;
  completed?: number;
  failed?: number;
  counts: Partial<Record<Group, Record<string, number>>>;
  items: Item[];
};
const labels: Record<string, string> = {
  consistent: "Все строки совпадают в пределах 0,5 с",
  constant_offset: "Постоянный сдвиг времени",
  partial: "Подтверждена часть строк",
  no_anchors: "Ни одна строка не привязана",
  timing_disagreement: "Время строк расходится",
  checked_empty: "ASR не вернул слова",
  blocked: "Нет пригодной разметки",
  source_restricted: "Использование данных ограничено",
  reference_unavailable: "Нет доступного эталонного текста",
  asr_unavailable: "Нет расшифровки этой версии",
  identity_unknown: "Исполнение не установлено",
  identity_conflict: "Каталог указывает на другое исполнение",
  no_performance_evidence: "Каталог не подтвердил инструментальную версию",
  vocal_credit: "Каталог указывает вокалиста",
  instrumental_confirmed: "Инструментальная версия подтверждена",
  vocal_evidence: "Найден текст или вокал",
  front_found: "Найдена обложка подтверждённого издания",
  edition_candidate: "Найдено издание для ручной проверки",
  album_found: "Альбом подтверждён, подходящей обложки нет",
  no_synced_lyrics: "Источник не вернул текст с таймкодами",
  metadata_mismatch: "Данные записи или длительность не совпадают",
  invalid_reference: "Разметку текста не удалось прочитать",
  instrumental_reference: "Источник считает эту версию инструментальной",
  reference_missing: "Источник не вернул текст для этой записи",
  reference_conflict: "Источники дают противоречивые сведения о тексте",
  reference_found: "Найден текст для проверки по аудио",
  edition_unconfirmed: "Издание не установлено",
  no_front: "Нет лицевой обложки",
  invalid_cover: "Изображение из каталога не удалось прочитать",
  cover_conflict: "Найдены разные обложки",
  field_locked: "Поле закреплено",
  source_unavailable: "Не удалось получить полный ответ источника",
  incomplete_search: "Источник вернул неполные результаты поиска",
  search_truncated: "LRCLIB заполнил страницу результатов. В каталоге могут быть и другие версии.",
  limited_reference: "В неполной выдаче найден текст для сверки",
  limited_search: "Среди показанных вариантов нет точного совпадения",
  source_disabled: "Внешний поиск выключен",
  edition_changed: "Издание изменилось",
  evidence_changed: "Данные изменились",
  candidate_limit: "Достигнут лимит вариантов",
  no_evidence: "Недостаточно данных",
};
const time = (ms: number | null) =>
  ms == null ? "—" : (ms / 1000).toLocaleString("ru-RU", { maximumFractionDigits: 3 }) + " с";
function checkedFiles(report: Report, group: Group) {
  return Object.values(report.counts[group] || {}).reduce((sum, count) => sum + count, 0);
}
type Plan = {
  token: string;
  tracks: number;
  albums: number;
  timings: number;
  round: number;
};
type Changes = {
  tokens: Record<string, string>;
  albums: number;
  covers: number;
};
type Preview = ({ kind: "search" } & Plan) | ({ kind: "changes"; round: number } & Changes);
type RecoveryAction = "plan" | "recover" | "preview" | "apply";
type Action = RecoveryAction | "check" | "cover" | "retry";

export function recoveryRequest(
  base: string,
  exclude: string,
  plan?: Pick<Plan, "token" | "round">,
) {
  const artist = exclude.trim();
  const path = base + "/recovery";
  if (plan) {
    return {
      path,
      options: {
        method: "POST",
        body: JSON.stringify({ token: plan.token, round: plan.round, exclude_artist: artist }),
      },
    };
  }
  return { path: path + (artist ? "?exclude_artist=" + encodeURIComponent(artist) : "") };
}

export function confirmedJob(tokens: Changes["tokens"]) {
  return {
    kind: "apply",
    track_ids: Object.keys(tokens),
    params: {
      acceptance_mode: "confirmed_fields",
      field_tokens: tokens,
      publish_confirmed: true,
    },
  };
}

function settled(report: Pick<Report, "state">) {
  return ["succeeded", "completed_with_errors"].includes(report.state);
}

function currentPlan(report: Pick<Report, "round" | "recovery">, plan: Preview) {
  if (plan.round !== (report.round ?? 0)) return false;
  if (plan.kind === "changes") return !!report.recovery;
  return !report.recovery || (plan.albums === 0 && plan.timings === plan.tracks);
}

function searchSummary(plan: Plan, retry: boolean) {
  if (retry) {
    if (!plan.tracks) return "Файлов для повторного поиска текстов сейчас нет.";
    return (
      <>
        Файлов для повторного поиска текстов - {plan.tracks}. Проверим только неудачные запросы.
        Прежний фильтр исполнителя сохранится. Альбомы и обложки повторно не проверяются. Варианты
        из неполной выдачи LRCLIB доступны только для сверки. Поиск не меняет файлы.
      </>
    );
  }
  if (!plan.tracks) return "Дополнительных проверок по каталогам сейчас нет.";
  return (
    <>
      Всего файлов для уточнения - {plan.tracks}. Альбомы и обложки - {plan.albums}, таймкоды -{" "}
      {plan.timings}. Один файл может входить в обе группы. Поиск не меняет файлы.
    </>
  );
}

export function RecoveryActions({
  report,
  preview,
  busy,
  onAction,
  onDismiss,
}: {
  report: Pick<Report, "state" | "round" | "recovery">;
  preview: Preview | null;
  busy: boolean;
  onAction: (action: RecoveryAction) => void;
  onDismiss: () => void;
}) {
  if (!settled(report)) return null;
  const plan = preview && currentPlan(report, preview) ? preview : null;
  if (plan) {
    const count = plan.kind === "search" ? plan.tracks : Object.keys(plan.tokens).length;
    return (
      <div>
        <p role="status">
          {plan.kind === "search" ? (
            searchSummary(plan, !!report.recovery)
          ) : count ? (
            <>
              Файлов к записи - {count}. Альбомы - {plan.albums}, обложки - {plan.covers}. После
              записи Фонотека отправит в готовую коллекцию версии, прошедшие проверку. Тексты и
              таймкоды останутся без изменений.
            </>
          ) : (
            "Новых подтверждённых альбомов и обложек для записи нет."
          )}
        </p>
        <div className="button-row">
          {count > 0 && (
            <button
              className="button primary"
              disabled={busy}
              onClick={() => onAction(plan.kind === "search" ? "recover" : "apply")}
            >
              {plan.kind === "search" ? "Уточнить по каталогам" : "Записать подтверждённые данные"}{" "}
              ({count})
            </button>
          )}
          <button className="button secondary" disabled={busy} onClick={onDismiss}>
            {count ? "Отмена" : "Закрыть"}
          </button>
        </div>
      </div>
    );
  }
  return (
    <div className="button-row">
      <button className="button secondary" disabled={busy} onClick={() => onAction("plan")}>
        {report.recovery ? "Показать план повторного поиска текстов" : "Найти пропущенные данные"}
      </button>
      {report.recovery && (
        <button className="button secondary" disabled={busy} onClick={() => onAction("preview")}>
          Проверить изменения альбомов и обложек
        </button>
      )}
    </div>
  );
}

export function CollectionEvidence({ id }: { id: string }) {
  const [group, setGroup] = useState<Group>("timing");
  const [offset, setOffset] = useState(0);
  const [report, setReport] = useState<Report | null>(null);
  const [page, setPage] = useState("");
  const [cycle, refresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [excludeArtist, setExcludeArtist] = useState("");
  const applyKeys = useRef(new Map<string, string>());
  const base = "/preparation/" + encodeURIComponent(id) + "/evidence";
  const pageKey = `${base}/${group}/${offset}/${cycle}`;
  const currentPage = page === pageKey;
  useForegroundRefresh(
    async (signal) => {
      try {
        const next = await api<Report>(base + "?group=" + group + "&offset=" + offset, {
          signal,
        });
        if (signal.aborted) return;
        setReport(next);
        setPage(pageKey);
        setPreview((previous) =>
          settled(next) && previous && currentPlan(next, previous) ? previous : null,
        );
        setError("");
      } catch (e) {
        if (!signal.aborted) {
          setPreview(null);
          setError(messageFor(e));
        }
        throw e;
      }
    },
    pageKey,
    () => !!report && ["running", "queued"].includes(report.state) && !error,
  );
  async function act(action: Action = "check") {
    if (!report || !currentPage || busy || error) return;
    const round = report.round ?? 0;
    const artist = report.recovery ? "" : excludeArtist;
    if (action !== "check" && !settled(report)) return;
    setBusy(true);
    setError("");
    setReceipt("");
    setPreview(null);
    try {
      if (action === "plan") {
        const response = await api<Plan>(recoveryRequest(base, artist).path);
        const plan: Preview = { ...response, kind: "search" };
        if (!currentPlan(report, plan)) {
          setReceipt("Список изменился. После обновления снова запросите план.");
          refresh((v) => v + 1);
          return;
        }
        if (plan.tracks && !plan.token) throw new Error("План поиска устарел. Обновите данные.");
        setPreview(plan);
        return;
      }
      if (action === "preview") {
        if (!report.recovery) return;
        const changes = await api<Changes>(base + "/recovered");
        setPreview({ ...changes, kind: "changes", round });
        return;
      }
      if (action === "recover") {
        if (preview?.kind !== "search" || !currentPlan(report, preview) || !preview.tracks) return;
        const request = recoveryRequest(base, artist, preview);
        await api(request.path, request.options);
        if (report.recovery) setGroup("timing");
      } else if (action === "apply" || action === "cover") {
        let tokens: Changes["tokens"];
        if (action === "cover") {
          if (report.recovery) return;
          tokens = (await api<Pick<Changes, "tokens">>(base + "/covers")).tokens;
        } else {
          if (!report.recovery || preview?.kind !== "changes" || preview.round !== round) return;
          tokens = preview.tokens;
        }
        const job = confirmedJob(tokens);
        if (job.track_ids.length) {
          const body = JSON.stringify(job);
          if (!applyKeys.current.has(body)) applyKeys.current.set(body, requestId());
          await api("/jobs", {
            method: "POST",
            headers: { "Idempotency-Key": applyKeys.current.get(body)! },
            body,
          });
          setReceipt(
            "Файлов отправлено на запись - " +
              job.track_ids.length +
              ". Следите за результатом в разделе «Обработка».",
          );
        } else setReceipt("Подтверждённых обложек для записи сейчас нет.");
      } else if (action === "retry") {
        await api(base + "/retry?expected_round=" + round, { method: "POST" });
      } else if (action === "check" && report.state === "idle") {
        await api(base, { method: "POST" });
      }
      setOffset(0);
      refresh((v) => v + 1);
    } catch (e) {
      setError(messageFor(e));
    } finally {
      setBusy(false);
    }
  }
  const counts = report?.counts[group] || {};
  const disabled = busy || !currentPage || !!error;
  const total = report ? checkedFiles(report, group) : 0;
  return (
    <section className="card" aria-label="Проверка недостающих данных">
      <h3>Проверка недостающих данных</h3>
      {(!report || report.state === "idle") && (
        <p>
          Сверьте строки с аудио, проверьте инструментальные версии и найдите обложки подтверждённых
          изданий.
        </p>
      )}
      {report?.state === "idle" && (
        <button className="button primary" disabled={disabled} onClick={() => void act()}>
          Проверить недостающие данные
        </button>
      )}
      {report && report.state !== "idle" && (
        <>
          <p>
            Проверено файлов: {(report.completed || 0) + (report.failed || 0)} из {report.total}.
            Ошибок: {report.failed || 0}.
          </p>
          {report.state === "queued" && <p role="status">Проверка в очереди.</p>}
          {report.stage === "waiting_provider" && !!report.retry_at && (
            <p>
              Источник попросил паузу. Проверка продолжится после{" "}
              {new Date(report.retry_at * 1000).toLocaleTimeString("ru-RU")}.
            </p>
          )}
          {settled(report) && !report.recovery && (
            <label>
              Исключить исполнителя
              <input
                type="text"
                placeholder="Одно имя для нового поиска (необязательно)"
                value={excludeArtist}
                disabled={disabled}
                onChange={(e) => {
                  setExcludeArtist(e.target.value);
                  setPreview(null);
                  setReceipt("");
                }}
              />
            </label>
          )}
          <RecoveryActions
            report={report}
            preview={preview}
            busy={disabled}
            onAction={(action) => void act(action)}
            onDismiss={() => setPreview(null)}
          />
          {busy && <p role="status">Жду ответа сервера…</p>}
          {receipt && <p role="status">{receipt}</p>}
          {settled(report) && !!report.retryable && !preview && (
            <button
              className="button secondary"
              disabled={disabled}
              onClick={() => void act("retry")}
            >
              Повторить незавершённые проверки ({report.retryable})
            </button>
          )}
          <div className="button-row">
            {(Object.keys(groups) as Group[]).map((g) => (
              <button
                key={g}
                className={"button " + (g === group ? "primary" : "secondary")}
                aria-pressed={g === group}
                disabled={busy}
                onClick={() => {
                  setOffset(0);
                  setGroup(g);
                }}
              >
                {groups[g]} · {checkedFiles(report, g)}
              </button>
            ))}
          </div>
          <p>Песня может попасть в несколько разделов. Общий счётчик учитывает её один раз.</p>
          {group === "timing" && (
            <p>
              Варианты из неполной выдачи LRCLIB доступны только для сверки. Даже при совпадении
              всех строк Фонотека не записывает таймкоды в файлы.
            </p>
          )}
          <p>
            {Object.entries(counts)
              .map(([k, n]) => (labels[k] || k) + " · " + n)
              .join(" / ") || "Пока нет результатов"}
          </p>
          {group === "cover" &&
            !!counts.front_found &&
            !report.recovery &&
            !preview &&
            settled(report) && (
              <button
                className="button secondary"
                disabled={disabled}
                onClick={() => void act("cover")}
              >
                Записать подтверждённые обложки
              </button>
            )}
          {!currentPage && !error && <p role="status">Загружаю список…</p>}
          {(currentPage ? report.items : []).map((item) => (
            <details key={item.track_id}>
              <summary>
                {item.file} · {labels[item.outcome] || item.outcome}
              </summary>
              {item.code && <p>{labels[item.code] || item.code}</p>}
              {item.recovery_code && (
                <p>
                  Прежний результат сохранён.{" "}
                  {labels[item.recovery_code] || "Новое совпадение не подтверждено."}
                </p>
              )}
              {item.timing?.line_details && (
                <>
                  <p>
                    Сопоставлено строк: {item.timing.anchored} из {item.timing.lines}. Медианный
                    сдвиг: {time(item.timing.offset_ms ?? null)}.
                  </p>
                  <table>
                    <thead>
                      <tr>
                        <th>Строка</th>
                        <th>Слов совпало</th>
                        <th>В тексте</th>
                        <th>В аудио</th>
                        <th>Разница</th>
                      </tr>
                    </thead>
                    <tbody>
                      {item.timing.line_details.map((l) => (
                        <tr key={l.line}>
                          <td>{l.line}</td>
                          <td>
                            {l.matched_words} / {l.words}
                          </td>
                          <td>{time(l.reference_ms)}</td>
                          <td>{time(l.matched_ms)}</td>
                          <td>{time(l.delta_ms)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </>
              )}
            </details>
          ))}
          <div className="button-row">
            {offset > 0 && (
              <button
                className="button secondary"
                disabled={busy}
                onClick={() => setOffset((v) => v - 20)}
              >
                Предыдущие
              </button>
            )}
            {offset + 20 < total && (
              <button
                className="button secondary"
                disabled={busy}
                onClick={() => setOffset((v) => v + 20)}
              >
                Следующие
              </button>
            )}
          </div>
        </>
      )}
      {error && (
        <p role="alert">
          {error} <button onClick={() => refresh((v) => v + 1)}>Обновить</button>
        </p>
      )}
    </section>
  );
}
