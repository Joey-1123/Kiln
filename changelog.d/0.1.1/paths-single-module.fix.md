Path containment is now a single module. All 50+ fish-tree import sites of
`kiln.fish.utils.paths` now import from `kiln/utils/paths.py`, which absorbed
the fish helpers (`is_under`, `is_under_cwd`, `enforce_under_cwd_and_no_symlink`,
`atomic_write_text`, `atomic_write_bytes`) alongside the existing
`contained_path` / `atomic_write` / `reject_symlink`; the duplicate fish module
is deleted. One implementation, one reviewer-facing behaviour for the TOCTOU
symlink/junction defences and cwd containment policy across the CLI.

Also fixes a silent default mismatch: `kiln chat` pointed at port 8080 by
default while `kiln serve` listens on 8000, so bare `kiln chat` after a bare
`kiln serve` could never connect. Chat now defaults to the serve port.