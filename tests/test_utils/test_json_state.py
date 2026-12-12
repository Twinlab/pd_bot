"""Проверки совместимости снимков при общей атомарной записи."""

from pathlib import Path

import pytest
from pydantic import BaseModel

from utils.json_state import save_snapshot, write_atomic


class _State(BaseModel):
    title: str
    values: list[int]


@pytest.mark.parametrize("indent", [None, 2])
def test_existing_json_format_is_preserved(tmp_path: Path, indent: int | None) -> None:
    path = tmp_path / "nested" / "state.json"
    state = _State(title="Итоги года", values=[3, 5])
    write_atomic(path, state, indent=indent)
    assert path.read_text(encoding="utf-8") == state.model_dump_json(indent=indent)
    assert not path.with_suffix(".tmp").exists()


async def test_save_snapshot_replaces_previous_content(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    await save_snapshot(path, _State(title="До", values=[1, 2, 3]))
    updated = _State(title="После", values=[])
    await save_snapshot(path, updated)
    assert _State.model_validate_json(path.read_bytes()) == updated
    assert path.read_text(encoding="utf-8") == updated.model_dump_json(indent=2)
