import sqlite3
from contextlib import closing

from grephopper import index


def test_generic_multiline_class_methods_own_calls_and_keep_class_extent():
    source = """export class Factory<U extends { value: unknown }> implements A, B {
  static create<T extends Map<string, Array<U>>>(
    { key }: { key: string },
    options = { run: () => prepare() },
  ): Promise<{ item: T }> {
    if (
      enabled(key)
    ) { return wrap(options); }
    throw fail();
  }
  constructor(
    public value: U,
  ) { initialize(); }
  next() { finish(); }
}
outside();
"""
    rows = index._portable(source, ".tsx")
    assert [r[:4] for r in rows] == [
        ("Factory", "class", 1, 15),
        ("create", "method", 2, 10),
        ("constructor", "method", 11, 13),
        ("next", "method", 14, 14),
    ]
    assert not rows[0][-1]
    assert {("prepare", "calls"), ("wrap", "calls"), ("fail", "calls")} <= rows[1][-1]
    assert rows[2][-1] == {("initialize", "calls")}
    assert rows[3][-1] == {("finish", "calls")}


def test_signatures_and_nested_types_are_not_implementations():
    source = """interface Shape {
  get(): { key: string };
}
type Handler = {
  handle<T>(input: T): void;
}
class Reader {
  get(): { key: string };
  get<T>(key: T): T
  get(
    key?: unknown,
  ): { key: string } {
    /* fake<X>(x: X) { ignore(); } */
    return { key: read(key) };
  }
  data: { nested<T>(arg: T): void };
  other(): void { done(); }
}
"""
    rows = index._portable(source, ".ts")
    assert [r[:4] for r in rows if r[1] == "method"] == [
        ("get", "method", 10, 15),
        ("other", "method", 17, 17),
    ]


def test_malformed_or_excessively_nested_header_does_not_hide_next_method():
    deep = "Array<" * 140 + "string" + ">" * 140
    source = f"""class Reader {{
  bad<T extends {deep}>(value: T) {{ ignore(); }}
  broken<T(value: T) {{ ignore(); }}
  ok<T>(value: T) {{ keep(); }}
}}
"""
    rows = index._portable(source, ".ts")
    assert [r[0] for r in rows if r[1] == "method"] == ["ok"]


def test_parser_upgrade_only_reindexes_typescript_and_relinks(tmp_path):
    src = tmp_path / "factory.ts"
    src.write_text("class Factory {\n  create<T>(x: T) { save(x); }\n}\n")
    (tmp_path / "save.js").write_text("function save(x) {}\n")
    (tmp_path / "view.tsx").write_text("export class View {}\n")
    with closing(sqlite3.connect(":memory:")) as db:

        def sync():
            return index.sync(db, [tmp_path], "native")["changed"]

        assert sync() == 3
        db.execute("UPDATE fc_stat SET stamp = replace(stamp, 'ts1:', '')")
        db.execute("DELETE FROM symbols WHERE name='create'")
        assert sync() == 2
        assert sync() == 0
        calls = """SELECT a.name, b.name FROM edges e
            JOIN symbols a ON e.src=a.id JOIN symbols b ON e.dst=b.id
            WHERE e.kind='calls'"""
        assert [tuple(row) for row in db.execute(calls)] == [("create", "save")]
        src.write_text("class Factory {\n  update<T>(x: T) { save(x); }\n}\n")
        assert sync() == 1
        assert [tuple(row) for row in db.execute(calls)] == [("update", "save")]


def test_object_method_uses_body_after_object_return_type():
    source = """export const api = {
  read(): { ok: boolean } {
    return check();
  }
}
"""
    assert [(r[:4], r[-1]) for r in index._portable(source, ".ts")] == [
        (("read", "method", 2, 4), {("check", "calls")}),
    ]


def test_complex_parameter_falls_back_to_legacy_method():
    source = r"""class Service {
  parse(re = /\(/) {
    return test(re);
  }
}
"""
    method = next(r for r in index._portable(source, ".ts") if r[0] == "parse")
    assert method[:4] == ("parse", "method", 2, 4)
    assert ("test", "calls") in method[-1]
