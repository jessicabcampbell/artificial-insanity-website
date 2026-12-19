Final transcripts from the weekly episode flow, one per YouTube video: `<video id>.txt`
(a copy of the episode's `02 TRANSCRIPTS/transcript_final.txt`).

The transcript job matches each one against the published video's captions, so the
website page gets the speaker names and corrected wording from this file and the timing
(and any later trims) from the video itself. Adding or replacing a file here re-runs the job.

The same match also builds corrected captions timed to the uploaded video (whoever cut it)
and uploads them to YouTube as the "English (corrected)" track; other caption tracks are
never touched. `captions_uploaded.json` records which transcript version each video's
track came from. The nine backfilled episodes were seeded as done without uploading;
delete a line there to have the next run upload that episode's corrected captions.
