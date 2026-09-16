CI: the parity-oracle GGUF export step no longer swallows failures with
`|| true`. A broken `kiln export-gguf` previously left `KILN_PARITY_GGUF` empty,
which silently skipped the CPU leg of the release gate; the job now fails loudly
instead of thinning the cross-backend parity check. Docs corrected: `README.md`
/ `AGENTS.md` claimed "smoke tests deselected by default" but no such marker
existed — the GPU/parity suites auto-skip without hardware, and the dead `smoke`
marker was removed from `pyproject.toml`.