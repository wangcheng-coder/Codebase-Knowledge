from codebase_knowledge.index import CodeIndex


def test_dataclass_keyword_only_separator_is_not_an_instance_field():
    index = CodeIndex()
    index.add_file("items.py", """
from dataclasses import dataclass, KW_ONLY
import dataclasses
@dataclass
class Item:
    id: int
    _: KW_ONLY
    price: int
@dataclass
class Alias:
    boundary: "dataclasses.KW_ONLY"
    title: str
""")
    assert [f["name"] for f in index.find_type("Item")[0]["fields"]] == ["id", "price"]
    assert [f["name"] for f in index.find_type("Alias")[0]["fields"]] == ["title"]


def test_quoted_pseudo_field_recognition_uses_exact_names():
    index = CodeIndex()
    index.add_file("labels.py", """
@dataclass
class Label:
    for_class: "typing.ClassVar[int]"
    init: "dataclasses.InitVar[str]"
    text: "typing.ClassVariety"
    other: "custom.InitVar[int]"
""")
    assert [f["name"] for f in index.find_type("Label")[0]["fields"]] == ["text", "other"]