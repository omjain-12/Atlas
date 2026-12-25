import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

from agent import HumanInterventionRequest, MainAgent
from browser_agent import BrowserAgent
from desktop_agent import DesktopAgent

TASK_OBJECTIVE = "Open github, tell me when you have opened the website, i will put the login creds, after login, extract  the links of my last worked repos(5). paste the link in notepad, along with very short discription about that repo/project."


def cli_human_handler(request: HumanInterventionRequest) -> str:
    """Prompt the user in the terminal when MainAgent or a sub-agent requests intervention."""
    print("\n" + "=" * 60)
    print(
        f"[HUMAN INTERVENTION REQUIRED] Source: {request.source_agent.value} ({request.kind.value})"
    )
    print(f"Reason : {request.reason}")
    print(f"Prompt : {request.prompt}")
    if request.context:
        print(f"Context: {request.context}")
    print("Options:", ", ".join(request.options))
    print("=" * 60)
    try:
        reply = input(
            "Your response (or press Enter after completing to continue): "
        ).strip()
    except EOFError:
        return "cancel"
    return reply or "Approved / completed, please continue."


def main() -> int:
    """Run the MainAgent end-to-end task for summarizing the last 5 emails into Desktop via Notepad."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    load_dotenv(ROOT_DIR / ".env")

    agent = MainAgent(
        browser_agent=BrowserAgent,
        desktop_agent=DesktopAgent,
        human_handler=cli_human_handler,
    )

    print(f"Running MainAgent task:\n{TASK_OBJECTIVE}\n")
    result = agent.run(TASK_OBJECTIVE)

    logs_dir = ROOT_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    output_path = logs_dir / "mail_summary_notepad_result.json"
    output_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")

    print(f"Status   : {result.status.value}")
    print(
        f"Steps    : {result.steps_completed}/{result.steps_total} completed ({result.steps_failed} failed)"
    )
    print(f"Summary  : {result.summary}")
    if result.answer:
        print(f"Answer   : {result.answer}")
    if result.errors:
        print(f"Errors   : {result.errors}")
    if result.trace_path:
        print(f"Trace    : {result.trace_path}")
    if result.trace_html_path:
        print(f"HTML     : {result.trace_html_path}")
    if result.artifacts:
        print("Artifacts:")
        for artifact in result.artifacts:
            print(f"  - {artifact.alias}: {artifact.path}")
    print(f"Saved    : {output_path}")

    return 0 if result.status.value == "COMPLETED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
