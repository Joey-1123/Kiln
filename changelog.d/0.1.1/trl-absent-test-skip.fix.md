`test_trl_compat.py::test_resolve_raises_when_trl_absent` is skipped when the
`[train]` extra is installed (trl importable). Previously the full-suite CI job
(`.[dev,serve,train]`) failed it because the live-absence premise no longer
holds, and the check used `importlib.util.find_spec` which raised `ValueError`
on a stale `__spec__`-less fake module left by an earlier test in the same file.
The test still verifies the clean `ImportError` path on a light install.