"""Turns a results file into metrics, without LLM calls.

    python -m evals.report evals/results/<file>.jsonl

Labels and thresholds come from the dataset as it is now, so correcting one only needs a new report.
"""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from app.models.triage import MatchResult
from app.services.triage_service import ProviderScores, decide
from evals.dataset import Case, Category, Dataset, load_dataset
from evals.results_file import Header, Record, inputs_hash, read_results

CONSENSUS = "consensus"


class Outcome(StrEnum):
    CORRECT_RUN = "correct Run"
    WRONG_RUN = "wrong Run"
    MISSED = "missed"
    CORRECT_UNMATCHED = "correct UNMATCHED"
    # A provider error. Production would retry, so it says nothing about accuracy.
    ERROR = "error"


@dataclass(frozen=True)
class Trial:
    """What one system (a provider alone, or the consensus) decided for one repeat of a case."""

    system: str
    case: Case
    selected: str | None
    outcome: Outcome


def judge(expected: str | None, selected: str | None) -> Outcome:
    if selected is None:
        return Outcome.CORRECT_UNMATCHED if expected is None else Outcome.MISSED
    return Outcome.CORRECT_RUN if selected == expected else Outcome.WRONG_RUN


def build_trials(dataset: Dataset, header: Header, records: list[Record]) -> list[Trial]:
    """Applies Triage's own decision rule to the saved scores."""
    version_ids = {d.key: d.version_id for d in dataset.definitions}
    keys = {d.version_id: d.key for d in dataset.definitions}
    thresholds = {d.version_id: d.confidence_threshold for d in dataset.definitions}
    saved = {
        record.call: ProviderScores(
            record.provider,
            header.models[record.provider],
            [
                MatchResult(version_id=version_ids[key], match_confidence=confidence)
                for key, confidence in record.scores.items()
            ],
        )
        for record in records
        if record.scores is not None
    }
    systems = {name: [name] for name in header.models}
    if len(header.models) > 1:
        systems[CONSENSUS] = list(header.models)

    trials = []
    for case in dataset.cases:
        if case.split != header.split:
            continue
        for repeat in range(1, header.repeats + 1):
            for system, providers in systems.items():
                scores = [saved.get((case.id, repeat, provider)) for provider in providers]
                if None in scores:
                    trials.append(Trial(system, case, None, Outcome.ERROR))
                    continue
                version_id = decide(scores, thresholds)
                selected = None if version_id is None else keys[version_id]
                trials.append(Trial(system, case, selected, judge(case.expected, selected)))
    return trials


def _ratio(part: int, whole: int) -> str:
    # No Runs at all has no precision; 0% or 100% would both mislead.
    return f"{part / whole:.1%} ({part}/{whole})" if whole else "n/a"


def format_report(header: Header, trials: list[Trial]) -> str:
    models = ", ".join(f"{name} = {model}" for name, model in header.models.items())
    lines = [
        f"Split {header.split}, {header.repeats} repeats, prompt {header.prompt_hash}",
        f"Models: {models}",
        "",
        "| System | Precision | Recall | Wrong Runs | Missed | Correct UNMATCHED | Errors |",
        "|---|---|---|---|---|---|---|",
    ]
    by_system: defaultdict[str, list[Trial]] = defaultdict(list)
    for trial in trials:
        by_system[trial.system].append(trial)

    for system, group in by_system.items():
        count = Counter(trial.outcome for trial in group)
        correct, wrong = count[Outcome.CORRECT_RUN], count[Outcome.WRONG_RUN]
        # Out of every trial with a right definition, wrong picks included.
        matchable = sum(t.case.expected is not None and t.outcome != Outcome.ERROR for t in group)
        lines.append(
            f"| {system} | {_ratio(correct, correct + wrong)} | {_ratio(correct, matchable)} "
            f"| {wrong} | {count[Outcome.MISSED]} | {count[Outcome.CORRECT_UNMATCHED]} "
            f"| {count[Outcome.ERROR]} |"
        )

    lines += ["", "Correct decisions by category", "", f"| Category | {' | '.join(by_system)} |"]
    lines.append("|---" * (len(by_system) + 1) + "|")
    for category in Category:
        cells = []
        for group in by_system.values():
            scored = [
                t for t in group if t.case.category == category and t.outcome != Outcome.ERROR
            ]
            right = sum(
                t.outcome in (Outcome.CORRECT_RUN, Outcome.CORRECT_UNMATCHED) for t in scored
            )
            cells.append(_ratio(right, len(scored)))
        lines.append(f"| {category} | {' | '.join(cells)} |")

    lines += ["", "Mistakes (times seen across repeats)"]
    mistakes = Counter(
        (t.outcome, t.system, t.case.id, t.case.expected, t.selected, t.case.request)
        for t in trials
        if t.outcome in (Outcome.WRONG_RUN, Outcome.MISSED)
    )
    # Wrong Runs first: they're the costly kind (ADR 0003).
    for mistake, times in sorted(
        mistakes.items(), key=lambda item: (item[0][0] != Outcome.WRONG_RUN, item[0][1:3])
    ):
        outcome, system, case_id, expected, selected, request = mistake
        lines.append(
            f"- {outcome} x{times}, {system}, {case_id}: "
            f"expected {expected or 'UNMATCHED'}, got {selected or 'UNMATCHED'}: {request}"
        )
    if not mistakes:
        lines.append("- none")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Report on a results file (no LLM calls)")
    parser.add_argument("file", type=Path)
    args = parser.parse_args()

    dataset = load_dataset()
    header, records = read_results(args.file)
    cases = [case for case in dataset.cases if case.split == header.split]
    if inputs_hash(dataset, cases) != header.inputs_hash:
        parser.error("the catalogue or requests changed since this run, so its scores don't apply")
    print(format_report(header, build_trials(dataset, header, records)))


if __name__ == "__main__":
    main()
