# `app/service/workspace`

Owns safe operations on an already-resolved mutable checkout: relative-path
validation, bounded file list/read/write/upload/delete, snapshot ZIP creation,
archive comparison/application, and read/write mutation locking. It returns
typed file views, archive diffs, snapshot bytes, and refreshed workspace status.

The Files page lists the selected directory's direct children, ordering directories
before files and applying `WORKSPACE_FILE_LIST_LIMIT` to that directory.
The Agent file list is recursive. **New file** uses exclusive creation under the
workspace lock to preserve existing contents.

Files, Agent workspace uploads, statement assets and contestant attachments
share one synchronous upload operation. Under the workspace lock, it streams
up to `UPLOAD_MAX_BYTES` to a temporary file beside the target and atomically
replaces the target on success. Failed writes discard the temporary file.

Checkout files are this service's direct persistent state; workspace identity and status remain in SQLite. Snapshots are returned to the caller. Archive replacement validates input and uses recoverable mutation steps, though process interruption may require reapplying the archive. Published source remains the Git `main` commit.
