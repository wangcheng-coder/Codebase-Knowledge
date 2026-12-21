from codebase_knowledge.index import CodeIndex


def test_enum_index_includes_annotated_values_but_not_bare_annotations():
    index = CodeIndex()
    index.add_file("levels.py", """from enum import IntEnum
class Level(IntEnum):
    LOW: int = 1
    placeholder: str
    HIGH = 2
""")
    level, = index.python_enums()
    assert [(m["name"], m["line"]) for m in level["members"]] == [("LOW", 3), ("HIGH", 5)]
