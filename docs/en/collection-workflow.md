# From a folder to organized music

Phonoteka refreshes once when you return to the tab. It keeps updating while a job can advance without a manual decision. Confirmed publications are delivered to Music on the next publication revision check. Health checks continue when the application is idle.

A catalog cooldown pauses affected checks until the service permits the next request. To revisit an older completed report, use the retry button. It keeps finished results and requests an expired lyric reference by its saved source ID when the current policy permits this.

In the completed folder report, start the missing-data check. The lyrics tab shows each reference time, audio anchor and signed difference. Instrumental checks compare the recording identity with explicit MusicBrainz performance information. The cover check searches for an approved front for the verified release in the library and Cover Art Archive. Use the confirmed-cover action to commit eligible files. Partial matches stay in the report.

Each tab shows its own file count. A song missing artwork and timed lyrics can appear in both the release cover and timing tabs. The overall progress counts that file once. You can read its timing result even if its cover search is inconclusive.

## Catalog export

In Ready files, **New snapshot: Artist / Album / Track folders** controls the next snapshot. It is enabled initially; deselect it to keep Ready paths. Existing snapshots retain their own layout until a new one succeeds. The API accepts `params.layout: "artist_album"` for `export_ready`; omitted values keep the compatible `source` layout.

Catalog folders use album artist (or artist), album, disc/track numbers when present, and title. Missing artist or album produces an `Unknown Artist` or `Unknown Album` folder; missing title uses the source filename. These labels do not fill tags or claim recognition. Case, Unicode, reserved characters and long names are normalized for portable paths. Collisions receive stable suffixes instead of overwriting or merging unrelated folders. The manifest records `source_path` alongside each new path and checksum.

Only accepted, current Ready revisions enter the snapshot. LRC files stay beside their audio; registered cover sidecars use a matching `.cover.jpg` or `.cover.png` name. Shared cover content may be copied for each track while retaining all source permissions and provenance. The ZIP and playlist use the new names. Work, Ready and original audio are not renamed. Profile exceptions remain in the manifest; folder organization is not a claim of complete metadata, listening acceptance or device verification.

## Review and delivery

When a search, filter or page changes, the previous results remain visible while the next list loads. Wait until the rows are enabled before opening a file. The draft confirmation includes the file path, which distinguishes recordings with the same title and artist.

The Ready panel shows that it is checking files while it prepares the plan. After you confirm the list, it shows when the job is being submitted, followed by the publication status and saved file count. Wait for the final count before opening the next record. If only some files were saved, check the reasons in **Processing** and use the updated plan for the remaining revisions.

Use the accepted revisions waiting for publication filter to batch the files still awaiting separate delivery. A retained source without a Ready revision stays in the full plan. The waiting filter drops it only when every derivative from the current source revision has a current Ready publication. A damaged source may still require replacement with a complete recording.

Short SQLite contention can delay a publication checkpoint. The worker retries saving that checkpoint with the same result. If the job still stops, use its per-file receipts before preparing a new plan.

Preparation and the pending-files search include expired provider matches whose content is no longer available. A historical successful search does not make those files ready for review. Current usable results and completed searches without matches are reused. Provider permissions still apply to each new request.

The four main sections are **Overview**, **Collection**, **Processing**, and **Ready files**. Settings are in the left menu above the account button. Help opens guided setup. Previously saved navigation, filters, and scroll positions remain available after refresh.

1. **Overview** suggests the next action. Its result count refers to current audio revisions already published into the output collection. CUE documents are separate. Empty or unknown totals never imply 100% completion. Proposal, error, and missing-data counts may overlap.
2. Search or use quick filters in **Collection**. Bulk operations are disclosed separately. Opening a record does not replace the playing audio. **Listen to this record** explicitly selects playback; player previous/next controls change playback independently of the editor.
3. Compare each field as **In file / To be written**. A current proposal initially shows changed fields; all fields can be revealed. Keeping the original value updates the draft. **Save draft** saves a proposal without writing the audio file.
4. **Write and next** queues a saved proposal and opens the next record only after a confirmed successful file write. Errors, cancellation, and unknown outcomes keep the editor open. A pending task can be checked in Processing or checked again without resubmission. Unsaved edits must be saved first; **Skip and next** does not change the file. Check the outcome in **Processing**. Page boundaries load the next catalog page and the end of the list is explicit.
5. **Sources** contains search, YouTube, and optional fingerprint, ASR, and loudness tools. No match does not prove an absence of vocals or prevent manual editing. Lyrics acceptance, field locks, publication, and recovery remain in separate disclosures below the editor.
6. **Processing** shows state, percentage of processed attempts, ETA, and the current action. A completed task does not establish metadata correctness. Event logs expand on demand; live updates, job controls, and trace links remain available.
7. Open the publication plan under **Ready files**. Blocked entries show reasons and a link to the record. Preview eligible revisions on the current page and confirm the selection. Once published, prepare a snapshot and download the collection ZIP. Extract it on the phone and add the folder in Poweramp. Copy receipts and playback verification are separate actions.

At the start of guided setup, select a directory inside the installed music mount and the desired quality profile. The one-time preparation scans, recognizes and searches for metadata. Disabled providers are skipped. The server retains progress across reloads. Open the resulting folder queue to review the files. Work-file writes, profile acceptance and publication each require an explicit action.

Collection, Ready files, and the editor queue display an opening indicator beside the requested record. If the server is slow, you can select another row or change the filter. The latest action takes precedence.

If the list takes more than 25 seconds to load, select **Retry** beside the search. This reloads the current page with its existing filters. A new search cancels the previous request.

On narrow screens, each field retains its before/after pair, and write controls sit above the compact player. Back dismisses an open disclosure or the Sources tab before returning through application actions. Unsaved-change protection remains in place.

The guide labels its input/output path example as illustrative, not a real rename result. This UI release does not alter available sources, formats, quality profiles, provider permissions, or the tracing architecture.

The **Saved proposals** counter counts current proposals only. Its shortcut opens the entire review queue, including records with errors or conflicts; the queue can therefore contain more records than the counter. In **Ready files**, an empty collection directs you to review records and publish them through the existing plan. An empty search instead suggests changing the query; neither state asks you to rescan the working collection.

## Record review and activity log

Settings are in the left menu above the account, or in the bottom navigation on phones. Interface labels are neutral; access control and operation restrictions are unchanged.

Review shows three steps: find data, review, write. One main button offers the next action: find/select data, save an edited draft, fix lyrics, or write a saved proposal and continue. Saving a draft does not modify audio. An unconfirmed recording version, conflict or validation error can still block writing. Use audio recognition for an unknown song and catalogue search when artist and title are known. Additional operations remain available in expandable sections.

An expanded job shows the latest 200 loaded events. Search matches message, filename, code and provider; the problems filter includes failures and authorization waits. Pausing scrolling freezes the visible window for reading while processing and event reception continue. Jumping to latest resumes the live display. Search and filter changes pause scrolling. These controls do not search the complete server history.

The Review lyrics action focuses and reveals the line editor. Normal navigation and reload retain their existing position restoration; returning from the initial source search takes one Back action.

## Decoder failures and alignment

Strict verification checks both FFmpeg's exit code and error-level diagnostics. A decoding error cannot pass verification just because FFmpeg exits with code 0; ordinary warnings remain separate diagnostics.

A current full-audit decoding failure for a single MP3 stream offers a readable copy. The conversion retains decoded audio as FLAC or PCM WAV, compares decoded PCM SHA-256 and fully audits the output. It preserves the source and records the recovery origin. Missing or damaged original samples are not restored; listening remains necessary. Unreadable headers and stale audit revisions do not qualify.

ASR coverage and timing comparisons count lyric content only. Blank LRC markers retain their original times in diagnostics but receive no invented anchors. A complete candidate includes the content rows only and is offered only when every such row aligns. Partial results retain original times separately and produce no complete LRC. Human listening and Poweramp acceptance remain separate.

## Choosing source data

Choose one candidate only in the groups you need: song tags, album/release, lyrics, artwork, or loudness. Compare album, artist, and duration with your recording. A fingerprint identifies the song but still requires version review. Lyrics show timing availability, line count, and their opening lines; identical content is labelled. Plain lyrics require alignment. Leave unnecessary groups unselected.

When preparing an album batch, read the additional-fields line for each file. For example, a cover-only batch may keep a previously saved lyrics proposal. Verify that draft in the track editor before writing, or exclude the file from the batch and review it separately.

The file name and thumbnail confirm that the browser has read the shared artwork. Preview is disabled while the file is loading.

For an individual track, use the artwork slot button in the image editor. The embedded slots open so you can choose whether to replace an existing image or add a front cover.

To select a few files from a large album, open the individual exclusions, exclude all files, then clear the exclusion for the files you want. The counter shows how many files will be included in the preview.

Use the Albums section of the detailed report to search the collection by album and artist. Refine the query if only part of the matching groups is shown. Searching leaves the files untouched.

In Album and edition, compare the date, country and short ID. The full identifier and source link are available in the details. Choose the edition that matches your recording.

When publishing from a track card, wait for its submission receipt. Switching tracks or changing the working revision resets the Ready panel, including the previous confirmation plan and receipt. The Processing view keeps the actual job state.

Select **Compare changes** to see the actual current-file versus proposed values after source priorities, including tags supplied by a lyrics provider. Locked and omitted fields are explicit. Comparison does not modify the file, previous proposal, lyrics document, or alignment. **Save as proposal** is a separate action that replaces the previous proposal in full without writing audio. Then open Tags and artwork or Lyrics to review and write the proposal. Changed search results, priorities, locks, or draft state require another comparison before saving.

Other requests remain available while comparison or saving waits for the catalog. If the catalog reports that it is busy, check the proposal state before retrying.

If the catalog is temporarily busy after a verified Ready write, the worker retries saving the same receipt. A persistent lock leaves the journal available for recovery. Check the job status before submitting another publication.

Provider cache maintenance releases the catalog writer between batches. Each batch checks the current permissions and payloads. Restrictions on embedding and exporting provider data continue to apply throughout cleanup.

If LRCLIB places a single empty end marker up to one second past the audio, the comparison shows that it was removed. Timed words stay in the draft with their original timestamps. A timed line with words outside the audio still needs a different version or manual correction.

Detailed fields and usage terms expand on demand. Embed/export restrictions remain visible and server provenance and permission checks remain enforced. `POST /api/tracks/{id}/analysis/preview` accepts the same `candidate_ids` and `If-Match` as selection. The UI submits its returned `preview_revision` when saving. Existing API clients can still create proposals directly. App Back first closes the comparison and returns to the retained choices.

Clear a checkbox in the comparison to keep that field as it is. For example, accept the title and artist while retaining the existing Recording ID. The checkboxes apply to the current comparison and leave field locks alone. On save, the server validates `excluded_fields` against the current `preview_revision` and requires at least one field to remain selected.

## Automatic folder processing

Select a folder in the wizard, enable automatic filling of the working copy and choose **Organize selected folder**. The server uses an incremental inventory and processes matching files in batches. Closing the browser does not interrupt the run.

The wizard fills corroborated metadata, searches for missing artwork and lyrics and submits eligible drafts for alignment. An existing acceptance may carry forward when both audio and lyrics are verified unchanged. Those files can be published to Ready. New timings require review. Mixes and spoken recordings are skipped.

The result shows files checked, confirmed writes, publications and reasons for skipped records. The CSV lists individual paths. Stopping keeps completed writes and their history.

After lyrics refinement, open the audio check for up to 60 files per page. The app checks matching artist, title, duration and permitted usage against the same revision captured by the scan. It reuses independent word times when available. Start ASR for the remaining eligible files and refresh after the job finishes. A Russian reference selects Russian recognition on the configured PC2 engine. Each result shows how many nonempty lines match and the median difference from their original timestamps for the best matching option. A full word match still requires timing review before writing. No audio or draft is changed by this check.

Choose **Проверить версии другой длительности** to compare sources whose only mismatch is track duration and which have no exact option. Open the per-file results, start audio checks for any missing transcriptions and refresh after completion. An artist or title mismatch, or lyrics extending beyond the file, excludes a source. Writing timestamps requires separate timing confirmation.

Continue a completed folder pass to search for artwork and compare saved timed lyrics across the full scan manifest. Changed revisions are skipped. The server can continue after the tab closes, reuses independent ASR for the same revision, and requests GigaAM for Russian. Album tags can seed a release-specific query. To apply artwork using embedded references, the recording and edition IDs, artist, title, duration, current release evidence and source permissions must agree.

A complete in-range LRC in a single native ID3 USLT frame counts as existing synchronized lyrics. A continuation can update older catalog entries from their revision-bound slot inventory without rewriting the audio file or assigning a listening decision.

A distinct featured-credit lookup uses the lead artist and song title to discover options. Matching still checks the full guest credit, version and duration. A completed pass from the older search version can refine only the affected lyrics without rescanning audio.

When the artist and title match but duration differs, the wizard can compare the words with an independent transcript. Exact versions take priority. The completed folder report can show the remaining eligible versions and reuse transcripts of the current files. Russian lyrics use GigaAM. Even a full word match across versions still requires a timing check.
