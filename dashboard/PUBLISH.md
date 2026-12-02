# Refresh the Argo Radar dashboard

Run at the end of each `argo-radar` cycle. `{{ARGO_HOME}}` is the Argo install directory.
Never touch the page (`files/index.html`) or `dash/meta`; only data files and dataset documents change.

1. Export the data:
   `python {{ARGO_HOME}}/tools/export_dashboard.py`
   `python {{ARGO_HOME}}/tools/export_rows.py`
   This writes `status.json`, `top.json`, `adopted.json`, `decisions.json`, `evolutions.json` in `{{ARGO_HOME}}/dashboard/`.
2. Read the artifact URL from `{{ARGO_HOME}}/dashboard/artifact_url.txt` (call it URL).
3. Upload each of the 5 files, one call each: Artifact tool with `url` = URL, `asset: true`, `file_path` = the file.
   Each result gives a new `/_blob/<id>` path. Note it per file.
4. For each dataset id (`status`, `top`, `adopted`, `decisions`, `evolutions`; the file name is `<id>.json`),
   call ArtifactData `get` on collection `datasets`, doc `<id>` to get its `version`, then `update` with
   `if_version` and data:
   `{"source": {"url": "/_blob/<new id>"}, "updated": {"at": "<now ISO UTC>", "by": "Argo"}}`
   (use `update`, not `set`, so the title and other fields stay). One `batch` with 5 entries is fine.
5. Optionally delete the previous asset of each file (Artifact `delete` with `url` and `path` = old asset id)
   once nothing references it.
6. Read `data/users/me/check` (and `runs` if present) with ArtifactData `get`; if `failed`, report the message
   in the cycle summary instead of editing the page.
