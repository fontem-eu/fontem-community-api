"""A turn's look-ups, as files for `calculate`."""
from __future__ import annotations

import json

from src.assistant import tool_budget, turn_files
from src.assistant.turn_files import TurnFiles


def test_a_table_becomes_csv():
    files = TurnFiles()
    note = files.add(json.dumps({"columns": ["geo", "v"], "rows": [["FR", 1.5], ["DE", None]]}))
    assert "q1.csv" in note and "2 rows" in note
    assert files.all()["q1.csv"].splitlines() == ["geo,v", "FR,1.5", "DE,"]


def test_rows_as_mappings_and_columns_as_objects_are_tables_too():
    files = TurnFiles()
    files.add(json.dumps({"columns": [{"name": "geo"}], "rows": [{"geo": "FR"}]}))
    assert files.all()["q1.csv"].splitlines() == ["geo", "FR"]


def test_anything_else_stays_json():
    files = TurnFiles()
    assert "q1.json" in files.add('{"id": "x", "contracts": []}')
    assert files.all()["q1.json"] == '{"id": "x", "contracts": []}'


def test_text_that_is_not_json_is_kept_as_it_came():
    files = TurnFiles()
    files.add("plain words")
    assert files.all()["q1.json"] == "plain words"


def test_a_failed_look_up_is_no_data():
    files = TurnFiles()
    assert files.add('{"error": "no such table"}') == ""
    assert not files.all()


def test_names_follow_the_order_of_the_turn():
    files = TurnFiles()
    files.add('{"a": 1}')
    files.add(json.dumps({"columns": ["c"], "rows": [[1]]}))
    assert set(files.all()) == {"q1.json", "q2.csv"}


def test_the_oldest_goes_when_the_turn_holds_too_much(monkeypatch):
    monkeypatch.setattr(turn_files, "MAX_BYTES", 20)
    files = TurnFiles()
    files.add('"aaaaaaaaaaaaaaa"')
    files.add('"bbbbbbbbbbbbbbb"')
    assert set(files.all()) == {"q2.json"}


def test_one_result_too_big_to_keep_says_nothing(monkeypatch):
    monkeypatch.setattr(turn_files, "MAX_BYTES", 5)
    files = TurnFiles()
    assert files.add('"aaaaaaaaaaaaaaa"') == ""


def test_a_turn_without_python_keeps_nothing():
    assert tool_budget.new_turn_budget(10).files is None


def test_each_turn_has_its_own():
    one = tool_budget.new_turn_budget(10, python=True)
    two = tool_budget.new_turn_budget(10, python=True)
    one.files.add('{"a": 1}')
    assert one.files.all() and not two.files.all()
    assert one[1] == 10
