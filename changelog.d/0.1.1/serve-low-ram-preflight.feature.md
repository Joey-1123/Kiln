Serve low-RAM preflight: `kiln serve` gains `--backend`, `--low-ram` / `--no-low-ram`
(tri-state: None uses config), `--ctx` (low-ram default 1024) and `--n-threads`.
`platform.py` adds `is_rotational_disk()` (Linux `findmnt` →
`/sys/class/block/<dev>/queue/rotational`; loop devices return None) and
`release_system_memory()` (gated `malloc_trim(0)`). The serve command now prints
a profile summary and a rotational-disk warning before the gateway starts, and
`create_gateway` accepts a `load_defaults` parameter whose knobs merge with
per-request overrides.