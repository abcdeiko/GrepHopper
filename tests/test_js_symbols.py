from grephopper.js_symbols import arrows


def test_arrow_block_starts_after_balanced_default_and_destructuring_parameters():
    source = """export const subset = (
    sub,
    { domain = [1, 2] },
    options = { flags: { strict: true } },
) => {
    return compare(sub, domain, options);
};
const next = 7;
"""

    assert list(arrows(source)) == [
        ("subset", source.index("const subset"), source.index("};") + 1),
    ]


def test_expression_arrows_end_before_unrelated_statements():
    source = """let first = a => a++
refOne()
var second = () => ({
    value: calculate(2, 3),
})
refTwo()
const third = async value => await fetch(value)
    .then(x => x);
refThree()
"""

    assert list(arrows(source)) == [
        ("first", source.index("let first"), source.index("\nrefOne")),
        ("second", source.index("var second"), source.index("\nrefTwo")),
        ("third", source.index("const third"), source.index(";")),
    ]


def test_arrow_accepts_common_typescript_annotations_and_generics():
    source = """const work: (value: string) => number = async <T extends Box<string>>(
    value: T,
): Promise<{ value: T }> => ({ value });
"""

    assert list(arrows(source)) == [("work", 0, source.index(";"))]


def test_arrow_requires_a_direct_initializer_and_balanced_body():
    source = """const one = choose(() => true);
const two = x + (x => x);
const three = name
    => name;
const four = () => ({ a: 2 ]);
    const five = () =>  ;
"""

    assert list(arrows(source)) == [
        ("five", source.index("const five"), source.index("  ;")),
    ]


def test_arrow_symbols_use_single_correct_range():
    from grephopper.index import _records

    body = (
        "const build = (x, options = {}) => {\n"
        "  return run(x, options)\n"
        "}\n"
        "const label = () => 'text'\n"
        "next()\n"
    )
    rows = [r for r in _records("build.js", body) if r[1] == "function"]
    assert [(r[0], r[2], r[3]) for r in rows] == [("build", 1, 3), ("label", 4, 4)]
    assert ("run", "calls") in rows[0][-1]
    assert ("next", "calls") not in rows[1][-1]
