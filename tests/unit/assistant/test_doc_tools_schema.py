"""The DOC_TOOLS schema is a contract with the model, so pin its shape.

The existing doc-tool tests drive behaviour through the runtime; none of
them assert the tool definitions the model actually receives. Mutation
testing made that concrete: rename a parameter, drop a `required` entry,
or change the widget enum and 96 of 123 mutants survived — the assistant
would start calling tools with parameters that no longer exist, and no
test would notice.

Descriptions are deliberately NOT pinned: they are prompt material and
should stay free to tune. What is pinned is everything a caller binds
to — names, parameter names, types, required-ness, and the enum.
"""
import pytest

from src.assistant import studio_tools
from src.assistant.doc_tools import (
    DOC_TOOLS,
    PROPOSAL_TOOL_ACTIONS,
    WIDGET_TYPES,
)

#: Every document verb takes an optional story_id (2026-11-20): without one
#: it means the story open in the editor, as every call did before stories
#: were reachable by id.
_S = {"story_id": "string"}

# name -> (required params, all params, {param: type})
EXPECTED_TOOLS = {
    "mcp__gmr__list_stories": ([], ["query", "limit"],
                               {"query": "string", "limit": "integer"}),
    "mcp__gmr__create_story": (["title"], ["title", "abstract"],
                               {"title": "string", "abstract": "string"}),
    "mcp__gmr__read_document": ([], ["story_id"], _S),
    "mcp__gmr__set_title": (["title"], ["title", "story_id"], {"title": "string", **_S}),
    "mcp__gmr__set_abstract": (["abstract"], ["abstract", "story_id"],
                               {"abstract": "string", **_S}),
    "mcp__gmr__replace_body": (["content"], ["content", "story_id"],
                               {"content": "string", **_S}),
    # Both positions are optional: a widget with neither still appends,
    # which is what every call did before positions existed. `after_text`
    # names the paragraph to follow and is resolved where the edit is
    # applied; `at_char` is an offset into the last SAVED text.
    "mcp__gmr__insert_widget": (
        ["widget_type", "entityId"],
        ["widget_type", "entityId", "depth", "at_char", "after_text", "story_id"],
        {"widget_type": "string", "entityId": "string", "depth": "integer",
         "at_char": "integer", "after_text": "string", **_S},
    ),
    # Ids only, both required. A Studio plot has no entity to hang off, so
    # it is its own verb rather than a widget_type with a conditionally
    # required entityId — the shape that got propose_edit retired.
    "mcp__gmr__insert_studio_plot": (
        ["project_id", "plot_id"],
        ["project_id", "plot_id", "at_char", "after_text", "story_id"],
        {"project_id": "string", "plot_id": "string", "at_char": "integer",
         "after_text": "string", **_S},
    ),
    # Character-addressed editing. Offsets are into body_text from
    # read_document; see assistant/doc_edit.py for the coordinate space.
    "mcp__gmr__find_in_document": (
        ["substring"], ["substring", "story_id"], {"substring": "string", **_S},
    ),
    "mcp__gmr__replace_part": (
        ["start", "end", "new_text"],
        ["start", "end", "new_text", "story_id"],
        {"start": "integer", "end": "integer", "new_text": "string", **_S},
    ),
}


def _by_name():
    return {t["function"]["name"]: t for t in DOC_TOOLS}


def test_exactly_these_tools_are_advertised():
    assert set(_by_name()) == set(EXPECTED_TOOLS)
    assert len(DOC_TOOLS) == len(EXPECTED_TOOLS), "a tool is defined twice"


@pytest.mark.parametrize("name", sorted(EXPECTED_TOOLS))
def test_tool_shape(name):
    tool = _by_name()[name]
    assert tool["type"] == "function"
    fn = tool["function"]
    params = fn.get("parameters", {})
    required, props, types = EXPECTED_TOOLS[name]

    assert params.get("type") == "object"
    assert "properties" in params, f"{name} declares no properties key"
    assert sorted(params.get("required", [])) == sorted(required)
    assert sorted(params["properties"]) == sorted(props)
    for pname, ptype in types.items():
        assert params["properties"][pname]["type"] == ptype

    # Prompt material must exist, but its wording stays free to tune.
    assert fn.get("description", "").strip(), f"{name} has no description"


def test_every_required_param_is_also_declared():
    for tool in DOC_TOOLS:
        params = tool["function"].get("parameters", {})
        declared = set(params.get("properties", {}))
        for req in params.get("required", []):
            assert req in declared, (
                f"{tool['function']['name']} requires {req!r} but never declares it"
            )


def test_widget_type_enum_matches_the_supported_widgets():
    widget = _by_name()["mcp__gmr__insert_widget"]
    enum = widget["function"]["parameters"]["properties"]["widget_type"]["enum"]
    assert list(enum) == list(WIDGET_TYPES)
    assert WIDGET_TYPES == ("graph_explorer", "contracts_table", "entity_profile")


def test_proposal_actions_map_advertised_tools_to_frontend_actions():
    # Every proposal tool must be a real advertised tool, and the mapping
    # is what the panel matches a tool_result back to its card with.
    assert PROPOSAL_TOOL_ACTIONS == {
        "mcp__gmr__set_title": "set_title",
        "mcp__gmr__set_abstract": "set_abstract",
        "mcp__gmr__replace_body": "replace_body",
        "mcp__gmr__insert_widget": "insert_widget",
        "mcp__gmr__insert_studio_plot": "insert_studio_plot",
        # replace_part is a different VERB with the same frontend action:
        # the server computes the revised body, so what the editor applies
        # is a whole-body swap either way.
        "mcp__gmr__replace_part": "replace_body",
        # Not a document tool: new text for the query open in the Data
        # Studio editor, reviewed there as a diff. Last, because the JS
        # advertised-actions list is pinned to this order.
        "mcp__gmr__studio_propose_query": "propose_query",
    }
    advertised = set(_by_name()) | {studio_tools.PROPOSE_QUERY_TOOL_NAME}
    for tool_name in PROPOSAL_TOOL_ACTIONS:
        assert tool_name in advertised, f"{tool_name} is mapped but not advertised"


def test_no_story_tool_requires_a_story_id():
    # Without one, a verb means the story open in the editor. Requiring it
    # would make the common case -- "fix this paragraph" -- a two-call job.
    for tool in DOC_TOOLS:
        params = tool["function"]["parameters"]
        assert "story_id" not in params.get("required", []), tool["function"]["name"]


def test_tool_names_are_mcp_namespaced():
    for name in _by_name():
        assert name.startswith("mcp__gmr__"), f"{name} is not MCP-namespaced"
