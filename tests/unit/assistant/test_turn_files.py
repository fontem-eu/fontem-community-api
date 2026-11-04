"""A turn's look-ups, as files for `calculate`."""
from __future__ import annotations

import json

from src.assistant import tool_budget, turn_files
from src.assistant.turn_files import TurnFiles


def test_a_table_becomes_csv():
    files = TurnFiles()
    raw = json.dumps({"columns": ["geo", "v"], "rows": [["FR", 1.5], ["DE", None]]})
    shown = json.loads(files.add(raw, raw))
    assert "q1.csv" in shown["saved_as"] and "2 rows" in shown["saved_as"]
    assert files.all()["q1.csv"].splitlines() == ["geo,v", "FR,1.5", "DE,"]


def test_what_parsed_still_parses():
    """The scripted model and anything else that reads a result (ASSIST-23)."""
    raw = json.dumps({"companies": [{"gmr_id": "x"}]})
    shown = json.loads(TurnFiles().add(raw, raw))
    assert shown["companies"] == [{"gmr_id": "x"}]


def test_a_cut_cannot_reach_the_file_name():
    raw = '{"companies": [' + '"x", ' * 1000 + '"y"]}'
    shown = TurnFiles().add(raw, raw[:50])
    assert shown.startswith('{"saved_as": "q1.json')


def test_an_empty_object_is_not_broken():
    assert TurnFiles().add("{}", "{}").startswith("{}\n[saved as q1.json")


def test_rows_as_mappings_and_columns_as_objects_are_tables_too():
    files = TurnFiles()
    raw = json.dumps({"columns": [{"name": "geo"}], "rows": [{"geo": "FR"}]})
    files.add(raw, raw)
    assert files.all()["q1.csv"].splitlines() == ["geo", "FR"]


def test_anything_else_stays_json():
    files = TurnFiles()
    raw = '{"id": "x", "contracts": []}'
    assert "q1.json" in files.add(raw, raw)
    assert files.all()["q1.json"] == raw


def test_text_that_is_not_json_is_kept_and_noted_at_the_end():
    files = TurnFiles()
    assert files.add("plain words", "plain words") == (
        "plain words\n[saved as q1.json (JSON): `calculate` can read it]")
    assert files.all()["q1.json"] == "plain words"


def test_a_failed_look_up_is_no_data():
    files = TurnFiles()
    raw = '{"error": "no such table"}'
    assert files.add(raw, raw) == raw
    assert not files.all()


def test_names_follow_the_order_of_the_turn():
    files = TurnFiles()
    files.add('{"a": 1}', "")
    table = json.dumps({"columns": ["c"], "rows": [[1]]})
    files.add(table, "")
    assert set(files.all()) == {"q1.json", "q2.csv"}


def test_the_oldest_goes_when_the_turn_holds_too_much(monkeypatch):
    monkeypatch.setattr(turn_files, "MAX_BYTES", 20)
    files = TurnFiles()
    files.add('"aaaaaaaaaaaaaaa"', "")
    files.add('"bbbbbbbbbbbbbbb"', "")
    assert set(files.all()) == {"q2.json"}


def test_one_result_too_big_to_keep_says_nothing(monkeypatch):
    monkeypatch.setattr(turn_files, "MAX_BYTES", 5)
    assert TurnFiles().add('"aaaaaaaaaaaaaaa"', "shown") == "shown"


def test_a_turn_without_python_keeps_nothing():
    assert tool_budget.new_turn_budget(10).files is None


def test_each_turn_has_its_own():
    one = tool_budget.new_turn_budget(10, python=True)
    two = tool_budget.new_turn_budget(10, python=True)
    one.files.add('{"a": 1}', "")
    assert one.files.all() and not two.files.all()
    assert one[1] == 10
