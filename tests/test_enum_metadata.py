from codebase_knowledge.index import CodeIndex


def test_enum_inventory_separates_metadata_from_real_members():
    index = CodeIndex()
    index.add_file("status.py", """from enum import Enum
class Status(Enum):
    __doc__ = "Example"
    _order_ = "OPEN _INTERNAL"
    __cache = 42
    OPEN = 1
    _INTERNAL = 2
""")
    assert [m["name"] for m in index.python_enums()[0]["members"]] == ["OPEN", "_INTERNAL"]
