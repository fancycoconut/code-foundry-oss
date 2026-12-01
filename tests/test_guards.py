import unittest

from helpers import ROOT, git, make_repo, write

from foundry import config, guards


def csharp_guard():
    return config.load_defaults(ROOT)["guards"]


def violations_for(code: str) -> list[str]:
    lines = [("src/Thing.cs", i + 1, text) for i, text in enumerate(code.splitlines())]
    return [v["rule"] for v in guards.check(lines, ["csharp-7.3"], csharp_guard())]


class CSharp73Tests(unittest.TestCase):
    def test_flags_newer_syntax(self):
        cases = {
            "if (order is { IsActive: true })": "property pattern",
            "if (x is not null)": "'is not' pattern",
            "var name = kind switch { 1 => \"a\", _ => \"b\" };": "switch expression",
            "cache ??= new Dictionary<string, int>();": "null-coalescing assignment",
            "    using var conn = Open();": "using declaration",
            "List<int> ids = new();": "target-typed new",
            "public record Order(string Name);": "record type",
            "public string Name { get; init; }": "init accessor",
            "namespace Acme.Orders;": "file-scoped namespace",
            "var last = items[^1];": "index from end",
            "var head = items[..3];": "range operator",
            "#nullable enable": "nullable reference",
        }
        for code, expected in cases.items():
            with self.subTest(code=code):
                found = violations_for(code)
                self.assertTrue(any(expected in rule for rule in found), f"{code!r} -> {found}")

    def test_allows_csharp_73_syntax(self):
        ok = [
            "switch (kind) {",
            "if (order is null) return;",
            "if (order is Order f) {",
            "using (var conn = Open()) {",
            'var path = $@"C:\\{name}";',
            "var list = new List<int>();",
            "var x = a ?? b;",
            "public string Name { get; set; }",
            "namespace Acme.Orders",
            "// TODO: switch to `x ??= y` when we move to C# 8",
        ]
        for code in ok:
            with self.subTest(code=code):
                self.assertEqual(violations_for(code), [])

    def test_only_checks_matching_files(self):
        lines = [("docs/notes.md", 1, "cache ??= x;")]
        self.assertEqual(guards.check(lines, ["csharp-7.3"], csharp_guard()), [])

    def test_unknown_guard_is_reported(self):
        self.assertEqual(guards.check([], ["nope"], {})[0]["rule"], "unknown guard")

    def test_added_lines_only_sees_new_lines_with_numbers(self):
        repo = make_repo()
        write(repo, "src/Thing.cs", "class Thing {\n}\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "base")
        git(repo, "switch", "-q", "-c", "work")
        write(repo, "src/Thing.cs", "class Thing {\n  int? x;\n  void M() { x ??= 1; }\n}\n")
        lines = guards.added_lines(repo, "main~0")
        self.assertEqual([(p, n) for p, n, _ in lines], [("src/Thing.cs", 2), ("src/Thing.cs", 3)])
        found = guards.check(lines, ["csharp-7.3"], csharp_guard())
        self.assertEqual([(v["line"], v["rule"].split(" (")[0]) for v in found], [(3, "null-coalescing assignment")])


if __name__ == "__main__":
    unittest.main()
