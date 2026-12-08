import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from desktop_agent.evaluation.runner import main, run_suite
else:
    from .evaluation.runner import main, run_suite

__all__ = ["main", "run_suite"]


if __name__ == "__main__":
    main()
