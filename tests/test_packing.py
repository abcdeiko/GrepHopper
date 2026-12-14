import unittest

from grephopper.packing import call_site, window


class EvidenceWindows(unittest.TestCase):
    def test_grouped_calls_require_a_single_contiguous_range(self):
        for path, lines in (
            ("app.py", ["def run():", "    send(1)", "    send(2)"]),
            ("app.ts", ["function run() {", "    send(send(1))", "    send(2)}"]),
        ):
            with self.subTest(path=path):
                caller = dict(start=1, end=3, path=path)
                self.assertIsNone(call_site(lines, caller, "send"))
                site = call_site(lines, caller, "send", together=True)
                self.assertEqual(site, (2, 3))
                self.assertIsNone(
                    window(
                        lines,
                        1,
                        3,
                        len(lines[-1]) + 1,
                        {},
                        str.split,
                        path=path,
                        required=site,
                    )
                )

    def test_go_pair_needs_the_right_receiver(self):
        caller = dict(start=1, end=3, path="app.go")
        lines = ["func (c *Cache) Run() {", "  c.list.Trim()", "}"]

        def find(declaration):
            return call_site(lines, caller, "Trim", declaration=declaration)

        self.assertIsNone(find("func (c *Cache) Trim() {"))
        self.assertIsNone(find("func Trim() {"))
        lines[1] = "  c.Trim()"
        self.assertIsNone(find("func (q Queue) Trim() {"))
        self.assertEqual(find("func (other *Cache) Trim() {"), (2, 2))

    def test_conditions_match_literals_numbers_and_boolean_polarity(self):
        from grephopper.pair_rank import features
        from grephopper.search import _terms

        weights, matches = features("При `ready` равном false и числе −7", {}, _terms)
        self.assertFalse(
            weights.keys() & set(matches("if already == True or n == 70:"))
        )
        self.assertEqual(
            len(weights.keys() & set(matches("if ready == False or n == -7:"))), 3
        )

    def test_python_alias_is_distinct_from_method(self):
        lines = [
            "from jobs import work as process",
            "def run(obj):",
            "    obj.work()",
            "    return process(",
            "        obj)",
        ]
        caller = dict(start=2, end=5, path="app.py")
        self.assertEqual(call_site(lines, caller, "work"), (4, 5))
        lines[2] = "    process(obj)"
        self.assertIsNone(call_site(lines, caller, "work"))

    def test_only_one_complete_call_in_code(self):
        for path in ("app.go", "app.rs", "app.ts"):
            with self.subTest(path=path):
                lines = [
                    "// load()",
                    'print("load()")',
                    "load(",
                    '    key(")"))',
                    "next()",
                ]
                caller = dict(start=1, end=5, path=path)
                self.assertEqual(call_site(lines, caller, "load"), (3, 4))
                lines[4] = "load()"
                self.assertIsNone(call_site(lines, caller, "load"))
                lines[4] = "elsewhere()"
                lines[3] = "    key()"
                self.assertIsNone(call_site(lines, caller, "load"))

    def test_guard_does_not_count_as_a_result(self):
        lines = [
            "def run(x):",
            "    prepare(x)",
            "    if x is None:",
            "        return False",
            "    return True",
        ]
        block = window(lines, 1, 5, 39, {"None:": 4}, str.split, path="f.py")
        self.assertEqual(block, [(3, lines[2]), (4, lines[3])])

    def test_multiline_call_fits_as_one_utf8_range_or_fails(self):
        lines = ["run(", "    'цена')", "return 3"]
        room = len(("\n".join(lines[:2]) + "\n").encode())

        def pack(limit):
            return window(
                lines, 1, 3, limit, {}, str.split, path="f.ts", required=(1, 2)
            )

        self.assertEqual(pack(room), [(1, lines[0]), (2, lines[1])])
        self.assertIsNone(pack(room - 1))
