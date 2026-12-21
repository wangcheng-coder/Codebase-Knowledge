from codebase_knowledge.index import parse_java


def test_single_route_arrays_and_quoted_path_characters():
    source = """
    class Controller {
        @GetMapping({"/one"}) int single() {return 1;}
        @PostMapping(path={"/two"}) int named() {return 2;}
        @GetMapping("/edit'") int quote() {return 3;}
        @GetMapping({"/a","/b"}) int ambiguous() {return 4;}
        @GetMapping(Paths.FOO) int dynamic() {return 5;}
    }"""
    file, issues = parse_java("Controller.java", source)
    assert not issues
    routes = {m["name"]: m["route"] for m in file["types"][0]["methods"]}
    assert routes == {"single": "/one", "named": "/two", "quote": "/edit'", "ambiguous": None, "dynamic": None}
