import pytest

from codebase_knowledge.index import CodeIndex


@pytest.mark.parametrize("ignore", ['"prefix, tmp"', '["prefix", "tmp"]', '("prefix", "tmp")'])
def test_enum_inventory_excludes_explicit_helpers(ignore):
    index = CodeIndex()
    index.add_file("codes.py", f"""from enum import Enum
class Example(Enum):
    _ignore_ = {ignore}
    prefix = "tag"
    tmp: int = 0
    FIRST = 1
class Other(Enum):
    tmp = 9
""")
    by_type = {row["name"]: [m["name"] for m in row["members"]] for row in index.python_enums()}
    assert by_type == {"Example": ["FIRST"], "Other": ["tmp"]}
