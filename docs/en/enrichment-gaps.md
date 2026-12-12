# Why a field is missing

## Catalog follow-up

In the automatic folder report, wait for “Проверка недостающих данных” to finish. Phonoteka reuses the file revisions that passed the original checks. It skips mixes, spoken recordings and files that have changed.

1. Optionally enter one name in “Исключить исполнителя”. The filter checks both the track artist and the album artist. Select “Найти пропущенные данные”. The plan counts each file once overall, even when it appears in both the album and cover group and the lyric timing group. Preview the plan again if you change the filter.
2. Select “Уточнить по каталогам (N)”. Phonoteka queries the available catalogs without resending audio or fingerprints. The search leaves files unchanged. If no files qualify, there is no start button.
3. When the search finishes, select “Проверить изменения альбомов и обложек”. Review the file and field counts. Select “Записать подтверждённые данные (N)” to write only the verified album names and covers in this selection. Versions that pass verification go to the Ready collection. Lyrics and timestamps stay unchanged.

### Albums and covers

Phonoteka checks the recording and its track position on official MusicBrainz releases. “Найдено издание для ручной проверки” means the link to the file still needs confirmation. An ISRC match alone cannot authorize a write. When the album name is confirmed but the eligible editions lack a common verified front cover in Cover Art Archive, only the album name may qualify for writing.

### Timed lyrics

Phonoteka queries LRCLIB again using the song metadata. “Найден текст для проверки по аудио” means that comparison still requires a suitable transcript for this file revision. Russian lyrics require GigaAM. If the transcript is available, expand the result to compare each line's reference time with its position in the audio. If the new comparison confirms fewer lines, the report preserves the previous result and explains why. Partial matches stay in review.

### Retry unsuccessful lyric searches

After the follow-up, select “Показать план повторного поиска текстов”. Each report allows one retry for lyric searches where Phonoteka did not receive a complete response. Phonoteka keeps the original artist exclusion and skips album and cover checks. Review the file count and select “Уточнить по каталогам (N)”. If no files qualify, close the plan.

When LRCLIB returns a full page of results, other versions may exist beyond that page. Even an exact match on this page is available only for review. Look for these results under “Таймкоды”.

- “В неполной выдаче найден текст для сверки”. Expand the track to see the line comparison if a suitable transcript is available. Even a match on every line does not authorize an automatic timestamp write.
- “Среди показанных вариантов нет точного совпадения”. None of the displayed results matched. Other parts of the catalog may still contain a match.

## Retry by saved lyric ID

If the lyrics expired before the first line comparison, open the missing-data section of the folder report and retry the skipped checks. Phonoteka requests the reference from LRCLIB by its saved ID and checks the audio revision, source permissions, title, artist, duration and language. Russian lyrics require a GigaAM transcript. This step reuses the existing transcript without uploading audio again.

Completed cover checks and previous line comparisons are preserved. Partial matches stay in review. Evidence of multiple recordings blocks automatic preparation and field writes even if the general mix flag is absent.

The folder wizard retries status updates after a temporary connection failure. When the server responds, the warning clears and the progress counters update.

A new search preserves the lyric source and its original retention period. For older entries, Phonoteka recovers this information from the alignment job for the same file revision. If the source cannot be verified or its retention period has expired, checking timestamps requires a fresh reference. The independent transcript is retained.

The catalog, review list and Ready list show relative paths when tracks on the same page share their title and artist. Use the path to choose the intended copy before opening it.
Changes to the query, filter or page use the same list refresh as completed processing.

If you start search, recognition or alignment from a track card, its results appear there when the job finishes. The refresh applies to the open revision and waits while you select sources or have unsaved edits. The scroll position and playback are preserved. The Sources tab still offers a manual results refresh.
If a file write takes longer, keep the card open. When the job finishes, the card shows the new revision and the action to review it before publication.

In the Lyrics tab, the line review warning appears when the file revision or lyric version changes. For example, embedding a cover creates a new file revision even when the audio and timings stay the same. To confirm timing for the new revision, open line review and compare each line with the vocals.

If the Ready plan list has not loaded after 25 seconds, select Refresh Ready plan. Changing a filter cancels the previous request. Retrying reads the list again. Publishing still requires separate confirmation.

“Audio recognition allowance exhausted” in the source details refers to recognition attempts for this recording. Compare any earlier candidates shown in the track card with the file. The allowance alone does not establish whether the provider has a match.

The catalog shows a brief reason below the track name. Open the track to see “What remains to fill”: a separate explanation for each missing title, artist, album, cover and synchronized lyric field. Each row includes a next step, provider and analysis update time when known. This timestamp is not the time of each individual provider request.

The page indicator shows a loading state and disables pagination until the requested page arrives.

In Sources, open the album search refinement when the track title, artist and album are known and the file lacks an album or cover. The search finds MusicBrainz releases with the given album title and their covers. Earlier lyric results remain available. Review the edition and select the fields before writing.

- An unattempted or stale search offers a search against the current file revision.
- Artwork gaps explain whether the title or artist, album, or exact release is still needed. When a suitable release is known, the catalog shows whether its artwork has been requested.
- Candidates require review; a saved proposal still needs writing to the file. A draft for one field does not explain other missing fields.
- A timed draft awaits review against the audio. Open Lyrics and check the words and the start of each line against the vocals before writing. The matched-line percentage refers to current alignment for the current file.
- Temporary provider errors or throttling mean the search is incomplete. Retries respect provider cooldowns; IP rotation and quota resets are not used.
- If a new search or recognition attempt for the current file fails, the track shows that failure instead of an earlier gap explanation. Previous analysis and saved proposals remain available. The timestamp is the job update time, not an individual request time; processing contains error details. A successfully refreshed analysis supersedes the old failure explanation. Recognition is never retried automatically and its attempt allowance is not reset.
- Expired results need refreshing, whereas denied storage or embedding requires checking the provider usage settings. AcoustID that is configured now is not shown as missing a key solely because of an earlier search.
- Plain lyrics can be reviewed and aligned with the audio. A provider's instrumental claim requires confirmation and does not automatically remove lyrics from the task.
- No result refers only to the last query; it does not prove that enrichment is impossible.

Actions are disabled while the editor has unsaved changes. Field coverage does not establish correct identification, timing against vocals or compatibility with a particular player.

When an ASR result is retained, the missing-lyrics explanation includes the fraction of lines aligned in that attempt. A partial result is not a complete LRC; even 100% coverage requires listening against vocals. This is neither queue progress nor confirmation that an earlier reference text is still current.

When a source policy blocks saving manual changes, choose **Restore saved values and open sources**. This discards unsaved changes. Select an available source and compare the fields before saving.

## Finding gaps in music

Processing counters refer to completed attempts and errors or skipped attempts.
A successfully computed ASR result may still require checking; task completion is
separate from accepted tags, lyrics and publication. Open the per-file results to
review that record.

When a current ASR alignment is incomplete and no more specific source, stale-data
or failure reason applies, the missing-lyrics row explains the incomplete timing
and opens Lyrics. Zero coverage does not establish an instrumental recording.
Stale, non-numeric and out-of-range coverage cannot supply this explanation.

When uploading a cover, select the embedded slot and apply the artwork preview to the draft. A slot selection by itself does not create a change to write.

Choose **Music gaps** in the collection or select a specific field in the **Gaps in individual music recordings** group. These filters skip possible mixes, CUE sheets and album images, and entries explicitly tagged as speech, audiobooks or podcasts. Entries with no genre remain visible for review. The filter sets the list and playback order. In **Collection actions**, retrying search or recognition covers all eligible records in the selected music category, including those outside the current text search. Review the results before writing them.

If a saved proposal contains artwork and lyrics, choose **Write cover only**. The lyrics draft stays available for review when the audio and native lyric slots are unchanged.

The detailed report has separate entry points for core tags, artwork and timed lyrics. They open gaps in individual recordings. The cards count the entire audio catalog, so the number of results after opening a filter can differ.
The artwork and timed-lyrics filters show the reason for that field in each row. The track editor still lists the other gaps.

Cover Art Archive choices show the MusicBrainz edition information when available, or the release ID. A match with the file's embedded release ID is shown separately. Choosing and saving a cover still requires review.

## Search coverage

When LRCLIB's exact result contains only plain text, the search also checks other variants. If that extra request fails, the plain result is preserved and the search remains incomplete. Cover lookup checks up to three matching album editions, or an explicit MusicBrainz release ID embedded in the file. Artwork remains subject to review; multiple editions no longer suppress the entire lookup.

Catalog explanations use a compact SQL projection without cached artwork, song lyrics or transcripts. Reading reasons does not enqueue processing or modify the collection.

Releases of matching MusicBrainz recordings appear as separate album candidates. Selecting an edition proposes its album name, MusicBrainz release ID and available date while preserving the song title and artist. When the album is missing, cover lookup runs only if all returned editions share one album name; different album names require selection. Nothing is applied automatically. The list is bounded to eight edition candidates.

Fingerprint recognition preserves an existing album in the search query when both embedded title and artist exactly match the recognized identity. Conflicting or missing identity tags use the fingerprint result instead.

An exhausted fingerprint-attempt allowance is distinct from a temporary provider cooldown; a new queue does not reset it. An unknown outcome of a sent request is not a confirmed no-match. Configuring a key does not offer an ineffective recognition retry when the same audio identity has already exhausted its allowance.

If an earlier Shazam search conclusively found no match in every required fragment while AcoustID was unavailable because its connection was disabled or lacked a key, recognition can continue directly with the newly configured AcoustID. The file revision, fragment offsets, extractor profile and sample digests must still match the recorded evidence. Positive, incomplete, conflicting and unknown results are never treated as negatives. The new lookup retains cancellation, provider caching and the same durable attempt allowance; it does not reset or grant calls.

Consistent historical recording IDs can also qualify when their matching verdict is preserved and the old provider tags are no longer available. They remain historical positive evidence. Only the fresh AcoustID result can supply a new fingerprint-based metadata query; expired titles, artists or releases are not restored.

## Interrupted publication

An interrupted task on the processing screen offers **Cancel remaining files**. This preserves completed changes and closes the remaining work. It neither rolls back nor automatically retries files: after reviewing the results, select only unfinished records for another operation.

The server permits cancellation only after operation journals have been reconciled and a fresh running-worker heartbeat confirms recovery has finished. Until then, the UI asks you to wait. Cancellation also remains blocked while a restored database requires acknowledgement. Completed operations and their history are retained.

For parallel-processing failures, JSON logs include up to eight nested exception types and abbreviated stacks. Exception messages, audio paths, requests and secrets are not added to the log. OpenTelemetry settings remain unchanged.

## Continue after a search failure

After an internal search or recognition failure with unstarted files, **Continue remaining files** uses the original task and scope. Completed and failed results remain in its history. An admitted file whose outcome was lost is marked for review, since a provider request may have been sent already. Only files with no recorded start are admitted. The original authorization and provider budgets still apply.

The worker retries the same local per-file checkpoint up to three times on SQLite contention. No provider request is repeated by this retry. The progress summary groups review cases and errors under **require attention**. File details show the individual reason.
Processing lists jobs that can continue directly after active jobs, even if many newer history entries were created after the failure.

After a folder pass, the wizard can refine an earlier conclusive lyrics lookup. The embedded artist and title must match the prior query, and the track must have a known duration. The server uses the existing scan manifest and queries LRCLIB for eligible files. The original and follow-up reports remain available separately. Timed options await review. Empty or single-byte files require a replacement containing audio.
