GGUF export on Windows no longer needs a local CMake toolchain. When llama.cpp
has not been built yet, Kiln downloads the official prebuilt `b5270` Windows
AVX2 release archive, plus the matching `convert_hf_to_gguf.py` and `gguf-py`
package from the same tag. POSIX machines keep the existing clone+CMake path.
Download and extraction failures are reported as KilnError with exit code 1
and a `--llama-cpp-dir` hint. `sentencepiece` is now declared in the `train`
extra because the upstream converter imports it; with that installed, a real
`kiln export-gguf Q4_K_M` run on this host produced a 100.6 MB GGUF.

CIM-discovered GPUs now carry `vram_source: "cim"` and are labeled as a lower
bound in `kiln plan` reasoning and `kiln doctor` output, so a conservative
quant recommendation is visibly tied to the estimate rather than silently
misrepresented as exact VRAM.

Two low-RAM auto-enable tests no longer create 100 GiB / 1 GiB sparse files;
they patch `Path.stat` instead, which keeps the full suite from exhausting disk
space on Windows.
