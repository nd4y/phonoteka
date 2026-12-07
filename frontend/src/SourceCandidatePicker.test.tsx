import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import {
  previewExclusions,
  SourceCandidatePicker,
  SourceSelectionComparison,
  type SelectionPreview,
} from "./SourceCandidatePicker";
import { chooseCandidate, groupCandidates, lyricsSummary } from "./sourceCandidates";
import type { Candidate, Track } from "./types";

const candidates: Candidate[] = [
  {
    id: "mb",
    kind: "metadata",
    provider: "musicbrainz",
    tags: { title: "Song", album: "Studio" },
    duration: 180,
    match: {
      state: "candidate",
      reasons: ["duration_differs"],
      duration_delta: 15,
    },
  },
  {
    id: "shazam",
    kind: "metadata",
    provider: "shazam",
    tags: { title: "Song", album: "Live" },
    match: { state: "candidate", reasons: ["recording_version_unverified"] },
  },
  {
    id: "lyrics",
    kind: "lyrics",
    provider: "lrclib",
    title: "Song",
    plain_lyrics: "One\nTwo",
    match: { state: "candidate", reasons: [] },
  },
];
const track: Track = {
  id: "demo",
  sha256: "a",
  revision: "a",
  format: "mp3",
  relative_path: "demo.mp3",
  tags: { title: "Song", artist: "Artist" },
  has_art: false,
  status: "ready",
  can_write: true,
  analysis: {
    input_sha256: "a",
    query_source: "embedded",
    state: "candidate",
    sources: [],
    candidates,
  },
};

const spellingPreview: SelectionPreview = {
  preview_revision: "first",
  blocked_fields: [],
  omitted_fields: [],
  replaces_proposal: false,
  fields: [
    {
      field: "title",
      before: ["Название — уточнение"],
      after: "Название - уточнение",
      changed: true,
      preserve_by_default: true,
      source: { provider: "musicbrainz", candidate_id: "mb" },
    },
    {
      field: "cover",
      before: false,
      after: true,
      changed: true,
      source: { provider: "coverartarchive", candidate_id: "cover" },
    },
  ],
};

describe("source selection decisions", () => {
  it("identifies cover editions using public release details and the embedded release ID", () => {
    const cover = {
      id: "cover",
      kind: "cover",
      provider: "coverartarchive",
      release_id: "edition-one",
      match: { state: "needs_review", reasons: ["confirm_release"] },
    };
    const html = renderToStaticMarkup(
      <SourceCandidatePicker
        track={{
          ...track,
          tags: { ...track.tags, musicbrainz_albumid: "EDITION-ONE" },
          analysis: {
            ...track.analysis!,
            candidates: [
              {
                ...candidates[0],
                releases: [
                  { id: "edition-one", title: "Studio deluxe", date: "2024-10-01", country: "GB" },
                ],
              },
              cover,
              { ...cover, id: "another-cover", release_id: "edition-two" },
            ],
          },
        }}
        changed={false}
        onRefresh={() => {}}
      />,
    );
    expect(html).toContain("Studio deluxe");
    expect(html).toContain("2024-10-01 · GB");
    expect(html).toContain("ID издания совпадает с тегом файла.");
    expect(html).toContain("edition-two");
    expect(html).toContain("Проверьте релиз");
  });
  it("distinguishes same-title releases in the choice without a track-duration placeholder", () => {
    const edition = (id: string): Candidate => ({
      id: `mb-release:${id}`,
      provider: "musicbrainz",
      kind: "release",
      tags: { album: "Studio deluxe", date: "2024-10-01" },
      release_id: id,
      match: { state: "needs_review", reasons: ["confirm_release"] },
    });
    const first = "12345678-1234-4234-8234-123456789abc";
    const second = "87654321-1234-4234-8234-123456789abc";
    const html = renderToStaticMarkup(
      <SourceCandidatePicker
        track={{
          ...track,
          analysis: {
            ...track.analysis!,
            candidates: [
              {
                ...candidates[0],
                releases: [
                  { id: first, title: "Studio deluxe", date: "2024-10-01", country: "GB" },
                ],
              },
              edition(first),
              edition(second),
            ],
          },
        }}
        changed={false}
        onRefresh={() => {}}
      />,
    );
    expect(html).toContain("2024-10-01 · GB · ID 12345678");
    expect(html).toContain("2024-10-01 · ID 87654321");
    expect(html).not.toContain("Длительность</dt><dd>Не указана");
  });
  it("separates purposes without hiding competing versions or implying plain text has timing", () => {
    expect(groupCandidates(candidates).map((g) => [g.kind, g.candidates.length])).toEqual([
      ["metadata", 2],
      ["lyrics", 1],
    ]);
    const html = renderToStaticMarkup(
      <SourceCandidatePicker track={track} changed={false} onRefresh={() => {}} />,
    );
    for (const value of [
      "Теги песни",
      "Текст песни",
      "Studio",
      "Live",
      "3:00",
      "разница 15.0 с",
      "Без таймкодов",
      "Сравнить изменения",
    ])
      expect(html).toContain(value);
    expect(html).not.toContain('type="checkbox"');
    expect(html).not.toContain("Сохранить как предложение");
    expect(html).toContain("версия и альбом не подтверждены");
  });
  it("replacing a metadata choice preserves the chosen text, while skipping only removes that group", () => {
    expect(chooseCandidate(["mb", "lyrics"], candidates, "metadata", "shazam")).toEqual([
      "lyrics",
      "shazam",
    ]);
    expect(chooseCandidate(["mb", "lyrics"], candidates, "metadata")).toEqual(["lyrics"]);
  });
  it("shows actual source priority result, omitted fields and replacement of the whole prior draft", () => {
    const html = renderToStaticMarkup(
      <SourceSelectionComparison
        excluded={["album"]}
        disabled={false}
        onToggle={() => {}}
        preview={{
          preview_revision: "x",
          blocked_fields: ["title"],
          omitted_fields: ["lrc"],
          replaces_proposal: true,
          fields: [
            {
              field: "album",
              before: "Before",
              after: "After",
              changed: true,
              source: { provider: "musicbrainz" },
            },
          ],
        }}
      />,
    );
    for (const value of [
      "Before",
      "After",
      "MusicBrainz",
      "Закреплены и сохранятся",
      "Не войдут в предложение",
      "заменит текущее предложение целиком",
      'type="checkbox"',
    ])
      expect(html).toContain(value);
    expect(html).not.toContain('checked=""');
  });
  it("keeps embedded spelling by default and shows an explicitly included source spelling", () => {
    const preview = { ...spellingPreview, fields: [spellingPreview.fields[0]] };
    expect(previewExclusions(preview)).toEqual(["title"]);
    const renderPreview = (excluded: string[]) =>
      renderToStaticMarkup(
        <SourceSelectionComparison
          preview={preview}
          excluded={excluded}
          disabled={false}
          onToggle={() => {}}
        />,
      );
    expect(renderPreview(["title"])).toContain("Сохраняем написание из файла.");
    expect(renderPreview(["title"])).toContain("Чтобы включить поле в предложение, отметьте его.");
    expect(renderPreview(["title"])).not.toContain('checked=""');
    expect(renderPreview([])).toContain('checked=""');
    expect(renderPreview([])).not.toContain("Сохраняем написание из файла.");
  });
  it("uses a fresh default only if the compared field changed", () => {
    expect(previewExclusions(spellingPreview)).toEqual(["title"]);
    const previous = { preview: spellingPreview, excluded: ["cover"] };
    expect(previewExclusions(spellingPreview, previous)).toEqual(["cover"]);

    const [title, cover] = spellingPreview.fields;
    const alternateCover = {
      ...spellingPreview,
      preview_revision: "alternate-cover",
      fields: [title, { ...cover, source: { ...cover.source, candidate_id: "different-cover" } }],
    };
    expect(previewExclusions(alternateCover, previous)).toEqual([]);
    const alternateTitle = {
      ...spellingPreview,
      preview_revision: "alternate-title",
      fields: [{ ...title, after: "НАЗВАНИЕ - УТОЧНЕНИЕ" }, cover],
    };
    expect(previewExclusions(alternateTitle, previous)).toEqual(["title", "cover"]);
  });
  it("distinguishes mixed timing from a complete timed text", () => {
    expect(lyricsSummary("[00:01]One\nTwo")).toContain("Часть строк");
    expect(lyricsSummary("[ar:Artist]\n[00:01]One\n[00:03]Two")).toBe("С таймкодами · строк: 2");
  });
  it("disables choices for stale analysis or unsaved edits", () => {
    const html = renderToStaticMarkup(
      <SourceCandidatePicker
        track={{ ...track, analysis: { ...track.analysis!, stale: true } }}
        changed={false}
        onRefresh={() => {}}
      />,
    );
    expect(html).toContain('class="source-group" disabled=""');
  });
});
