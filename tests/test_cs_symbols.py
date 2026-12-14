import unittest

from grephopper import index


class CSharpSymbols(unittest.TestCase):
    def test_members_own_their_ranges_and_calls(self):
        source = """class Gauge {
    public int Count { get; private set; }
    public string Label =>
        Format(";}");
    public int Read() => Load();
    public int Read(int n) =>
        Apply(() => { return Scale(n); });
    public void Reset() { Clear(); }
}
"""
        rows = list(index._records("Gauge.cs", source))
        self.assertEqual(
            [(name, kind, start, end) for name, kind, start, end, _, _ in rows],
            [
                ("Gauge", "class", 1, 9),
                ("Count", "property", 2, 2),
                ("Label", "property", 3, 4),
                ("Read", "method", 5, 5),
                ("Read", "method", 6, 7),
                ("Reset", "method", 8, 8),
            ],
        )
        self.assertEqual(rows[0][-1], set())
        self.assertEqual(rows[3][-1], {("Load", "calls")})
        self.assertEqual(rows[4][-1], {("Apply", "calls"), ("Scale", "calls")})

    def test_ignores_comments_and_lambda_assignments(self):
        source = """class Gauge {
    // public int Fake => Missing();
    Func<int, int> scale = n => n * 2;
}
"""
        self.assertEqual([r[0] for r in index._records("Gauge.cs", source)], ["Gauge"])
