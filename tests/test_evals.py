"""The evaluation set and its tools, with fake providers: no LLM call and no database."""

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.models.triage import Candidate, MatchResult
from app.services.triage_service import ProviderScores, decide
from evals.dataset import Category, Dataset, Split, load_dataset
from evals.report import CONSENSUS, Outcome, build_trials, format_report, judge
from evals.results_file import Header, Record, append_line, inputs_hash, read_results
from evals.run import MAX_CONSECUTIVE_ERRORS, make_header, run
from tests.fakes import FakeProvider

LAPTOP = {
    "key": "laptop",
    "name": "Laptop",
    "description": "Provide a laptop",
    "sample_requests": ["I need a laptop"],
    "confidence_threshold": "0.80",
}
SCREEN = {**LAPTOP, "key": "screen", "name": "Screen", "sample_requests": ["I need a screen"]}


def make_case(case_id: str, expected: str | None, request: str | None = None) -> dict:
    return {
        "id": case_id,
        "request": request or f"Request {case_id}",
        "expected": expected,
        "category": "clear",
        "split": "dev",
    }


def make_dataset(*cases: dict) -> Dataset:
    return Dataset.model_validate({"definitions": [SCREEN, LAPTOP], "cases": cases})


class ScriptedProvider(FakeProvider):
    """Scores by request: the key given for it gets 0.90, the rest 0.10. An unknown one raises."""

    def __init__(self, name: str, dataset: Dataset, choices: dict[str, str | None]) -> None:
        super().__init__(name)
        self.keys = {d.version_id: d.key for d in dataset.definitions}
        self.choices = choices

    async def score(self, request: str, candidates: list[Candidate]) -> list[MatchResult]:
        self.calls.append((request, candidates))
        if request not in self.choices:
            raise RuntimeError("quota")
        chosen = self.choices[request]
        return [
            MatchResult(
                version_id=c.version_id,
                match_confidence=Decimal("0.90" if self.keys[c.version_id] == chosen else "0.10"),
            )
            for c in candidates
        ]


def start_run(
    path: Path, dataset: Dataset, providers: list[FakeProvider], repeats: int = 1
) -> Header:
    header = make_header(providers, dataset, Split.DEV, repeats)
    append_line(path, header)
    asyncio.run(run(providers, dataset, header, path, interval=0))
    return header


# The real dataset


def test_dataset_covers_every_category_and_definition_in_both_splits() -> None:
    dataset = load_dataset()

    for split in Split:
        cases = [case for case in dataset.cases if case.split == split]
        assert {case.category for case in cases} == set(Category)
        assert {case.expected for case in cases} == {d.key for d in dataset.definitions} | {None}


@pytest.mark.parametrize("category", [Category.OUT_OF_SCOPE, Category.AMBIGUOUS])
def test_cases_without_a_right_definition_expect_unmatched(category: Category) -> None:
    assert {c.expected for c in load_dataset().cases if c.category == category} == {None}


# Validation


@pytest.mark.parametrize(
    "cases",
    [
        [make_case("a", "printer")],
        [make_case("a", None), make_case("a", None)],
        [make_case("a", "laptop", request="i need a LAPTOP")],
        [{k: v for k, v in make_case("a", None).items() if k != "expected"}],
    ],
    ids=["unknown label", "repeated ID", "copied Sample Request", "missing label"],
)
def test_bad_cases_are_rejected(cases: list[dict]) -> None:
    with pytest.raises(ValidationError):
        make_dataset(*cases)


def test_labels_and_thresholds_dont_invalidate_scores() -> None:
    before = make_dataset(make_case("a", "laptop"))
    relabelled = make_dataset(make_case("a", None))
    relabelled.definitions[0].confidence_threshold = Decimal("0.50")
    reworded = make_dataset(make_case("a", "laptop", request="Something else"))

    assert inputs_hash(relabelled, relabelled.cases) == inputs_hash(before, before.cases)
    assert inputs_hash(reworded, reworded.cases) != inputs_hash(before, before.cases)


# The shared decision rule


def test_decide_needs_every_provider_to_choose_the_same_version() -> None:
    dataset = make_dataset(make_case("a", None))
    screen, laptop = (d.version_id for d in dataset.definitions)
    thresholds = {screen: Decimal("0.80"), laptop: Decimal("0.80")}

    def chooses(version_id: object, confidence: str = "0.90") -> ProviderScores:
        score = MatchResult(version_id=version_id, match_confidence=Decimal(confidence))
        return ProviderScores("fake", "fake-model", [score])

    assert decide([chooses(laptop), chooses(laptop)], thresholds) == laptop
    assert decide([chooses(laptop), chooses(screen)], thresholds) is None
    assert decide([chooses(laptop), chooses(laptop, "0.79")], thresholds) is None
    assert decide([chooses(laptop, "0.10"), chooses(laptop, "0.10")], thresholds) is None
    assert decide([], thresholds) is None


# Running


def test_run_saves_every_score_by_key(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    dataset = make_dataset(make_case("a", "laptop"))
    provider = ScriptedProvider("one", dataset, {"Request a": "laptop"})

    header = start_run(path, dataset, [provider], repeats=2)

    saved_header, records = read_results(path)
    assert saved_header == header
    assert [r.call for r in records] == [("a", 1, "one"), ("a", 2, "one")]
    assert records[0].scores == {"laptop": Decimal("0.90"), "screen": Decimal("0.10")}
    # The repository's order, which is part of the prompt.
    assert [c.name for c in provider.calls[0][1]] == ["Laptop", "Screen"]


def test_run_skips_the_other_split(tmp_path: Path) -> None:
    dataset = make_dataset(make_case("a", None), {**make_case("b", None), "split": "test"})
    provider = ScriptedProvider("one", dataset, {"Request a": None, "Request b": None})

    start_run(tmp_path / "run.jsonl", dataset, [provider])

    assert [request for request, _ in provider.calls] == ["Request a"]


def test_resume_repeats_only_failed_calls(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    dataset = make_dataset(make_case("a", "laptop"), make_case("b", "screen"))
    first = ScriptedProvider("one", dataset, {"Request a": "laptop"})
    header = start_run(path, dataset, [first])
    _, records = read_results(path)
    assert "quota" in next(r.error for r in records if r.case_id == "b")

    second = ScriptedProvider("one", dataset, {"Request b": "screen"})
    asyncio.run(run([second], dataset, header, path, interval=0))

    assert [request for request, _ in second.calls] == ["Request b"]
    _, records = read_results(path)
    assert len(records) == 2
    assert all(r.scores is not None for r in records)


def test_provider_that_only_fails_is_stopped_alone(tmp_path: Path) -> None:
    cases = [make_case(str(n), None) for n in range(MAX_CONSECUTIVE_ERRORS + 3)]
    dataset = make_dataset(*cases)
    failing = ScriptedProvider("failing", dataset, {})
    working = ScriptedProvider("working", dataset, {case["request"]: None for case in cases})

    start_run(tmp_path / "run.jsonl", dataset, [failing, working])

    assert len(failing.calls) == MAX_CONSECUTIVE_ERRORS
    assert len(working.calls) == len(cases)


# Reporting


@pytest.mark.parametrize(
    ("expected", "selected", "outcome"),
    [
        ("laptop", "laptop", Outcome.CORRECT_RUN),
        ("laptop", "screen", Outcome.WRONG_RUN),
        (None, "screen", Outcome.WRONG_RUN),
        ("laptop", None, Outcome.MISSED),
        (None, None, Outcome.CORRECT_UNMATCHED),
    ],
)
def test_judge(expected: str | None, selected: str | None, outcome: Outcome) -> None:
    assert judge(expected, selected) == outcome


def test_report_compares_each_provider_with_the_consensus(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    # Request d fails for "two" only.
    dataset = make_dataset(
        make_case("a", "laptop"),
        make_case("b", "laptop"),
        make_case("c", None),
        make_case("d", "screen"),
    )
    one = ScriptedProvider(
        "one",
        dataset,
        {"Request a": "laptop", "Request b": "screen", "Request c": "screen", "Request d": None},
    )
    two = ScriptedProvider(
        "two", dataset, {"Request a": "laptop", "Request b": "laptop", "Request c": None}
    )

    start_run(path, dataset, [one, two])
    header, records = read_results(path)
    trials = build_trials(dataset, header, records)

    outcomes = {(t.system, t.case.id): t.outcome for t in trials}
    assert outcomes[CONSENSUS, "a"] == Outcome.CORRECT_RUN
    assert outcomes[CONSENSUS, "b"] == Outcome.MISSED
    assert outcomes[CONSENSUS, "c"] == Outcome.CORRECT_UNMATCHED
    # Not UNMATCHED: an outage isn't a judgement.
    assert outcomes[CONSENSUS, "d"] == Outcome.ERROR
    report = format_report(header, trials)
    assert "| one | 33.3% (1/3) | 33.3% (1/3) | 2 | 1 | 0 | 0 |" in report
    assert "| two | 100.0% (2/2) | 100.0% (2/2) | 0 | 0 | 1 | 1 |" in report
    assert "| consensus | 100.0% (1/1) | 50.0% (1/2) | 0 | 1 | 1 | 1 |" in report
    assert "wrong Run x1, one, b: expected laptop, got screen: Request b" in report


def test_report_without_runs_has_no_precision(tmp_path: Path) -> None:
    dataset = make_dataset(make_case("a", None))
    header = make_header([FakeProvider("one")], dataset, Split.DEV, 1)
    record = Record(
        case_id="a", repeat=1, provider="one", scores={"laptop": "0.10", "screen": "0.10"}
    )

    report = format_report(header, build_trials(dataset, header, [record]))

    assert "| one | n/a | n/a | 0 | 0 | 1 | 0 |" in report
    # One provider has no consensus to compare with.
    assert CONSENSUS not in report
