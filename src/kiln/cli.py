"""Kiln CLI — Typer application shell.

All command modules are registered eagerly here so the startup-light probe's
single import assertion covers the whole surface.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Annotated, Any, Callable, Optional

import typer
from rich.console import Console

from kiln._bootstrap import force_utf8_stdio
from kiln.utils import exitcodes
from kiln.utils.errors import KilnError, map_exception


def _version_callback(
    version: bool = typer.Option(False, "--version", help="Show version and exit."),
) -> None:
    if version:
        from kiln import __version__

        console.print(f"kiln {__version__}")
        raise typer.Exit(exitcodes.OK)


app = typer.Typer(
    name="kiln",
    help="Fine-tune, serve, and chat with open models on consumer hardware.",
    no_args_is_help=True,
    rich_markup_mode="rich",
    pretty_exceptions_show_locals=False,
    callback=_version_callback,
    invoke_without_command=True,
)
console = Console()
console_err = Console(stderr=True)

# Stubs that arrive in later milestones, listed for --help discoverability.
# (All V1 commands are now implemented; this map is empty but kept so future
# deferred commands remain discoverable in --help without being invokable.)
_NOT_IMPLEMENTED: dict[str, str] = {}


@app.command()
def version() -> None:
    """Print the Kiln version."""
    from kiln import __version__

    console.print(f"kiln {__version__}")


@app.command()
def init(
    template: Annotated[
        Optional[str],
        typer.Option(
            "--template", "-t", help="Config template: chat | train | serve (default: chat)."
        ),
    ] = "chat",
    model: Annotated[
        Optional[str],
        typer.Option("--model", "-m", help="Base model HF repo id or local path."),
    ] = None,
    data: Annotated[
        Optional[Path],
        typer.Option("--data", "-d", help="Training data file (required for the train template)."),
    ] = None,
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Output kiln.yaml path (default: ./kiln.yaml)."),
    ] = Path("kiln.yaml"),
    force: Annotated[
        bool, typer.Option("--force", "-f", help="Overwrite an existing config file.")
    ] = False,
) -> None:
    """Create a new kiln.yaml config from a template.

    Interactive by default (prompts for any missing value); pass ``--model`` /
    ``--data`` for non-interactive / CI use.
    """
    from kiln.config.schema import (
        DataConfig,
        KilnConfig,
        ModelConfig,
        RecipeConfig,
        config_to_yaml,
    )

    template = (template or "chat").lower()
    if template not in {"chat", "train", "serve"}:
        console.print(f"[red]Unknown template {template!r}; expected chat|train|serve.[/red]")
        raise typer.Exit(exitcodes.USAGE)

    if model is None:
        if not force and not typer.get_text_stream("stdin").isatty():
            console.print("[red]--model is required in non-interactive mode.[/red]")
            raise typer.Exit(exitcodes.USAGE)
        model = typer.prompt("Base model (HF repo id or local path)")

    if not model or not model.strip():
        console.print("[red]Empty model; nothing written.[/red]")
        raise typer.Exit(exitcodes.USAGE)

    if template == "train":
        data_path = data or Path("data/train.jsonl")
        recipe = RecipeConfig(
            model=ModelConfig(base=model.strip()),
            data=DataConfig(train=data_path),
        )
    else:
        recipe = RecipeConfig(model=ModelConfig(base=model.strip()))

    if config.exists() and not force:
        console.print(f"[red]{config} already exists; pass --force to overwrite.[/red]")
        raise typer.Exit(exitcodes.USAGE)

    cfg = KilnConfig(recipe=recipe)
    config.write_text(config_to_yaml(cfg), encoding="utf-8")
    console.print(
        f"[green]Wrote {template} config to[/green] {config}\n"
        f"[dim]Edit it, then run: kiln fetch {model}  ·  "
        f"{'kiln train' if template == 'train' else 'kiln serve'}[/dim]"
    )


@app.command("login")
def login_cmd(
    token: Annotated[
        Optional[str],
        typer.Option("--token", help="HF token (non-interactive/CI mode)."),
    ] = None,
) -> None:
    """Store your Hugging Face token (needed for gated models)."""
    from kiln.hub.auth import load_token, save_token

    existing = load_token()
    source = "env" if os.environ.get("HF_TOKEN") else "stored"
    if existing and not token:
        console.print(f"A token is already configured (source: {source}).")
    if not token:
        token = typer.prompt("HF token", hide_input=True)
    if not token.strip():
        console.print("[red]Empty token; nothing saved.[/red]")
        raise typer.Exit(exitcodes.USAGE)
    path = save_token(token)
    console.print(f"[green]Token saved to[/green] {path}")


@app.command()
def tune(
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Re-measure even if a valid cached calibration exists."),
    ] = False,
) -> None:
    """Self-calibrate this machine's bandwidth and recommend a backend strategy.

    Writes a GPU-UUID (or stable host-fingerprint) keyed measurement into the
    cache consumed by `plan` for prod backend selection (plan A10). Stale
    entries are disqualified by timestamp.
    """
    from kiln.tune.cache import MeasurementCache, host_uuid
    from kiln.tune.measure import measure_bandwidth_gbps, recommend

    key = host_uuid()
    cache = MeasurementCache()
    cached = cache.load(key)
    if not force and cache.is_valid(cached):
        bw = cached.get("bandwidth_gbps")
        rec = cached.get("recommendation") or recommend(bw)
        console.print(f"[green]Using cached calibration for[/green] {key}")
        console.print(f"  bandwidth: {bw} GB/s" if bw is not None else "  bandwidth: (none)")
        console.print(f"  recommendation: {rec}")
        return

    bw = measure_bandwidth_gbps()
    rec = recommend(bw)
    cache.save(
        key,
        {
            "measured_at": int(time.time()),
            "bandwidth_gbps": bw,
            "recommendation": rec,
            "torch_available": bw is not None,
        },
    )
    if bw is None:
        console.print(
            "[yellow]No CUDA/torch available; stored a conservative 'cpu' recommendation.[/yellow]"
        )
        console.print("[dim]Install the [train] extras to enable bandwidth measurement.[/dim]")
    else:
        console.print(f"[green]Measured[/green] {bw:.1f} GB/s -> recommendation: {rec}")


@app.command()
def fetch(
    model: str,
    dest: Annotated[
        Optional[Path],
        typer.Option("--dest", "-d", help="Target directory (default: ./models/<name>)."),
    ] = None,
) -> None:
    """Download a model from the HF hub (resumable, with disk preflight)."""
    from kiln.hub.fetch import fetch_model
    from kiln.utils.errors import map_exception

    target = dest or Path("models") / model.split("/")[-1]
    try:
        fetch_model(model, target)
    except Exception as exc:  # noqa: BLE001 - mapped exit path
        friendly = map_exception(exc)
        console.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console.print(f"[dim]{friendly.hint}[/dim]")
        raise typer.Exit(friendly.exit_code) from exc
    console.print(f"[green]Model ready at[/green] {target}")


data_app = typer.Typer(help="Inspect / lint / preview training data.", no_args_is_help=True)
app.add_typer(data_app, name="data")


@data_app.command("inspect")
def data_inspect(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
) -> None:
    """Dataset statistics (rows, format, lengths, duplicates)."""
    from kiln.data.stats import inspect_file

    console.print(inspect_file(file).render())


@data_app.command("lint")
def data_lint(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
) -> None:
    """Validate a dataset; problems are reported with row numbers."""
    from kiln.data.lint import lint_file

    try:
        issues, fmt = lint_file(file)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(exitcodes.USAGE)
    detected = f"detected format: {fmt.value}" if fmt else "format: unrecognized"
    console.print(detected)
    if not issues:
        console.print("[green]OK - no issues found.[/green]")
        return
    for issue in issues:
        style = "red" if issue.rule == "no-loss-target" else "yellow"
        console.print(f"[{style}]{issue.render()}[/{style}]")
    console.print(f"[red]{len(issues)} issue(s) found.[/red]")
    raise typer.Exit(exitcodes.RUNTIME)


@data_app.command("preview")
def data_preview(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, readable=True)],
    rows: Annotated[int, typer.Option("--rows", "-n", min=1)] = 3,
) -> None:
    """Render the first N rows as formatted chat."""
    import json as _json

    from rich.panel import Panel

    with open(file, encoding="utf-8") as fh:
        count = 0
        for lineno, line in enumerate(fh, start=1):
            if count >= rows:
                break
            line = line.strip()
            if not line:
                continue
            try:
                row = _json.loads(line)
            except _json.JSONDecodeError:
                break
            body_parts = []
            messages = row.get("messages")
            conversations = row.get("conversations")
            if isinstance(messages, list) and messages:
                for m in messages:
                    body_parts.append(
                        f"[bold]{m.get('role', '?')}:[/bold] {m.get('content', '')}"
                    )
            elif isinstance(conversations, list) and conversations:
                for c in conversations:
                    body_parts.append(
                        f"[bold]{c.get('from', '?')}:[/bold] {c.get('value', '')}"
                    )
            elif "instruction" in row or "output" in row:
                body_parts.append(
                    f"[bold]instruction:[/bold] {row.get('instruction', '')}\n"
                    f"[bold]output:[/bold] {row.get('output', '')}"
                )
            else:
                body_parts.append(_json.dumps(row)[:400])
            console.print(Panel("\n".join(body_parts), title=f"row @ line {lineno}"))
            count += 1


_TRAINERS = {
    "sft": "kiln.trainer.sft:train_sft",
    "dpo": "kiln.trainer.dpo:train_dpo",
    "kto": "kiln.trainer.kto:train_kto",
    "simpo": "kiln.trainer.simpo:train_simpo",
    "orpo": "kiln.trainer.orpo:train_orpo",
    "grpo": "kiln.trainer.grpo:train_grpo",
    "reward": "kiln.trainer.reward:train_reward",
    "online_dpo": "kiln.trainer.online_dpo:train_online_dpo",
    "ipo": "kiln.trainer.ipo:train_ipo",
    "bco": "kiln.trainer.bco:train_bco",
    "preference": "kiln.trainer.preference:train_preference",
    "ppo": "kiln.trainer.ppo:train_ppo",
    "pretrain": "kiln.trainer.pretrain:train_pretrain",
    "distill": "kiln.trainer.distill:train_distill",
    "embedding": "kiln.trainer.embedding:train_embedding",
    "prm": "kiln.trainer.prm:train_prm",
    "classifier": "kiln.trainer.classifier:train_classifier",
    "reranker": "kiln.trainer.classifier:train_reranker",
    "cross_encoder": "kiln.trainer.classifier:train_cross_encoder",
    "unlearn": "kiln.trainer.unlearn:train_unlearn",
    "mole_routing": "kiln.trainer.mole_routing:train_mole_routing",
}


@app.command()
def train(
    config: Annotated[str, typer.Option("--config", "-c", help="Path to kiln.yaml")],
    mode: Annotated[
        str,
        typer.Option(
            "--mode",
            "-m",
            help="sft|dpo|kto|simpo|orpo|grpo|reward|online_dpo|ipo|bco|"
            "preference|ppo|pretrain|distill|embedding|prm|classifier|"
            "reranker|cross_encoder|unlearn|mole_routing",
        ),
    ] = "sft",
) -> None:
    """Fine-tune a model (21 modes via QLoRA)."""
    from kiln.config.config_sha import recipe_hash
    from kiln.config.schema import load_config
    from kiln.tracking.runs import RunTracker

    try:
        cfg = load_config(config)
    except Exception as exc:
        friendly = map_exception(exc)
        console.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console.print(f"[dim]{friendly.hint}[/dim]")
        raise typer.Exit(friendly.exit_code)

    sha = recipe_hash(cfg)
    tracker = RunTracker(Path(cfg.recipe.output.dir) / "runs.db")
    run_record = tracker.start_run(
        config_sha=sha,
        model=cfg.recipe.model.base,
        mode=mode,
    )
    console.print(f"[dim]Run #{run_record.id} started (sha={sha}, mode={mode})[/dim]")

    batch_size = cfg.recipe.training.batch_size
    if not isinstance(batch_size, int):
        batch_size = 4 if mode == "sft" else 2

    entry = _TRAINERS.get(mode)
    if entry is None:
        valid = "', '".join(_TRAINERS)
        console.print(f"[red]Unknown mode: {mode!r}. Use '{valid}'.[/red]")
        raise typer.Exit(exitcodes.USAGE)
    import importlib

    module_name, func_name = entry.split(":")
    trainer = getattr(importlib.import_module(module_name), func_name)
    result = trainer(
        model_path=cfg.recipe.model.base,
        dataset_path=str(cfg.recipe.data.train) if cfg.recipe.data else "",
        output_dir=str(cfg.recipe.output.dir),
        config=cfg.model_dump(mode="json"),
        lora_rank=cfg.recipe.training.lora.r,
        lora_alpha=cfg.recipe.training.lora.alpha,
        lora_dropout=cfg.recipe.training.lora.dropout,
        batch_size=batch_size,
        epochs=cfg.recipe.training.epochs,
        lr=cfg.recipe.training.lr,
        seed=cfg.recipe.training.seed,
        quantization=cfg.recipe.training.quantization,
        layer_streaming=cfg.recipe.training.layer_streaming,
    )

    if result.success:
        tracker.finish_run(
            run_record.id,
            status="completed",
            adapter_path=result.adapter_path,
        )
        console.print(f"[green]Training complete.[/green] Adapter: {result.adapter_path}")
    else:
        tracker.finish_run(run_record.id, status="failed", notes=result.error)
        console.print(f"[red]Training failed: {result.error}[/red]")
        raise typer.Exit(exitcodes.RUNTIME)


def _should_auto_low_ram(model_path: str) -> bool:
    """Return True when the GGUF model likely exceeds available RAM.

    Checks the on-disk model size against current available RAM minus a 1 GiB
    runtime floor (server + OS overhead). Missing ``/proc/meminfo`` or
    unstatable paths are treated as safe (return False — don't auto-enable).
    A 4 GB box with ~1.5 GiB available + a 1.7 GiB Q4_K_M model will trigger
    this, saving a confusing ``ValueError: Failed to create llama_context``
    at context creation time.
    """
    from kiln.utils.platform import available_ram_bytes

    avail = available_ram_bytes()
    if avail is None:
        return False
    try:
        from pathlib import Path as PathCls

        model_bytes = PathCls(model_path).stat().st_size
    except OSError:
        return False
    return model_bytes > avail - (1 << 30)  # 1 GiB runtime floor


@app.command()
def serve(
    model: Annotated[Optional[str], typer.Option("--model", "-m")] = None,
    config: Annotated[Optional[str], typer.Option("--config", "-c")] = None,
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8000,
    supervisor: Annotated[
        bool, typer.Option("--supervisor/--no-supervisor")
    ] = False,
    transport: Annotated[
        str, typer.Option("--transport")
    ] = "queue",
    quant: Annotated[
        str, typer.Option("--quant", "-q", help="Quantization: none|4bit|8bit|gptq|awq")
    ] = "none",
    backend: Annotated[
        str,
        typer.Option(
            "--backend",
            help="Backend for /v1/load: cpu|cuda|roc|torch|cpu_stream|auto",
        ),
    ] = "auto",
    low_ram: Annotated[
        bool | None,
        typer.Option(
            "--low-ram/--no-low-ram",
            help="Low-RAM CPU serving profile: mmap on, mlock off, q8_0 KV "
            "cache, n_batch 128, conservative n_ctx (see --ctx), preflight "
            "warnings for swap and slow disks. Default: config serve.low_ram.",
        ),
    ] = None,
    ctx: Annotated[
        int,
        typer.Option("--ctx", help="llama.cpp context length for /v1/load "
                     "defaults (low-ram default: 1024)."),
    ] = 0,
    n_threads: Annotated[
        Optional[int],
        typer.Option("--n-threads", help="llama.cpp CPU thread count "
                     "(default: physical cores)."),
    ] = None,
    n_gpu_layers: Annotated[
        Optional[int],
        typer.Option(
            "--ngl",
            help="llama.cpp layers to offload to GPU (Vulkan/HIP wheel). "
                 "99 offloads all layers; 0 is CPU-only.",
        ),
    ] = None,
    n_ubatch: Annotated[
        Optional[int],
        typer.Option("--n-ubatch", help="llama.cpp physical micro-batch size (e.g. 640)."),
    ] = None,
    flash_attn: Annotated[
        Optional[bool],
        typer.Option(
            "--flash-attn",
            help="Enable llama.cpp flash attention (large prefill speedup).",
        ),
    ] = None,
    token: Annotated[
        Optional[str],
        typer.Option(
            "--token",
            help="Require this X-API-Token (env: KILN_API_TOKEN) for non-loopback binds.",
        ),
    ] = None,
    auto_load: Annotated[
        bool,
        typer.Option(
            "--auto-load/--no-auto-load",
            help="Load --model at startup instead of waiting for POST /v1/load.",
        ),
    ] = True,
) -> None:
    """Start the OpenAI/Anthropic-compatible API server."""
    import asyncio
    import sys

    import uvicorn

    from kiln.engine.backends.cpu_stream import register as register_cpu_stream
    from kiln.engine.backends.cuda_native import register as register_cuda
    from kiln.engine.backends.llama_cpp import register as register_cpu
    from kiln.engine.engine import Engine
    from kiln.engine.gateway import create_gateway
    from kiln.engine.messages import QueueTransport
    from kiln.engine.metrics import MemoryBars
    from kiln.quant import VALID_NAMES
    from kiln.quant.apply import build_quant_spec
    from kiln.utils.errors import KilnError

    def _offload_bars(eng: Engine) -> Callable[[], MemoryBars]:
        """Provide live memory bars from the engine's offload coordinator.

        Returns zeros while no MoE coordinator exists (non-MoE models or before
        ``load``), and adapts ``OffloadCoordinator.stats()`` once one is live —
        the gateway dashboard reads these instead of shelling out to nvidia-smi.
        """

        def _snapshot() -> MemoryBars:
            coord = eng.offload
            if coord is None:
                return MemoryBars()
            stats = coord.stats()
            return MemoryBars(
                gpu_used_bytes=stats.gpu_used_bytes,
                gpu_capacity_bytes=stats.gpu_capacity_bytes,
                resident_experts=stats.resident_experts,
                registered_experts=stats.registered_experts,
                phase=stats.phase,
            )

        return _snapshot

    if quant not in VALID_NAMES:
        opts = ", ".join(sorted(VALID_NAMES))
        console.print(f"[red]Unknown quantization {quant!r}. Choose from: {opts}[/red]")
        raise typer.Exit(exitcodes.USAGE)
    try:
        build_quant_spec(quant)
    except KilnError as exc:
        console.print(f"[red]{exc.message}[/red]")
        if exc.hint:
            console.print(f"[dim]{exc.hint}[/dim]")
        raise typer.Exit(exc.exit_code)
    if quant in ("gptq", "awq") and model is not None:
        from kiln.quant import validate_artifact
        from kiln.utils.errors import KilnError

        try:
            validate_artifact(model, quant)
        except KilnError as exc:
            console.print(f"[red]{exc.message}[/red]")
            if exc.hint:
                console.print(f"[dim]{exc.hint}[/dim]")
            raise typer.Exit(exc.exit_code)

    # Register backends (never imports torch/llama_cpp)
    register_cuda()
    register_cpu()
    register_cpu_stream()

    if backend not in ("auto", "cpu", "cuda", "roc", "torch", "cpu_stream"):
        console.print(
            f"[red]Unknown backend {backend!r}. "
            "Choose from: cpu, cuda, roc, torch, cpu_stream, auto[/red]"
        )
        raise typer.Exit(exitcodes.USAGE)

    def _low_ram_defaults(serve_cfg, *, cli_ctx: int, cli_threads: int | None) -> Any:
        """Build the /v1/load default knobs for a low-RAM profile."""
        from kiln.engine.messages import LoadModelRequest as LoadReq

        safe_ctx = cli_ctx if cli_ctx > 0 else (serve_cfg.context_length if serve_cfg else 1024)
        n_batch = serve_cfg.n_batch if serve_cfg else 128
        kv = serve_cfg.kv_cache_quant if serve_cfg else "q8_0"
        mmap = serve_cfg.use_mmap if serve_cfg else True
        mlock = serve_cfg.use_mlock if serve_cfg else False
        threads = cli_threads if cli_threads is not None else (
            serve_cfg.n_threads if serve_cfg else None
        )
        if cli_ctx > 0:
            console.print(
                f"[yellow]Low-RAM mode: --ctx {cli_ctx} requested. Run "
                "'kiln plan cpu -m model.gguf' for a RAM-fit max context.[/yellow]"
            )
        return LoadReq(
            model_path=model or "",
            backend="cpu" if backend == "auto" else backend,
            n_ctx=safe_ctx,
            n_threads=threads,
            n_batch=n_batch,
            use_mmap=mmap,
            use_mlock=mlock,
            kv_cache_quant=kv,
            low_ram=True,
        )

    # Resolve API token: CLI --token > KILN_API_TOKEN env > config file.
    # Default is None — auth is off on loopback only (see guard below).
    import os

    api_token = token or os.environ.get("KILN_API_TOKEN")
    serve_cfg = None
    load_defaults = None
    if config:
        try:
            from kiln.config.schema import load_config
            cfg = load_config(config)
            host = cfg.recipe.serve.host
            port = cfg.recipe.serve.port
            api_token = api_token or cfg.recipe.serve.token
            serve_cfg = cfg.recipe.serve
        except Exception as exc:
            console.print(f"[yellow]Warning: could not load config: {exc}[/yellow]")

    use_low_ram = low_ram if low_ram is not None else (
        serve_cfg.low_ram if serve_cfg is not None else False
    )
    if not use_low_ram and model:
        use_low_ram = _should_auto_low_ram(model)
        if use_low_ram:
            console.print(
                "[yellow]Model larger than available RAM — auto-enabling "
                "the low-RAM profile. Pass --low-ram explicitly to confirm "
                "or --ctx to tune the context window.[/yellow]"
            )
    if use_low_ram:
        load_defaults = _low_ram_defaults(
            serve_cfg, cli_ctx=ctx, cli_threads=n_threads
        )
        if model:
            from kiln.utils.platform import is_rotational_disk

            disk = is_rotational_disk(model)
            if disk is True:
                console.print(
                    "[yellow]Warning: the model file is on a rotational disk — "
                    "mmap'd weight eviction will be slow. Consider a copy on "
                    "SSD/NVMe.[/yellow]"
                )
            elif disk is None:
                console.print(
                    "[yellow]Warning: cannot determine the model disk type — "
                    "records on SATA/HDD thresh badly with swapped weights.[/yellow]"
                )
        console.print(
            "[dim]Low-RAM profile: mmap on, mlock off, KV q8_0, n_batch "
            f"{load_defaults.n_batch}, n_ctx {load_defaults.n_ctx} "
            "(override per-load via POST /v1/load).[/dim]"
        )

    from dataclasses import replace

    from kiln.engine.messages import LoadModelRequest as LoadReq

    if load_defaults is None:
        load_defaults = LoadReq(model_path="")
    gpu_overrides: dict[str, Any] = {}
    layers = n_gpu_layers if n_gpu_layers is not None else (
        serve_cfg.n_gpu_layers if serve_cfg else None
    )
    ubatch = n_ubatch if n_ubatch is not None else (
        serve_cfg.n_ubatch if serve_cfg else None
    )
    flash = flash_attn if flash_attn is not None else (
        serve_cfg.flash_attn if serve_cfg else None
    )
    if layers is not None:
        gpu_overrides["n_gpu_layers"] = layers
    if ubatch is not None:
        gpu_overrides["n_ubatch"] = ubatch
    if flash is not None:
        gpu_overrides["flash_attn"] = flash
    if gpu_overrides:
        load_defaults = replace(load_defaults, **gpu_overrides)
        console.print(
            "[dim]llama.cpp acceleration defaults: "
            f"n_gpu_layers={layers if layers is not None else 'unset'}, "
            f"n_ubatch={ubatch if ubatch is not None else 'unset'}, "
            f"flash_attn={flash if flash is not None else 'unset'} "
            "(override per-load via POST /v1/load).[/dim]"
        )

    model_name = model or "default"

    auto_load_req = None
    if model and auto_load:
        from dataclasses import replace

        from kiln.engine.messages import LoadModelRequest as LoadReq

        base_req = load_defaults or LoadReq(model_path="")
        auto_load_req = replace(base_req, model_path=model)
        if backend != "auto":
            auto_load_req = replace(auto_load_req, backend=backend)

    # Security default: a server bound to a non-loopback interface MUST be
    # protected by a token, or it is just an open sidecar for model uploads.
    if api_token is None:
        loopback = host in ("127.0.0.1", "localhost", "::1")
        if not loopback:
            console.print(
                "[red]Refusing to bind a non-loopback address without an API token.[/red]"
            )
            console.print(
                "[dim]Pass --token <value> or set KILN_API_TOKEN to authenticate "
                "via the X-API-Token header.[/dim]"
            )
            raise typer.Exit(exitcodes.USAGE)

    if supervisor:
        from kiln.engine.supervisor import Supervisor, SupervisorConfig
        from kiln.engine.transport_zmq import ZmqLink

        console.print(
            "[dim]Starting in supervisor mode (gateway in parent, engine child via ZMQ)...[/dim]"
        )
        link = ZmqLink(host=host)
        port_a = link._port_a()  # noqa: SLF001
        port_b = link._port_b()  # noqa: SLF001
        engine_cmd = [
            sys.executable, "-m", "kiln.engine",
            "--host", host,
            "--port-a", str(port_a),
            "--port-b", str(port_b),
        ]
        gateway_app = create_gateway(
            transport=link.gateway_to_engine,
            model_name=model_name,
            api_token=api_token,
            response_transport=link.gateway_from_engine,
            load_defaults=load_defaults,
            auto_load=auto_load_req,
        )
        supervisor_cfg = SupervisorConfig(engine_cmd=engine_cmd)
        supervisor_obj = Supervisor(supervisor_cfg)
        config_uvicorn_sup = uvicorn.Config(
            gateway_app, host=host, port=port, log_level="info",
        )
        server_sup = uvicorn.Server(config_uvicorn_sup)

        async def _run_supervised() -> None:
            sup_task = asyncio.create_task(supervisor_obj.run())
            try:
                await server_sup.serve()
            finally:
                supervisor_obj.stop()
                sup_task.cancel()
                try:
                    await sup_task
                except asyncio.CancelledError:
                    pass
                await link.aclose()

        asyncio.run(_run_supervised())
        return

    # Single-process mode: gateway + engine fused (A1 amendment). The transport
    # seam lets the two halves talk over an asyncio.Queue (default) or ZeroMQ
    # (--transport zmq) — the latter exercises the 3-process wire path in one
    # process so the seam is proven before the supervisor splits them apart.
    if transport == "zmq":
        from kiln.engine.transport_zmq import ZmqLink

        link = ZmqLink()
        engine_out = link.engine_to_gateway  # engine → gateway
        gw_out = link.gateway_to_engine  # gateway → engine
        gw_transport = link.gateway_to_engine  # gateway HTTP → engine
        engine = Engine(gateway_transport=link.engine_from_gateway, engine_transport=engine_out)
        app = create_gateway(
            transport=gw_transport,
            model_name=model_name,
            api_token=api_token,
            response_transport=link.gateway_from_engine,
            offload_stats=_offload_bars(engine),
            load_defaults=load_defaults,
            auto_load=auto_load_req,
        )
    else:
        engine_out = QueueTransport()  # engine → gateway
        gw_out = QueueTransport()  # gateway → engine

        engine = Engine(gateway_transport=gw_out, engine_transport=engine_out)
        app = create_gateway(
            transport=gw_out,
            model_name=model_name,
            api_token=api_token,
            response_transport=engine_out,
            offload_stats=_offload_bars(engine),
            load_defaults=load_defaults,
            auto_load=auto_load_req,
        )

    console.print(f"[green]Kiln server starting on {host}:{port}[/green]")
    console.print(f"[dim]Docs: http://{host}:{port}/docs[/dim]")
    console.print("[dim]Press Ctrl-C to stop.[/dim]")

    config_uvicorn = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
    )
    server = uvicorn.Server(config_uvicorn)

    async def _run_all() -> None:
        engine_task = asyncio.create_task(engine.run())
        try:
            await server.serve()
        finally:
            engine.stop()
            engine_task.cancel()
            if transport == "zmq":
                await link.aclose()

    asyncio.run(_run_all())


@app.command()
def chat(
    model: Annotated[Optional[str], typer.Option("--model", "-m")] = None,
    server: Annotated[
        str, typer.Option("--server", help="Server URL to connect to.")
    ] = "http://localhost:8000",
) -> None:
    """Chat with a model interactively via the running server."""
    from kiln.chat import run_chat

    run_chat(server_url=server, model=model)


mcp_app = typer.Typer(help="MCP server commands.", no_args_is_help=True)
app.add_typer(mcp_app, name="mcp")


@mcp_app.command("serve")
def mcp_serve() -> None:
    """Start the Kiln MCP server on stdio transport."""
    from kiln.mcp_server import run_stdio

    asyncio.run(run_stdio())


env_app = typer.Typer(help="Environment variable inventory.", no_args_is_help=True)
app.add_typer(env_app, name="env")


@env_app.command("scan")
def env_scan(
    path: Annotated[
        str, typer.Argument(help="Directory or file to scan.")
    ] = "src/kiln",
    output: Annotated[
        Optional[str],
        typer.Option("--output", "-o", help="Write manifest JSON to this path."),
    ] = None,
    include_tests: Annotated[
        bool, typer.Option("--include-tests", help="Include tests/ directory.")
    ] = False,
) -> None:
    """Scan Python files for env var usage (os.environ, os.getenv, etc.)."""
    from kiln.env_inventory import scan_directory, scan_file, write_manifest

    target = Path(path)
    if target.is_file():
        from kiln.env_inventory import EnvInventory
        usages = scan_file(str(target))
        inventory = EnvInventory(
            variables=usages,
            source_root=str(target),
            file_count=1,
        )
    elif target.is_dir():
        inventory = scan_directory(
            str(target),
            include_tests=include_tests,
        )
    else:
        console.print(f"[red]Path not found: {path}[/red]")
        raise typer.Exit(exitcodes.USAGE)

    console.print(
        f"[dim]Scanned {inventory.file_count} files, "
        f"found {len(inventory.variables)} env var usages "
        f"across {len(inventory.unique_vars())} unique variables.[/dim]"
    )

    if output:
        write_manifest(inventory, output)
        console.print(f"[green]Manifest written to {output}[/green]")
    else:
        # Pretty print to console
        for name, info in sorted(inventory.unique_vars().items()):
            default_str = f" (default={info['default']})" if info.get("default") else ""
            console.print(f"  {name}{default_str}")
            for src in info["sources"]:
                console.print(f"    {src['file']}:{src['line']} [{src['accessor']}]")


@env_app.command("drift")
def env_drift(
    manifest: Annotated[str, typer.Argument(help="Path to manifest JSON file.")],
    path: Annotated[
        str, typer.Option("--path", help="Directory to scan.")
    ] = "src/kiln",
) -> None:
    """Compare a saved manifest against current env var usage."""
    from kiln.env_inventory import detect_drift, scan_directory

    inventory = scan_directory(path)
    result = detect_drift(manifest, inventory)

    if result["status"] == "error":
        console.print(f"[red]{result['message']}[/red]")
        raise typer.Exit(exitcodes.RUNTIME)

    if not result["drifted"]:
        console.print(
            f"[green]No drift detected.[/green] "
            f"Manifest has {result['old_count']} vars, codebase has {result['new_count']}."
        )
        return

    console.print("[yellow]Drift detected![/yellow]")
    console.print(f"  Old manifest: {result['old_count']} vars")
    console.print(f"  Current:      {result['new_count']} vars")
    if result["added"]:
        console.print(f"  [green]Added:[/green] {', '.join(result['added'])}")
    if result["removed"]:
        console.print(f"  [red]Removed:[/red] {', '.join(result['removed'])}")
    raise typer.Exit(exitcodes.VERDICT_FAIL)


@app.command()
def doctor(
    deep: Annotated[
        bool, typer.Option("--deep", help="Full validation including engine binaries.")
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Structured JSON output.")
    ] = False,
) -> None:
    """Check GPU / memory / deps / environment readiness."""
    from kiln.doctor import run_doctor

    report = run_doctor(deep=deep)

    if json_output:
        import json as json_mod
        console.print(json_mod.dumps(report.to_dict(), indent=2), soft_wrap=True)
    else:
        _print_doctor_report(report)

    if report.status == "fail":
        raise typer.Exit(exitcodes.RUNTIME)
    raise typer.Exit(exitcodes.OK)


def _print_doctor_report(report: Any) -> None:
    from rich.panel import Panel
    from rich.table import Table

    status_color = {"pass": "green", "warn": "yellow", "fail": "red"}.get(
        report.status, "dim"
    )
    console.print(
        Panel(
            f"Status: [{status_color}]{report.status.upper()}[/]",
            title="Kiln Doctor",
        )
    )

    table = Table(show_header=True, header_style="bold")
    table.add_column("Check")
    table.add_column("Status", justify="center")
    table.add_column("Summary")

    for check in report.checks:
        color = {"pass": "green", "warn": "yellow", "fail": "red", "skip": "dim"}.get(
            check.status, "dim"
        )
        table.add_row(
            check.id,
            f"[{color}]{check.status.upper()}[/]",
            check.summary,
        )

    console.print(table)

    fails = [c for c in report.checks if c.status == "fail"]
    if fails:
        console.print(f"\n[red]{len(fails)} issue(s) found.[/]")


@app.command()
def plan(
    json_output: Annotated[
        bool, typer.Option("--json", help="Structured JSON output.")
    ] = False,
    write_config: Annotated[
        Optional[str],
        typer.Option("--write-config", help="Write suggested config to this path."),
    ] = None,
) -> None:
    """Show what this machine can run before downloading anything."""
    from kiln.plan import build_plan, format_plan

    result = build_plan()

    if json_output:
        import json as json_mod
        console.print(json_mod.dumps(result.to_dict(), indent=2), soft_wrap=True)
    else:
        console.print(format_plan(result))

    if write_config:
        import yaml

        cfg_path = Path(write_config)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)

        existing: dict = {}
        if cfg_path.is_file():
            with open(cfg_path) as f:
                existing = yaml.safe_load(f) or {}

        existing.setdefault("serving", {})
        existing["serving"]["backend"] = result.backend
        existing["serving"]["quantization"] = result.quant_recommendation

        with open(cfg_path, "w") as f:
            yaml.dump(existing, f, default_flow_style=False)

        console.print(f"\n[green]Config written to {cfg_path}[/green]")


@app.command()
def benchmark(
    model: Annotated[
        str,
        typer.Option(
            "--model", "-m",
            help="Model path (GGUF for CPU, torch checkpoint for GPU).",
        ),
    ],
    backend: Annotated[
        str,
        typer.Option(
            "--backend",
            help="Backend: cpu (llama.cpp) | cuda | roc | torch | cpu_stream | auto.",
        ),
    ] = "auto",
    requests: Annotated[int, typer.Option("--requests", help="Number of generations to run.")] = 20,
    max_tokens: Annotated[int, typer.Option("--max-tokens", help="Tokens per generation.")] = 128,
    quantization: Annotated[
        str, typer.Option("--quant", "-q", help="Quantization: none|4bit|8bit|gptq|awq")
    ] = "none",
    ctx: Annotated[
        int, typer.Option("--ctx", help="llama.cpp context length (0 = default).")
    ] = 0,
    n_threads: Annotated[
        Optional[int], typer.Option("--n-threads", help="llama.cpp CPU threads.")
    ] = None,
    n_batch: Annotated[
        int, typer.Option("--n-batch", help="llama.cpp prefill batch (0 = default).")
    ] = 0,
    n_ubatch: Annotated[
        int, typer.Option("--n-ubatch", help="llama.cpp micro-batch (0 = default).")
    ] = 0,
    n_gpu_layers: Annotated[
        int, typer.Option("--ngl", help="GPU layers to offload (0 = CPU only).")
    ] = 0,
    flash_attn: Annotated[
        bool, typer.Option("--flash-attn", help="llama.cpp flash attention.")
    ] = False,
    kv_cache_quant: Annotated[
        Optional[str],
        typer.Option("--kv-quant", help="KV cache quant: f16 | q8_0."),
    ] = None,
    mmap: Annotated[
        bool, typer.Option("--mmap/--no-mmap", help="llama.cpp weight memory mapping.")
    ] = True,
    mlock: Annotated[
        bool, typer.Option("--mlock/--no-mlock", help="llama.cpp pin weights in RAM.")
    ] = False,
    low_ram: Annotated[
        bool,
        typer.Option(
            "--low-ram",
            help="cpu_stream: disable prefetch, single-layer residency.",
        ),
    ] = False,
    json_output: Annotated[
        Optional[str], typer.Option("--json", help="Write structured result to this JSON file.")
    ] = None,
) -> None:
    """Run a compulsory serving benchmark (TTFT / tok/s / memory bars).

    Loads the given model into the chosen backend and measures real throughput
    through the serving HTTP surface. The run is compulsory: the backend must
    be registered and the model must load, otherwise it exits 1.
    """
    from kiln.engine.backends import get_backend, list_backends
    from kiln.engine.backends.cpu_stream import register as register_cpu_stream
    from kiln.engine.backends.cuda_native import register as register_cuda
    from kiln.engine.backends.llama_cpp import register as register_cpu

    register_cpu()
    register_cuda()
    register_cpu_stream()

    if requests < 1:
        console.print("[red]--requests must be >= 1.[/red]")
        raise typer.Exit(exitcodes.USAGE)
    if max_tokens < 1:
        console.print("[red]--max-tokens must be >= 1.[/red]")
        raise typer.Exit(exitcodes.USAGE)
    if kv_cache_quant is not None and kv_cache_quant not in ("f16", "q8_0"):
        console.print("[red]--kv-quant must be f16 or q8_0.[/red]")
        raise typer.Exit(exitcodes.USAGE)

    chosen = backend
    if backend == "auto":
        available = list_backends()
        if not available:
            console.print("[red]No backends registered; nothing to benchmark.[/red]")
            raise typer.Exit(exitcodes.RUNTIME)
        chosen = "cpu" if any(b.name == "cpu" for b in available) else available[0].name
    if get_backend(chosen) is None:
        console.print(
            f"[red]Backend {chosen!r} is not available. Registered: "
            f"{', '.join(sorted(b.name for b in list_backends())) or 'none'}.[/red]"
        )
        raise typer.Exit(exitcodes.RUNTIME)

    from kiln.benchmarks import print_report, run_benchmark, write_json

    try:
        console.print(
            f"[dim]Benchmarking backend={chosen} model={model} "
            f"({requests}x{max_tokens} tok, quant={quantization})...[/dim]"
        )
        result = asyncio.run(
            run_benchmark(
                backend=chosen,
                model=model,
                requests=requests,
                max_tokens=max_tokens,
                quantization=quantization,
                n_ctx=ctx if ctx > 0 else None,
                n_threads=n_threads,
                n_batch=n_batch if n_batch > 0 else None,
                n_ubatch=n_ubatch if n_ubatch > 0 else None,
                n_gpu_layers=n_gpu_layers if n_gpu_layers > 0 else None,
                flash_attn=flash_attn,
                use_mmap=mmap,
                use_mlock=mlock,
                kv_cache_quant=kv_cache_quant,
                low_ram=low_ram,
            )
        )
    except Exception as exc:
        text = f"{exc}"
        if "No module named" in text:
            missing = text.split("'")[1] if "'" in text else "the required module"
            hint = (
                "Install the CPU backend with: pip install llama-cpp-python"
                if chosen == "cpu"
                else "Install the GPU backend with: pip install 'kiln-cli[train]' (requires CUDA)"
            )
            console.print(
                f"[red]Could not load backend {chosen!r}: {missing!r} is not installed.[/red]"
            )
            console.print(f"[dim]{hint}[/dim]")
            raise typer.Exit(exitcodes.RUNTIME)
        friendly = map_exception(exc)
        console.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console.print(f"[dim]{friendly.hint}[/dim]")
        raise typer.Exit(friendly.exit_code or exitcodes.RUNTIME)

    print_report(result, console=console)

    if json_output:
        write_json(result, json_output)
        console.print(f"[green]Wrote {json_output}[/green]")


@app.command()
def ship(
    config: Annotated[str, typer.Option("--config", "-c", help="Path to kiln.yaml")],
    metric: Annotated[str, typer.Option("--metric", help="Metric name to evaluate")] = "accuracy",
    value: Annotated[float, typer.Option("--value", help="Measured metric value")] = 0.0,
) -> None:
    """Run the eval gate; exit code carries the SHIP/DON'T-SHIP verdict."""
    from kiln.config.config_sha import recipe_hash
    from kiln.config.schema import load_config
    from kiln.utils.ship_verdict import judge

    try:
        cfg = load_config(config)
    except Exception as exc:
        friendly = map_exception(exc)
        console.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console.print(f"[dim]{friendly.hint}[/dim]")
        raise typer.Exit(friendly.exit_code)

    threshold = cfg.eval.ship.metric_threshold
    verdict = judge(
        metric_name=metric,
        metric_value=value,
        threshold=threshold,
    )

    sha = recipe_hash(cfg)
    console.print(f"[dim]config_sha={sha}[/dim]")
    console.print(f"[dim]{verdict.reason}[/dim]")

    if verdict.is_ship:
        console.print("[green]SHIP[/green]")
        raise typer.Exit(exitcodes.OK)
    else:
        console.print("[red]DON'T-SHIP[/red]")
        raise typer.Exit(exitcodes.VERDICT_FAIL)


@app.command()
def merge(
    adapter: Annotated[
        str, typer.Option("--adapter", "-a", help="Path to LoRA adapter dir")
    ],
    output: Annotated[
        str, typer.Option("--output", "-o", help="Output path for merged model")
    ],
    base_model: Annotated[
        Optional[str],
        typer.Option(
            "--base-model",
            help="Base model (auto-detected from adapter config if omitted)",
        ),
    ] = None,
) -> None:
    """Merge a LoRA adapter into the base model and save as safetensors."""
    from pathlib import Path

    adapter_path = Path(adapter)
    if not adapter_path.is_dir():
        console.print(f"[red]Adapter directory not found: {adapter_path}[/red]")
        raise typer.Exit(exitcodes.USAGE)

    try:
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer

        # Auto-detect base model from adapter config if not provided
        if base_model is None:
            adapter_config_path = adapter_path / "adapter_config.json"
            if not adapter_config_path.exists():
                console.print(
                    "[red]Cannot auto-detect base model: "
                    "adapter_config.json not found.[/red]"
                )
                raise typer.Exit(exitcodes.USAGE)
            import json
            with open(adapter_config_path) as f:
                adapter_cfg = json.load(f)
            base_model = adapter_cfg.get("base_model_name_or_path")
            if not base_model:
                console.print("[red]base_model_name_or_path not in adapter_config.json.[/red]")
                raise typer.Exit(exitcodes.USAGE)

        console.print(f"[dim]Loading base model: {base_model}[/dim]")
        model = AutoModelForCausalLM.from_pretrained(base_model, device_map="auto")
        tokenizer = AutoTokenizer.from_pretrained(base_model)

        console.print(f"[dim]Loading adapter: {adapter_path}[/dim]")
        model = PeftModel.from_pretrained(model, str(adapter_path))

        console.print("[dim]Merging weights...[/dim]")
        model = model.merge_and_unload()

        console.print(f"[dim]Saving to {output}...[/dim]")
        output_path = Path(output)
        output_path.mkdir(parents=True, exist_ok=True)
        model.save_pretrained(str(output_path))
        tokenizer.save_pretrained(str(output_path))

        console.print(f"[green]Merged model saved to {output_path}[/green]")
    except ImportError:
        console.print(
            '[red]Merge requires peft and transformers. '
            'Install with: pip install "kiln-cli[train]"[/red]'
        )
        raise typer.Exit(exitcodes.RUNTIME)
    except Exception as exc:
        friendly = map_exception(exc)
        console.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console.print(f"[dim]{friendly.hint}[/dim]")
        raise typer.Exit(friendly.exit_code)


@app.command()
def export_gguf(
    model_dir: Annotated[str, typer.Argument(help="Path to merged HF model directory")],
    output_dir: Annotated[str, typer.Option("--output-dir", "-o")] = "./gguf",
    quant: Annotated[str, typer.Option("--quant", "-q")] = "Q4_K_M",
    llama_cpp_dir: Annotated[
        Optional[str],
        typer.Option("--llama-cpp-dir", help="Path to llama.cpp (auto-downloaded if omitted)."),
    ] = None,
) -> None:
    """Export a merged HF model to quantized GGUF for CPU serving."""
    from kiln.export import export_gguf as do_export
    from kiln.export import list_quantizations

    if quant not in list_quantizations():
        console.print(
            f"[red]Unknown quantization {quant!r}. "
            f"Available: {', '.join(list_quantizations())}[/red]"
        )
        raise typer.Exit(exitcodes.USAGE)

    try:
        result = do_export(
            model_dir=model_dir,
            output_dir=output_dir,
            quant=quant,
            llama_cpp_dir=llama_cpp_dir,
        )
        size_mb = result.size_bytes / (1024 * 1024)
        console.print(
            f"[green]Exported {result.quant} GGUF:[/green] "
            f"{result.output_path} ({size_mb:.1f} MB)"
        )
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(exitcodes.USAGE)
    except Exception as exc:
        friendly = map_exception(exc)
        console.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console.print(f"[dim]{friendly.hint}[/dim]")
        raise typer.Exit(friendly.exit_code)


@app.command()
def quantize(
    model_dir: Annotated[str, typer.Argument(help="Path to a merged HF model directory")],
    scheme: Annotated[str, typer.Option("--scheme", "-s", help="gptq|awq")] = "gptq",
    output_dir: Annotated[str, typer.Option("--output-dir", "-o")] = "./quantized",
    calibration_data: Annotated[
        str, typer.Option("--calibration-data", "-c", help="JSONL of calibration texts")
    ] = "",
    bits: Annotated[int, typer.Option("--bits")] = 4,
    group_size: Annotated[int, typer.Option("--group-size")] = 128,
) -> None:
    """Quantize a fine-tuned model into a persistent GPTQ/AWQ artifact.

    Calibration data (JSONL, one text per line) is required — quantization
    quality depends on it.  ``awq`` also emits a GGUF for CPU serving.
    """
    from kiln.quant.quantize import QuantJob, _run_quantize

    if not calibration_data:
        console.print(
            "[red]A calibration dataset is required: pass --calibration-data <file.jsonl>.[/red]"
        )
        raise typer.Exit(exitcodes.USAGE)

    try:
        job = QuantJob(
            scheme=scheme,
            model_dir=model_dir,
            output_dir=output_dir,
            calibration_data=calibration_data,
            bits=bits,
            group_size=group_size,
        )
        result = _run_quantize(job)
    except KilnError as exc:
        console.print(f"[red]{exc.message}[/red]")
        if exc.hint:
            console.print(f"[dim]{exc.hint}[/dim]")
        raise typer.Exit(exc.exit_code)
    except Exception as exc:
        friendly = map_exception(exc)
        console.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console.print(f"[dim]{friendly.hint}[/dim]")
        raise typer.Exit(friendly.exit_code)

    console.print(f"[green]Quantized ({result.scheme}) artifacts:[/green]")
    for path, size in zip(result.output_paths, result.sizes_bytes):
        console.print(f"  {path} ({size / (1024 * 1024):.1f} MB)")


@app.command("recipe-list")
def recipe_list() -> None:
    """List the built-in training recipes from the catalog."""
    from kiln.recipes import load_catalog

    recipes = load_catalog()
    if not recipes:
        console.print("[dim]No recipes in catalog.[/dim]")
        return
    from rich.table import Table

    table = Table(title="Kiln recipes")
    for col in ("name", "kind", "epochs", "lr", "quant", "stream"):
        table.add_column(col)
    for r in recipes:
        table.add_row(
            r.name, r.kind, str(r.epochs), f"{r.lr:g}", r.quantization,
            "yes" if r.layer_streaming else "no",
        )
    console.print(table)


@app.command("recipe-get")
def recipe_get(
    name: Annotated[str, typer.Argument(help="Recipe name")],
) -> None:
    """Show one recipe's fields."""
    from kiln.recipes import get

    try:
        r = get(name)
    except KeyError:
        console.print(f"[red]Unknown recipe {name!r}.[/red]")
        raise typer.Exit(exitcodes.USAGE)
    console.print(f"[green]{r.name}[/green] ({r.kind})")
    console.print(f"  model={r.model} dataset={r.dataset} epochs={r.epochs} lr={r.lr:g}")
    console.print(
        f"  quantization={r.quantization} layer_streaming={r.layer_streaming}"
    )


def run() -> None:
    """Console-script entry point: bootstrap, then run the app."""
    force_utf8_stdio()
    try:
        app()
    except KeyboardInterrupt:
        console_err.print("\n[yellow]Interrupted.[/yellow]")
        raise SystemExit(130) from None
    except Exception as exc:  # noqa: BLE001 - single mapped exit path
        friendly = map_exception(exc)
        console_err.print(f"[red]{friendly.message}[/red]")
        if friendly.hint:
            console_err.print(f"[dim]{friendly.hint}[/dim]")
        raise SystemExit(friendly.exit_code) from exc


if __name__ == "__main__":
    run()
