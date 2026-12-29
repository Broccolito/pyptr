<compaction_request>
The context is about to be compacted: everything above will be replaced by a checkpoint that you write now. The newest messages may not be shown here; they stay. Do not call tools and do not continue the task. Reply with the checkpoint only, under exactly these headings:

## Goal
## Progress
## Key decisions and why
## What failed or is uncertain
## Next steps
## Must not be lost

Rules: bullet points; "(none)" under an empty heading; copy object names, file paths, function and package names, numbers and error messages exactly. pyptr adds the user's messages, the files you touched and the current workspace automatically, so do not repeat those lists: explain what they do not show. Under Progress, distinguish what ran and was checked from what failed and from what was only claimed. Put only unfinished work under Next steps.
</compaction_request>
