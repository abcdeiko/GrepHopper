import sqlite3
from contextlib import closing

from grephopper import index, routes


def test_named_function_owns_defaults_and_body_but_not_nested_or_adjacent_calls():
    source = """export default async function work(
  input,
  {opts: {key = pick("}")} = {}} = {},
  make = () => ({value: prepare()}),
) /* { */ {
  const nested = () => { inner(); };
  return use(input, key, make);
}
outside();
function* next({keys}) { yield read(keys); }
"""
    for suffix in sorted(routes.SCRIPT):
        rows = index._portable(source.replace("\n", "\r\n"), suffix)
        assert [(r[:4], r[-1]) for r in rows] == [
            (
                ("work", "function", 1, 8),
                {("pick", "calls"), ("prepare", "calls"), ("use", "calls")},
            ),
            (("nested", "function", 6, 6), {("inner", "calls")}),
            (("next", "function", 10, 10), {("read", "calls")}),
        ], suffix


def test_overloads_do_not_capture_implementation_or_following_declarations():
    source = """export function wrap(x: string): { value: string };
export function wrap(x: number): { value: number }
export function wrap<T extends { value: unknown }>(
  {value}: T,
): { value: unknown } {
  return {value: build(value)};
}
function after() { done(); }
"""
    rows = index._portable(source, ".tsx")
    assert [(r[:4], r[-1]) for r in rows] == [
        (("wrap", "function", 3, 7), {("build", "calls")}),
        (("after", "function", 8, 8), {("done", "calls")}),
    ]
    signatures = source.split("export function wrap<")[0]
    contracts = list(index._records("api.d.ts", signatures))
    assert [r[:4] for r in contracts] == [
        ("wrap", "function", 1, 1),
        ("wrap", "function", 2, 2),
    ]


def test_unrecognized_regex_parameter_keeps_legacy_range():
    source = r"""function parse(re = /\(/) {
  return read(re);
}
"""
    (row,) = index._portable(source, ".ts")
    assert row[:4] == ("parse", "function", 1, 3)
    assert ("read", "calls") in row[-1]


def test_uncertain_function_end_is_not_an_overload():
    cases = [
        (".js", r"function parse(re = /\)/) { return read(re); }"),
        (".ts", "function parse() { return /[{]/.test(read()); }"),
        (
            ".ts",
            "function parse<T>(): T extends string\n  ? boolean\n  : number { return read(); }",
        ),
    ]
    for suffix, source in cases:
        (row,) = index._portable(source, suffix)
        assert row[:4] == ("parse", "function", 1, len(source.splitlines()))
        assert ("read", "calls") in row[-1]


def test_parser_upgrade_repairs_script_ranges_and_edges_once(tmp_path):
    source = "function work({x} = {}) {\n  save(x);\n}\nfunction save(x) {}\n"
    for suffix in routes.SCRIPT:
        (tmp_path / ("main" + suffix)).write_text(source)
    (tmp_path / "other.py").write_text("def helper(): pass\ndef keep(): helper()\n")
    with closing(sqlite3.connect(":memory:")) as db:

        def sync():
            return index.sync(db, [tmp_path], "native")["changed"]

        def calls():
            return sorted(
                tuple(row)
                for row in db.execute("""
                    SELECT a.id, a.end, b.name FROM edges e
                    JOIN symbols a ON a.id=e.src JOIN symbols b ON b.id=e.dst
                    WHERE a.name='work' AND e.kind='calls'
                """)
            )

        assert sync() == len(routes.SCRIPT) + 1
        expected = calls()
        assert [row[1:] for row in expected] == [(3, "save")] * len(routes.SCRIPT)
        db.executescript("""
            UPDATE fc_stat SET stamp=replace(stamp, 'fn1:', '');
            UPDATE symbols SET end=start WHERE name='work';
            DELETE FROM edges WHERE src IN (SELECT id FROM symbols WHERE name='work');
            CREATE TRIGGER preserve_other_edges BEFORE DELETE ON edges
            WHEN old.src IN (SELECT id FROM symbols WHERE name='keep')
            BEGIN SELECT RAISE(FAIL, 'unrelated Python edge was deleted'); END;
        """)
        assert sync() == len(routes.SCRIPT)
        assert calls() == expected
        assert sync() == 0
