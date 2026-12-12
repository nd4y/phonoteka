import { Children, isValidElement } from "react";
import type { ComponentProps, ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { confirmedJob, RecoveryActions, recoveryRequest } from "./CollectionEvidence";

const report = { state: "succeeded", round: 2, recovery: true };
const search = {
  kind: "search" as const,
  token: "search-secret",
  tracks: 4,
  albums: 3,
  timings: 2,
  round: 2,
};
const changes = {
  kind: "changes" as const,
  tokens: { first: "field-a", second: "field-b" },
  albums: 2,
  covers: 1,
  round: 2,
};

function buttons(node: ReactNode): Array<() => void> {
  if (!isValidElement<{ children: ReactNode; onClick: () => void; disabled?: boolean }>(node))
    return [];
  if (node.type === "button") return node.props.disabled ? [] : [node.props.onClick];
  return Children.toArray(node.props.children).flatMap(buttons);
}

function controls(options: Partial<ComponentProps<typeof RecoveryActions>> = {}) {
  const onAction = vi.fn(),
    onDismiss = vi.fn();
  const tree = RecoveryActions({
    report,
    preview: null,
    busy: false,
    onAction,
    onDismiss,
    ...options,
  });
  return { html: renderToStaticMarkup(tree), clicks: buttons(tree), onAction, onDismiss };
}

describe("catalogue recovery", () => {
  it("binds a single artist exclusion to both the preview and the confirmed search", () => {
    const path = "/preparation/id/evidence";
    const artist = "Артист & группа? #1";
    expect(recoveryRequest(path, "  ").path).toBe(path + "/recovery");
    expect(recoveryRequest(path, " " + artist + " ").path).toBe(
      path + "/recovery?exclude_artist=" + encodeURIComponent(artist),
    );
    const request = recoveryRequest(path, artist, search);
    expect(request.path).toBe(path + "/recovery");
    expect(request.options?.method).toBe("POST");
    expect(JSON.parse(request.options!.body)).toEqual({
      token: search.token,
      round: search.round,
      exclude_artist: artist,
    });
  });

  it("exposes only a plan request before the first recovery", () => {
    const { html, clicks, onAction } = controls({ report: { state: "completed_with_errors" } });
    expect(html).toContain("Найти пропущенные данные");
    expect(html).not.toContain("Записать");
    expect(clicks).toHaveLength(1);
    clicks[0]();
    expect(onAction).toHaveBeenCalledWith("plan");
  });

  it("offers a preview, never direct application, after a completed recovery", () => {
    const { html, clicks, onAction } = controls();
    expect(html).toContain("Показать план повторного поиска текстов");
    expect(html).not.toContain("Найти пропущенные данные");
    expect(html).toContain("Проверить изменения альбомов и обложек");
    expect(html).not.toContain("Записать");
    clicks[0]();
    expect(onAction).toHaveBeenCalledWith("plan");
    clicks[1]();
    expect(onAction).toHaveBeenCalledWith("preview");
  });

  it("previews only failed lyrics searches and keeps limited results in review", () => {
    const preview = { ...search, albums: 0, timings: 4 };
    const { html, clicks, onAction } = controls({ preview });
    expect(html).toContain("Файлов для повторного поиска текстов - 4");
    expect(html).toContain("Прежний фильтр исполнителя сохранится");
    expect(html).toContain("Альбомы и обложки повторно не проверяются");
    expect(html).toContain("неполной выдачи LRCLIB доступны только для сверки");
    expect(html).toContain("Уточнить по каталогам (4)");
    expect(html).not.toContain("Записать");
    expect(onAction).not.toHaveBeenCalled();
    expect(controls({ preview, busy: true }).clicks).toHaveLength(0);
    clicks[0]();
    expect(onAction).toHaveBeenCalledWith("recover");
  });

  it("uses the unique track count, not the sum of overlapping search groups", () => {
    const { html, clicks, onAction } = controls({
      report: { ...report, recovery: false },
      preview: search,
    });
    expect(html).toContain("Уточнить по каталогам (4)");
    expect(html).toContain("Поиск не меняет файлы");
    expect(html).not.toContain(search.token);
    expect(onAction).not.toHaveBeenCalled();
    clicks[0]();
    expect(onAction).toHaveBeenCalledWith("recover");
  });

  it("blocks a retry if the preview includes albums or omits tracks from the timing count", () => {
    for (const preview of [
      { ...search, timings: 4 },
      { ...search, albums: 0 },
    ]) {
      const { html, clicks, onAction } = controls({ preview });
      expect(html).not.toContain("Уточнить по каталогам");
      clicks[0]();
      expect(onAction).toHaveBeenCalledWith("plan");
    }
  });

  it("requires explicit confirmation for the exact previewed fields", () => {
    const { html, clicks, onAction } = controls({ preview: changes });
    expect(html).toContain("Записать подтверждённые данные (2)");
    expect(html).toContain("Тексты и таймкоды останутся без изменений");
    expect(html).not.toContain("field-a");
    expect(onAction).not.toHaveBeenCalled();
    clicks[0]();
    expect(onAction).toHaveBeenCalledWith("apply");
    expect(confirmedJob(changes.tokens)).toEqual({
      kind: "apply",
      track_ids: ["first", "second"],
      params: {
        acceptance_mode: "confirmed_fields",
        field_tokens: changes.tokens,
        publish_confirmed: true,
      },
    });
  });

  it("does not expose actions while the report is running or the request is busy", () => {
    for (const state of ["idle", "queued", "running", "failed", "cancelled"]) {
      expect(controls({ report: { ...report, state }, preview: changes }).html).toBe("");
    }
    expect(controls({ busy: true, preview: changes }).clicks).toEqual([]);
  });

  it("discards stale search and write previews", () => {
    for (const preview of [changes, search]) {
      const { html } = controls({ report: { ...report, round: 3 }, preview });
      expect(html).not.toContain("Записать");
      expect(html).not.toContain("Уточнить по каталогам");
      expect(html).toContain("Показать план повторного поиска текстов");
    }
    expect(
      controls({ report: { ...report, recovery: false }, preview: changes }).html,
    ).not.toContain("Записать");
  });

  it("offers dismissal only when nothing is eligible", () => {
    for (const preview of [
      { ...changes, tokens: {}, albums: 0, covers: 0 },
      { ...search, tracks: 0, albums: 0, timings: 0 },
    ]) {
      const { html, clicks, onAction, onDismiss } = controls({ preview });
      if (preview.kind === "search") {
        expect(html).toContain("Файлов для повторного поиска текстов сейчас нет");
      }
      expect(html).toContain("Закрыть");
      expect(clicks).toHaveLength(1);
      clicks[0]();
      expect(onDismiss).toHaveBeenCalledOnce();
      expect(onAction).not.toHaveBeenCalled();
    }
  });
});
