"""Scores the evaluation set with the real Triage Providers and saves every score.

    python -m evals.run --split dev
    python -m evals.run --resume evals/results/<file>.jsonl

Costs money: one LLM call per case, repeat and provider. evals/report.py turns the file into
metrics without further calls.
"""

import argparse
import asyncio
from datetime import UTC, datetime
from pathlib import Path

from app.providers.factory import build_providers
from app.providers.triage_provider import TriageProvider
from app.services.triage_service import score_ticket
from evals.dataset import EVALS_DIR, Case, Dataset, Split, load_dataset
from evals.results_file import (
    Header,
    Record,
    append_line,
    inputs_hash,
    prompt_hash,
    read_results,
)

RESULTS_DIR = EVALS_DIR / "results"
# Stop asking a provider that only fails, e.g. once its daily quota is used up.
MAX_CONSECUTIVE_ERRORS = 5
# Rate-limit errors can carry a page of JSON.
MAX_ERROR_LENGTH = 300


async def score_case(provider: TriageProvider, dataset: Dataset, case: Case, repeat: int) -> Record:
    """One provider alone, so its failure doesn't discard another's scores as it would in Triage."""
    record = Record(case_id=case.id, repeat=repeat, provider=provider.name)
    try:
        [result] = await score_ticket([provider], case.request, dataset.candidates())
    except TimeoutError:
        record.error = "TimeoutError"
    except ExceptionGroup as group:
        record.error = "; ".join(repr(e) for e in group.exceptions)[:MAX_ERROR_LENGTH]
    except ValueError as e:
        record.error = repr(e)[:MAX_ERROR_LENGTH]
    else:
        keys = {d.version_id: d.key for d in dataset.definitions}
        record.scores = {keys[s.version_id]: s.match_confidence for s in result.scores}
    return record


async def run_provider(
    provider: TriageProvider,
    dataset: Dataset,
    calls: list[tuple[Case, int]],
    path: Path,
    interval: float,
) -> None:
    """One call at a time, at least `interval` seconds between starts."""
    errors_in_a_row = 0
    for number, (case, repeat) in enumerate(calls, start=1):
        # Started before the call, so a slow answer counts towards the interval.
        pause = asyncio.create_task(asyncio.sleep(interval))
        record = await score_case(provider, dataset, case, repeat)
        append_line(path, record)
        print(f"{provider.name} {number}/{len(calls)} {case.id} {record.error or 'ok'}", flush=True)
        errors_in_a_row = errors_in_a_row + 1 if record.error else 0
        if errors_in_a_row == MAX_CONSECUTIVE_ERRORS:
            print(f"{provider.name}: stopped after {errors_in_a_row} errors in a row; use --resume")
            pause.cancel()
            return
        if number < len(calls):
            await pause
        else:
            pause.cancel()


async def run(
    providers: list[TriageProvider], dataset: Dataset, header: Header, path: Path, interval: float
) -> None:
    """Makes every call the file has no scores for. Providers run side by side."""
    _, records = read_results(path)
    done = {record.call for record in records if record.scores is not None}
    cases = [case for case in dataset.cases if case.split == header.split]
    async with asyncio.TaskGroup() as group:
        for provider in providers:
            calls = [
                (case, repeat)
                for repeat in range(1, header.repeats + 1)
                for case in cases
                if (case.id, repeat, provider.name) not in done
            ]
            group.create_task(run_provider(provider, dataset, calls, path, interval))


def make_header(
    providers: list[TriageProvider], dataset: Dataset, split: Split, repeats: int
) -> Header:
    cases = [case for case in dataset.cases if case.split == split]
    return Header(
        split=split,
        repeats=repeats,
        models={provider.name: provider.model for provider in providers},
        prompt_hash=prompt_hash(),
        inputs_hash=inputs_hash(dataset, cases),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Score the evaluation set (makes LLM calls)")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--split", type=Split, choices=list(Split))
    target.add_argument("--resume", type=Path, metavar="FILE", help="finish an earlier run")
    parser.add_argument("--repeats", type=int, default=3, help="ignored with --resume")
    parser.add_argument(
        "--interval", type=float, default=4.0, help="seconds between calls to one provider"
    )
    args = parser.parse_args()

    dataset = load_dataset()
    providers = build_providers()
    if args.resume:
        path = args.resume
        saved, _ = read_results(path)
        header = make_header(providers, dataset, saved.split, saved.repeats)
        # Mixing two prompts, models or catalogues in one file would make its metrics meaningless.
        if header != saved:
            parser.error("the prompt, dataset or providers changed since this run; start a new one")
    else:
        header = make_header(providers, dataset, args.split, args.repeats)
        RESULTS_DIR.mkdir(exist_ok=True)
        path = RESULTS_DIR / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{args.split}.jsonl"
        append_line(path, header)
    asyncio.run(run(providers, dataset, header, path, args.interval))
    print(f"\npython -m evals.report {path}")


if __name__ == "__main__":
    main()
