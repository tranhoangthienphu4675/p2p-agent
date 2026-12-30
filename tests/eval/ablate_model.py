"""Ablation 4: how much thinking of the model is worth in the whole workflow.

    PYTHONPATH=scripts uv run python tests/eval/ablate_model.py RUN.json RUN.json RUN.json

The runs come from run_eval.py with `--thinking` and `--stored-answers FOLDER`. After an outage, run
it again with the same folder, until every call has an answer. See docs/05-eval-spec.md, Section 3.
"""

import sys
from collections.abc import Sequence
from pathlib import Path

from metrics import Policies, Run
from report import OFFICIAL, Report, build_report, load_policies, table
from seed_fatura_to_odoo import MANIFEST

from agent.providers import DEFAULT_MODEL, DEFAULT_THINKING
from golden.models import Case, Manifest


def compare_runs(cases: Sequence[Case], runs: Sequence[Run], policies: Policies) -> list[str]:
    """One column for every run, with the results that miss a release gate in bold."""
    for run in runs:
        refused = [r.case_id for r in run.cases if any(c.status == "FAILED" for c in r.calls)]
        if refused:
            raise ValueError(f"{run.thinking}: no answer for {', '.join(refused)}")
    columns = [_measurements(build_report(cases, run, policies)) for run in runs]
    rows = [[name, *(column[name] for column in columns)] for name in columns[0]]
    names = [
        f"`{run.thinking}`{' (the workflow)' if run.thinking == DEFAULT_THINKING else ''}"
        for run in runs
    ]
    return table(["Thinking level", *names], rows)


def _measurements(report: Report) -> dict[str, str]:
    gates = {
        f"{gate.name}, {gate.target()}": str(gate) if gate.passed else f"**{gate}**"
        for gate in report.gates
    }
    others = {figure.name: str(figure) for area in report.figures.values() for figure in area}
    return gates | others


def main() -> int:
    runs = [Run.model_validate_json(Path(name).read_text("utf-8")) for name in sys.argv[1:]]
    cases = Manifest.model_validate_json(MANIFEST.read_text("utf-8")).cases
    lines = [
        "# Ablation 4: Thinking Level of the Model",
        "",
        f"Made by `tests/eval/ablate_model.py` with `{DEFAULT_MODEL}`, as defined in"
        " `docs/05-eval-spec.md`, Section 3.",
        "",
        *(f"- `{run.thinking}`: run of {run.started_at:%Y-%m-%d %H:%M} UTC" for run in runs),
        "",
        "Results in bold miss their release gate. The latency is that of the answered calls on the"
        " free tier. It changes a lot from hour to hour, so small differences mean nothing.",
        "",
        *compare_runs(cases, runs, load_policies()),
        "",
    ]
    path = OFFICIAL / "ablation_4_model.md"
    path.write_text("\n".join(lines), "utf-8")
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
