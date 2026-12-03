"""Gemini answers HTTP 400 when one tool schema in the request breaks its rules, and the whole chat fails.

2026-11-28: a cloud:auto chat failed with
`GenerateContentRequest.tools[0].function_declarations[43].parameters.properties[ticks]`.
The tool was test_suite_add. Its `ticks` parameter is an array of strings, but mcp_chat._safe_schema
rewrote the type of every nested property to "object", so Gemini got an OBJECT that carries `items`.

These tests build the Gemini request for every built-in MCP tool through a fake monitor and check each
schema against the rules Gemini enforces. No cloud call: cloud_llm._post is replaced.
"""
import importlib
import os
import pathlib
import sys
import unittest
from unittest import mock

ATLAS_DIR = pathlib.Path(__file__).resolve().parents[1] / "src-tauri" / "resources" / "atlas"
for _path in (ATLAS_DIR, ATLAS_DIR / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import cloud_llm  # noqa: E402
import mcp_chat  # noqa: E402

# Built-in MCP servers, in the order server._mcp_specs() registers them: (server name, module).
BUILT_IN_SERVERS = (
    ("atlas-commander", "mcp_commander"),
    ("browser", "browser_mcp"),
    ("github", "github_mcp"),
    ("gmail", "gmail_mcp"),
    ("test_suite", "test_suite_mcp"),
    ("swarm_workspace", "swarm_workspace_mcp"),
    ("brain", "brain_mcp"),
    ("quality_board", "quality_board"),
)

GEMINI_TYPES = {"STRING", "NUMBER", "INTEGER", "BOOLEAN", "ARRAY", "OBJECT"}
GEMINI_KEYS = {"type", "description", "properties", "required", "items", "enum"}


def _server_tools(module_name):
    """The tools/list rows of one built-in server, read from its module (no subprocess)."""
    module = importlib.import_module(module_name)
    rows = module._tool_definitions() if hasattr(module, "_tool_definitions") else module.TOOLS
    tools = []
    for row in rows:
        if isinstance(row, dict):
            tools.append({"name": row["name"], "description": row.get("description", ""),
                          "inputSchema": row["inputSchema"]})
        else:
            name, description, schema = row
            tools.append({"name": name, "description": description, "inputSchema": schema})
    return tools


class FakeMonitor:
    """Stands in for MCPMonitor: every built-in server is online with its real tool list."""

    def __init__(self, servers):
        self._servers = servers

    def status(self):
        return {"servers": [{"name": name, "state": "online", "process_running": True, "tools": tools}
                            for name, tools in self._servers]}


def gemini_schema_errors(schema, where="parameters", top=True):
    """Return the Gemini rules that `schema` breaks. An empty list means Gemini accepts it."""
    if not isinstance(schema, dict):
        return [f"{where}: not an object"]
    errors = []
    kind = schema.get("type")
    for key in schema:
        if key not in GEMINI_KEYS:
            errors.append(f"{where}.{key}: Gemini does not accept this keyword")
    if not isinstance(kind, str) or kind not in GEMINI_TYPES:
        errors.append(f"{where}.type: {kind!r} is not a Gemini type")
    if top and kind != "OBJECT":
        errors.append(f"{where}.type: the parameters of a tool must be OBJECT")
    if "description" in schema and not isinstance(schema["description"], str):
        errors.append(f"{where}.description: must be text")

    if "items" in schema and kind != "ARRAY":
        errors.append(f"{where}.items: only allowed for ARRAY type")
    if kind == "ARRAY":
        if isinstance(schema.get("items"), dict):
            errors.extend(gemini_schema_errors(schema["items"], f"{where}.items", top=False))
        else:
            errors.append(f"{where}.items: missing for ARRAY type")

    properties = schema.get("properties")
    if "properties" in schema and kind != "OBJECT":
        errors.append(f"{where}.properties: only allowed for OBJECT type")
    if "properties" in schema and not isinstance(properties, dict):
        errors.append(f"{where}.properties: must be an object")
    for name, child in (properties.items() if isinstance(properties, dict) else ()):
        errors.extend(gemini_schema_errors(child, f"{where}.properties[{name}]", top=False))

    if "required" in schema:
        if kind != "OBJECT":
            errors.append(f"{where}.required: only allowed for OBJECT type")
        for name in schema["required"] if isinstance(schema["required"], list) else [None]:
            if not isinstance(name, str) or not isinstance(properties, dict) or name not in properties:
                errors.append(f"{where}.required: {name!r} is not a defined property")

    if "enum" in schema:
        if kind != "STRING":
            errors.append(f"{where}.enum: only allowed for STRING type")
        values = schema["enum"] if isinstance(schema["enum"], list) else [None]
        if not values or any(not isinstance(value, str) or not value for value in values):
            errors.append(f"{where}.enum: every value must be non-empty text")
    return errors


def _gemini_declarations(tools):
    """Send one cloud:gemini chat with `tools` through a fake transport; return the functionDeclarations."""
    captured = []

    def fake_post(url, headers, body, timeout):
        captured.append(body)
        return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

    with mock.patch.dict(os.environ, {"ATLAS_CLOUD_SWARM": "1", "GEMINI_API_KEY": "test-gem-key"}), \
         mock.patch.object(cloud_llm, "_post", side_effect=fake_post):
        cloud_llm.chat_completion({
            "model": "cloud:gemini",
            "messages": [{"role": "user", "content": "Hi"}],
            "tools": tools,
        })
    return captured[0]["tools"][0]["functionDeclarations"]


class GeminiRuleCheckerTests(unittest.TestCase):
    """The checker must catch the request that failed, or the tests below prove nothing."""

    def test_checker_flags_the_request_that_failed(self):
        sent_on_2026_11_28 = {"type": "OBJECT", "properties": {
            "title": {"type": "OBJECT"},
            "ticks": {"type": "OBJECT", "items": {"type": "OBJECT"}},
        }, "required": ["title"]}
        self.assertEqual(gemini_schema_errors(sent_on_2026_11_28),
                         ["parameters.properties[ticks].items: only allowed for ARRAY type"])

    def test_checker_flags_the_other_rules(self):
        bad = {"type": "OBJECT", "additionalProperties": False, "required": ["missing"], "properties": {
            "a": {"type": "string"},
            "b": {"type": "ARRAY"},
            "c": {"type": "INTEGER", "enum": [1, 2]},
            "d": {"type": ["STRING", "NULL"]},
            "e": {"type": "STRING", "enum": ["ok", ""]},
            "f": {"type": "STRING", "properties": {}},
        }}
        errors = "\n".join(gemini_schema_errors(bad))
        for expected in ("additionalProperties: Gemini does not accept", "'missing' is not a defined property",
                         "[a].type: 'string'", "[b].items: missing", "[c].enum: only allowed for STRING",
                         "[d].type:", "[e].enum: every value", "[f].properties: only allowed for OBJECT"):
            self.assertIn(expected, errors)


class SafeSchemaKeepsTypesTests(unittest.TestCase):
    """mcp_chat._safe_schema feeds every provider. It must not change the type of a parameter."""

    def test_nested_types_survive(self):
        safe = mcp_chat._safe_schema({"type": "object", "properties": {
            "title": {"type": "string"},
            "ticks": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer", "minimum": 1, "default": 5},
            "done": {"type": "boolean"},
            "rows": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}},
        }, "required": ["title"]})
        props = safe["properties"]
        self.assertEqual(props["title"], {"type": "string"})
        self.assertEqual(props["ticks"], {"type": "array", "items": {"type": "string"}})
        self.assertEqual(props["limit"], {"type": "integer", "minimum": 1, "default": 5})
        self.assertEqual(props["done"], {"type": "boolean"})
        self.assertEqual(props["rows"]["items"]["properties"]["id"], {"type": "string"})

    def test_top_level_is_always_an_object(self):
        self.assertEqual(mcp_chat._safe_schema({})["type"], "object")
        self.assertEqual(mcp_chat._safe_schema({"type": "string"})["type"], "object")

    def test_type_list_becomes_one_type(self):
        safe = mcp_chat._safe_schema({"type": "object", "properties": {
            "limit": {"type": ["integer", "null"]},
            "odd": {"type": ["null", "frog"]},
        }})
        self.assertEqual(safe["properties"]["limit"]["type"], "integer")
        self.assertEqual(safe["properties"]["odd"]["type"], "null")


class GeminiSchemaTests(unittest.TestCase):
    """cloud_llm._gemini_schema is the last step before the request. Any input must come out valid."""

    def test_odd_schemas_come_out_valid(self):
        odd = {"type": "object", "additionalProperties": False, "required": ["title", "ghost", 7], "properties": {
            "title": {"type": "string", "description": "Card title", "minLength": 1, "default": "x"},
            "untyped": {"description": "No type given"},
            "union": {"type": ["integer", "null"], "minimum": 0},
            "any_of": {"anyOf": [{"type": "null"}, {"type": "number"}], "description": "Score"},
            "bare_array": {"type": "array"},
            "items_on_text": {"type": "string", "items": {"type": "string"}},
            "int_enum": {"type": "integer", "enum": [1, 2, 3]},
            "text_enum": {"type": "string", "enum": ["a", "", None, "b"]},
            "implied_object": {"properties": {"id": {"type": "string"}}, "required": ["id", "nope"]},
            "implied_array": {"items": {"type": "boolean"}},
            "unknown_type": {"type": "frog"},
            "not_a_schema": "text",
        }}
        out = cloud_llm._gemini_schema(odd)
        self.assertEqual(gemini_schema_errors(out), [])
        props = out["properties"]
        self.assertEqual(out["required"], ["title"])
        self.assertEqual(props["title"], {"type": "STRING", "description": "Card title"})
        self.assertEqual(props["untyped"], {"type": "STRING", "description": "No type given"})
        self.assertEqual(props["union"], {"type": "INTEGER"})
        self.assertEqual(props["any_of"], {"type": "NUMBER", "description": "Score"})
        self.assertEqual(props["bare_array"], {"type": "ARRAY", "items": {"type": "STRING"}})
        self.assertEqual(props["items_on_text"], {"type": "STRING"})
        self.assertEqual(props["int_enum"], {"type": "INTEGER"})
        self.assertEqual(props["text_enum"], {"type": "STRING", "enum": ["a", "b"]})
        self.assertEqual(props["implied_object"],
                         {"type": "OBJECT", "properties": {"id": {"type": "STRING"}}, "required": ["id"]})
        self.assertEqual(props["implied_array"], {"type": "ARRAY", "items": {"type": "BOOLEAN"}})
        self.assertEqual(props["unknown_type"], {"type": "STRING"})
        self.assertNotIn("not_a_schema", props)

    def test_missing_parameters_become_an_empty_object(self):
        for raw in (None, "text", {}, {"type": "string"}):
            out = cloud_llm._gemini_schema(raw)
            self.assertEqual(out, {"type": "OBJECT", "properties": {}})


class BuiltInToolsGeminiRequestTests(unittest.TestCase):
    """The full built-in tool list, from MCP monitor to Gemini request body."""

    @classmethod
    def setUpClass(cls):
        cls.servers = [(name, _server_tools(module)) for name, module in BUILT_IN_SERVERS]
        cls.tools, cls.lookup = mcp_chat._tool_definitions(FakeMonitor(cls.servers))
        cls.declarations = _gemini_declarations(cls.tools)

    def test_every_built_in_tool_is_in_the_request(self):
        expected = sum(len(tools) for _, tools in self.servers)
        self.assertGreaterEqual(expected, 44)
        self.assertEqual(len(self.declarations), expected)
        self.assertEqual([decl["name"] for decl in self.declarations],
                         [tool["function"]["name"] for tool in self.tools])

    def test_every_declaration_passes_the_gemini_rules(self):
        errors = []
        for index, decl in enumerate(self.declarations):
            for error in gemini_schema_errors(decl["parameters"]):
                errors.append(f"function_declarations[{index}] {decl['name']}: {error}")
        self.assertEqual(errors, [])

    def test_test_suite_add_ticks_is_an_array_of_text(self):
        decl = next(d for d in self.declarations if d["name"] == "test_suite__test_suite_add")
        props = decl["parameters"]["properties"]
        self.assertEqual(props["ticks"], {"type": "ARRAY", "items": {"type": "STRING"}})
        self.assertEqual(props["title"], {"type": "STRING"})
        self.assertEqual(decl["parameters"]["required"], ["title"])

    def test_no_parameter_is_dropped_and_types_match_the_source(self):
        """Each tool keeps every parameter, with the type its MCP server declared."""
        source = {}
        for server, tools in self.servers:
            for tool in tools:
                source[(server, tool["name"])] = tool["inputSchema"].get("properties") or {}
        for decl in self.declarations:
            raw_props = source[self.lookup[decl["name"]]]
            sent_props = decl["parameters"].get("properties") or {}
            self.assertEqual(sorted(sent_props), sorted(raw_props), decl["name"])
            for name, raw in raw_props.items():
                if isinstance(raw.get("type"), str):
                    self.assertEqual(sent_props[name]["type"], raw["type"].upper(), f"{decl['name']}.{name}")


if __name__ == "__main__":
    unittest.main()
