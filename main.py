"""ForgeAI Typer CLI entrypoint."""

from __future__ import annotations

from pathlib import Path
import typer

from forgeai.config import check_model_readiness, load_config

app = typer.Typer(
    name="forgeai",
    help="ForgeAI: Autonomous Agent Factory CLI.",
    no_args_is_help=True,
)


@app.command()
def doctor(
    check_ollama: bool = typer.Option(True, help="Check local Ollama endpoint if configured."),
) -> None:
    """Inspect active configuration and check LLM provider readiness (no secrets printed)."""
    cfg = load_config()
    typer.echo(f"Configuration: {cfg.safe_summary()}")
    errors = check_model_readiness(cfg, check_ollama_http=check_ollama)
    if errors:
        typer.echo("Readiness issues detected:")
        for err in errors:
            typer.echo(f"  - {err}")
        raise typer.Exit(code=1)
    typer.echo("All configured models appear ready.")


@app.command()
def factory(
    brief: str = typer.Option(..., "--brief", help="One-paragraph description of the desired agent."),
    docs: Path = typer.Option(..., "--docs", help="Folder containing source documents."),
    non_interactive: bool = typer.Option(
        False, "--non-interactive/--interactive", help="Run unattended or interactive clarification."
    ),
    run_id: str | None = typer.Option(None, "--run-id", help="Optional custom run identifier."),
    max_minutes: float | None = typer.Option(None, "--max-minutes", help="Wall-clock budget in minutes."),
    max_llm_calls: int | None = typer.Option(None, "--max-llm-calls", help="Max LLM calls budget."),
) -> None:
    """Run the end-to-end ForgeAI factory pipeline."""
    from forgeai.factory import run_factory
    from forgeai.schemas import RunStatus

    cfg = load_config(max_minutes=max_minutes, max_llm_calls=max_llm_calls)
    report, run_dir = run_factory(
        brief=brief,
        docs_dir=docs,
        non_interactive=non_interactive,
        run_id=run_id,
        config=cfg,
    )
    typer.echo(f"Run ID: {report.run_id}")
    typer.echo(f"Status: {report.status.value}")
    typer.echo(f"Report (Markdown): {run_dir / 'final_report.md'}")
    typer.echo(f"Report (JSON): {run_dir / 'final_report.json'}")
    if report.status == RunStatus.error:
        typer.echo(f"Error: {report.error_message}", err=True)
        raise typer.Exit(code=1)


@app.command()
def chat(
    definition: Path = typer.Option(..., "--definition", help="Path to agent_definition.json."),
    docs: Path | None = typer.Option(None, "--docs", help="Optional override path to documents folder."),
    question: str | None = typer.Option(None, "--question", "-q", help="Single question mode (prints JSON)."),
) -> None:
    """Run any generated agent definition interactively or in single-question mode."""
    from forgeai.runtime import AgentRunner

    if not definition.exists():
        typer.echo(f"Error: Definition file not found: {definition}", err=True)
        raise typer.Exit(code=1)

    cfg = load_config()
    runner = AgentRunner.from_definition_file(definition_path=definition, docs_dir=docs, config=cfg)

    if question is not None:
        resp = runner.answer(question)
        typer.echo(resp.model_dump_json(indent=2))
        return

    typer.echo(f"Loaded agent: {runner.definition.name} ({runner.definition.agent_id})")
    typer.echo("Type a question, or 'exit' to quit.")
    while True:
        try:
            q = typer.prompt("You")
        except (EOFError, KeyboardInterrupt):
            break
        if q.strip().lower() in {"exit", "quit", ":q"}:
            break
        if not q.strip():
            continue
        resp = runner.answer(q)
        typer.echo(f"\n[{runner.definition.name}] (grounded={resp.grounded}, refused={resp.refused})")
        typer.echo(resp.answer)
        if resp.sources:
            cites = ", ".join(
                f"{s.document}"
                + (f" p.{s.page}" if s.page else "")
                + (f" row {s.row}" if s.row else "")
                + (f" ({s.section})" if s.section else "")
                for s in resp.sources
            )
            typer.echo(f"Sources: {cites}")
        typer.echo("")


if __name__ == "__main__":
    app()
