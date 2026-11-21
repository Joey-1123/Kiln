`kiln plan` and `kiln doctor` no longer crash on Windows. Both used
`os.statvfs` (POSIX-only) for the disk check and only caught `OSError`, so every
invocation died with `AttributeError` before emitting a verdict. The disk probe
now lives in `kiln/utils/platform.py` as `disk_free_bytes()` and uses the
cross-platform `shutil.disk_usage`; the platform rule stays in one module.

Doctor now reads dependency versions from distribution metadata instead of a
module `__version__` attribute that modern rich no longer exposes, so an
installed rich 14.x no longer reports a false `dep:rich FAIL`. The transformers
minimum was corrected from 5.0.0 to 4.40.0 to match the project's own
`pyproject.toml` pin; a contract test now prevents future contradictions.

GPU discovery gains a Windows CIM (`Win32_VideoController`) fallback after
nvidia-smi and rocm-smi fail, so machines without vendor CLIs on PATH are no
longer reported as having no GPU. CIM AdapterRAM is treated as a lower bound
for VRAM because it underreports on modern cards, and is rounded up to whole
GiB so a card reporting 4095 MiB is not misclassified as sub-4 GB.

`--json` output from `kiln doctor` and `kiln plan` is no longer wrapped by
Rich at the terminal width, so `json.loads` can consume it directly. A CLI
contract test covers both commands.

Two tests were also made Windows-safe: the bitsandbytes config test now skips
when bnb is absent (the extra excludes it on Windows), and a path assertion
compares `Path` values instead of POSIX separator strings.
