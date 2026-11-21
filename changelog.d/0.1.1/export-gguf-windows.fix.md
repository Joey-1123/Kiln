`kiln export-gguf` no longer dies with a raw `[WinError 2]` when llama.cpp has
to be built. Git and CMake are now preflighted with `shutil.which`, and a
missing tool raises a KilnError with exit code 1 and a hint to install the tool
or pass `--llama-cpp-dir`. Genuine user input errors (missing model directory,
unknown quant) still exit 3. A locked or unremovable previous clone now reports
the blocking path and the same `--llama-cpp-dir` hint instead of a generic
"Unexpected error". Doctor's deep `llama_cpp` check now names missing build
tools too.

The Windows `llama-quantize.exe` paths are covered by tests so the existing
binary resolution is not POSIX-only.
