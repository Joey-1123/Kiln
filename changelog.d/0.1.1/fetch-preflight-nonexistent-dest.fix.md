`kiln fetch` no longer crashes with `FileNotFoundError` when the `--dest`
directory does not exist yet. `hub.preflight.disk_free()` now measures the
nearest existing ancestor directory before calling `shutil.disk_usage`, so the
disk-space preflight works for a fresh destination.
