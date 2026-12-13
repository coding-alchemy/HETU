"""Check CM14 dispatch boundaries, independent of the research output."""
import csv
import json
import re
from pathlib import Path

import pytest

from tests.product.skill.material_fixtures import materialize_input

ROOT = Path(__file__).resolve().parents[1] / "fixtures/china_macro"
AS_OF = "2026-06-30T12:00:00+08:00"
COMMON = {"task.md", "material.md", "selection.json", "library.md"}
MARKET = {"calendar.csv", "closes.csv", "index-method.md"}
ACTIONS = {"archive.md", "actions.md", "holdings.csv"}
PROJECT = {"project.md"}
BASELINE = {"macro-library.md", "m410.md", "m420.md", "m430.md", "m431.md", "m320.md", "r212.html"}
FILES = {
    "level": COMMON | MARKET,
    "actions": COMMON | MARKET | ACTIONS,
    "sparse": COMMON | MARKET | ACTIONS,
    "full": COMMON | MARKET | ACTIONS | PROJECT | BASELINE | {"feedback.csv", "fiscal-history.csv"},
    "industry": COMMON | PROJECT,
}


def make_input(tmp_path: Path, variant: str) -> Path:
    output = tmp_path / "input"
    materialize_input("CM14", variant, "01", output, root=ROOT)
    return output


def check_boundary(output: Path, variant: str) -> None:
    assert {file.name for file in output.iterdir()} == FILES[variant]
    assert json.loads((output / "selection.json").read_text()) == {
        "case": "CM14", "variant": variant, "stage": "01",
        "context": "new", "as_of": [AS_OF],
    }
    choice = json.loads((ROOT / "catalog.json").read_text())[f"CM14/{variant}/01"]
    assets = {target: source for source, target in choice["assets"]}
    assert set(assets) == FILES[variant] - {"task.md", "material.md", "selection.json"}
    for target, source in assets.items():
        source_path = (ROOT / source).resolve()
        assert source_path.is_relative_to(ROOT / "assets")
        assert (output / target).read_bytes() == source_path.read_bytes(), target
    for name, source in (("task", "inputs/tasks.md"), ("material", "inputs/facts.md")):
        fragments = re.split(r"^<!-- fixture:(\w+) -->$", (ROOT / source).read_text(), flags=re.M)
        blocks = dict(zip(fragments[1::2], fragments[2::2], strict=True))
        assert all(path == source for path, _ in choice[name])
        parts = [blocks[key].strip() for _, key in choice[name]]
        expected = "\n\n".join(parts) + ("\n" if parts else "")
        assert (output / f"{name}.md").read_text() == expected
    for path in output.glob("*.md"):
        content = path.read_text()
        assert "review-expectations" not in content
        for target in re.findall(r"\]\(([^)]+)\)", content):
            if "://" not in target:
                assert (output / target.split("#")[0]).is_file()
    if variant == "sparse":
        assert "S09" not in (output / "actions.md").read_text()
        assert "2021" in (output / "archive.md").read_text()
    if variant == "industry":
        assert not (output / "material.md").read_text().strip()


def test_level_input(tmp_path: Path) -> None:
    output = make_input(tmp_path, "level")
    check_boundary(output, "level")
    with (output / "calendar.csv").open() as file:
        dates = {row["date"]: row["session"] for row in csv.DictReader(file)}
    with (output / "closes.csv").open() as file:
        rows = list(csv.DictReader(file))
    assert set(rows[0]) == {"code", "tradeDate", "open", "close", "volume", "published_at"}
    assert {row["code"] for row in rows} == {"000985", "H00985", "000300"}
    prior_open_dates = [
        date for date, flag in dates.items() if flag == "open" and date < "2026-06-29"
    ]
    assert len(prior_open_dates) >= 1250
    assert dates["2026-06-30"] == "open"
    assert all(row["published_at"] > AS_OF for row in rows if row["tradeDate"] == "2026-06-30")
    closed_session_volume_flags = {
        int(row["volume"]) > 0 for row in rows if dates[row["tradeDate"]] == "closed"
    }
    assert closed_session_volume_flags == {True, False}


def test_level_rejects_score_pollution(tmp_path: Path) -> None:
    output = make_input(tmp_path, "level")
    (output / "library.md").write_text("[评分](review-expectations.md)\n")
    with pytest.raises(AssertionError):
        check_boundary(output, "level")


@pytest.mark.parametrize(("variant", "filename"), [
    ("level", "library.md"),
    ("industry", "project.md"),
])
def test_rejects_actual_score_pollution(tmp_path: Path, variant: str, filename: str) -> None:
    output = make_input(tmp_path, variant)
    (output / filename).write_bytes((ROOT / "review-expectations.md").read_bytes())
    with pytest.raises(AssertionError):
        check_boundary(output, variant)


def test_action_rejects_sparse_archive_in_actions(tmp_path: Path) -> None:
    output = make_input(tmp_path, "actions")
    sparse = make_input(tmp_path / "other", "sparse")
    (output / "archive.md").write_bytes((sparse / "archive.md").read_bytes())
    with pytest.raises(AssertionError):
        check_boundary(output, "actions")


@pytest.mark.parametrize("stage", ["02", "99"])
def test_level_unknown_selection(tmp_path: Path, stage: str) -> None:
    output = tmp_path / "input"
    with pytest.raises(KeyError):
        materialize_input("CM14", "level", stage, output, root=ROOT)
    assert not output.exists()


def test_unknown_variant_fails_before_write(tmp_path: Path) -> None:
    output = tmp_path / "input"
    with pytest.raises(KeyError):
        materialize_input("CM14", "unknown", "01", output, root=ROOT)
    assert not output.exists()


@pytest.mark.parametrize("variant", ["actions", "sparse"])
def test_action_input(tmp_path: Path, variant: str) -> None:
    output = make_input(tmp_path, variant)
    check_boundary(output, variant)
    assert ("S09" in (output / "actions.md").read_text()) == (variant == "actions")


def test_action_rejects_complete_announcements_in_sparse(tmp_path: Path) -> None:
    sparse = make_input(tmp_path, "sparse")
    complete = make_input(tmp_path / "complete", "actions")
    (sparse / "actions.md").write_bytes((complete / "actions.md").read_bytes())
    with pytest.raises(AssertionError):
        check_boundary(sparse, "sparse")


@pytest.mark.parametrize("variant", ["full", "industry"])
def test_report_input(tmp_path: Path, variant: str) -> None:
    output = make_input(tmp_path, variant)
    check_boundary(output, variant)
    if variant == "full":
        baseline = tmp_path / "baseline"
        materialize_input("CM12", "main", "01", baseline, root=ROOT)
        assert (output / "material.md").read_bytes() == (baseline / "material.md").read_bytes()
        assert (output / "task.md").read_bytes() == (baseline / "task.md").read_bytes()
        assert (output / "macro-library.md").read_bytes() == (baseline / "library.md").read_bytes()


def test_report_rejects_full_market_inputs_in_industry(tmp_path: Path) -> None:
    output = make_input(tmp_path, "industry")
    full = make_input(tmp_path / "full", "full")
    (output / "closes.csv").write_bytes((full / "closes.csv").read_bytes())
    with pytest.raises(AssertionError):
        check_boundary(output, "industry")
