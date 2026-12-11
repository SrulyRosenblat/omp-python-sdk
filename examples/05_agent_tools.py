"""Give an agent the `remember` and `recall` tools, and back them with your own storage.

No model is called here. The tool calls a model would make are written out by hand.

Run it with:  python examples/05_agent_tools.py
"""

import json

import omp


class DictStore(omp.Store):
    """A store over a plain dict. Replace the dict with your database or API.

    These four methods are all a store has to implement. Versions, export and import,
    sync and the agent tools come from `omp.Store`.
    """

    def __init__(self):
        self.rows = {}

    def save(self, memory):
        self.rows[memory.key] = memory.to_dict()

    def load(self, key):
        row = self.rows.get(key)
        return omp.Memory.from_dict(row) if row else None

    def remove(self, key):
        self.rows.pop(key, None)

    def all(self):
        return [omp.Memory.from_dict(row) for row in self.rows.values()]


store = DictStore()

# the tool definitions, in the shape each API expects
print(f"MCP shape:       {sorted(store.tools()[0])}")
print(f"OpenAI shape:    {sorted(store.tools(format='openai')[0])}")
print(f"Anthropic shape: {sorted(store.tools(format='anthropic')[0])}")

# what a model would send back as tool calls
tool_calls = [
    ("remember", {"body": "User prefers concise answers.", "tags": ["preference"]}),
    ("remember", {"body": "Status updates are due on Fridays.", "title": "Status updates"}),
    ("recall", {"query": "status updates"}),
]
for name, arguments in tool_calls:
    result = store.call(name, arguments, by="agent:example")  # JSON-ready data
    print(f"{name}({json.dumps(arguments)})")
    print(f"  -> {json.dumps(result)}")

# revise through the same tool by passing the identifier
identifier = store.recall("concise")[0].identifier
store.call("remember", {"identifier": identifier, "body": "User prefers short answers."})
print(f"after a revise: {store.get(identifier).body!r}")
print(f"the dict holds {len(store.rows)} rows")
print("done")
