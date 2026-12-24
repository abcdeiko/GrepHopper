import json
import unittest

from grephopper.assessment import assess


def excerpt(text, *, start=1, path="check.py", **fields):
    return dict(
        text=text, start=start, end=start + text.count("\n"), path=path, **fields
    )


class EvidenceAssessment(unittest.TestCase):
    def test_no_candidates_is_distinct_from_a_missing_condition(self):
        question = "Does the import reject duplicates?"
        self.assertEqual(assess(question, []), {"status": "no_candidates"})
        related = excerpt(
            "def import_row(row): save(row)",
            symbol="reject_duplicates",
            reasons=["duplicates"],
        )
        self.assertEqual(
            assess(question, [related]),
            {"status": "missing_condition", "missing": ["reject duplicates"]},
        )
        self.assertEqual(assess("import_row", [related]), {"status": "unverified"})

    def test_literal_and_number_boundaries_in_visible_source_only(self):
        query = "Почему для `ready` вернули −7?"
        first = excerpt("if already: return -70")
        result = assess(query, [first])
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(set(result["unseen_literals"]), {"ready", "-7"})
        more = [first, excerpt("if ready:"), excerpt("    return -7")]
        self.assertEqual(assess(query, more), {"status": "unverified"})

    def test_computed_inputs_need_no_literal_in_source(self):
        body = excerpt("def double(value): return value * 2")
        for query in (
            "What does double(23) return?",
            "Что вернёт double при value=23?",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    assess(query, [body]),
                    {"status": "unverified", "unseen_literals": ["23"]},
                )

    def test_same_operands_and_inverse_operator_in_a_single_guard(self):
        for condition, source in (
            ("count >= 8", "if (count < 8) {"),
            ("offset == -3", "if offset != -3:"),
            ("active == false", "if active == True:"),
            ("item != null", "if item == null {"),
        ):
            with self.subTest(condition=condition):
                evidence = [excerpt("n = 8"), excerpt("init()\n" + source, start=80)]
                self.assertEqual(
                    assess(f"Где проверяют `{condition}`?", evidence),
                    dict(
                        status="possible_counterevidence",
                        condition=condition,
                        evidence_index=1,
                        line=81,
                    ),
                )

    def test_literal_on_either_side_of_a_comparison(self):
        for condition, same, inverse in (
            ("age >= 12", "12 <= age", "12 > age"),
            ("balance < -3.5", "-3.5 > balance", "-3.5 <= balance"),
            ("active == true", "True == active", "False == active"),
            ("value != None", "None != value", "None == value"),
        ):
            for query in (condition, same):
                with self.subTest(query=query):
                    direct = excerpt(f"if {same}: return True", start=20)
                    other = excerpt(f"if {inverse}: return False", start=10)
                    for shown in ([direct], [other, direct], [direct, other]):
                        self.assertEqual(assess(query, shown), {"status": "unverified"})
                    self.assertEqual(assess(query, [other])["line"], 10)
        a = excerpt("if age < 12: log()", start=4)
        b = excerpt("if 12 > age: return", start=8)
        self.assertEqual(assess("age >= 12", [a, b]), {"status": "unverified"})

    def test_named_limits_keep_case_and_allow_reversed_operands(self):
        question = "What happens when count >= MAX_ROWS?"
        direct = excerpt("if count < MAX_ROWS: reject()", start=17)
        for line in (direct, excerpt("if MAX_ROWS > count: reject()", start=17)):
            self.assertEqual(
                assess(question, [line]),
                dict(
                    status="possible_counterevidence",
                    condition="count >= MAX_ROWS",
                    evidence_index=0,
                    line=17,
                ),
            )
        for line in (
            "if count < max_rows:",
            "if other < MAX_ROWS:",
            "if count < MAX_ROWS.field:",
            "if count < MAX_ROWS - 1:",
        ):
            self.assertEqual(
                assess(question, [excerpt(line)]), {"status": "unverified"}
            )
        self.assertEqual(
            assess(question, [direct, excerpt("return MAX_ROWS <= count")]),
            {"status": "unverified"},
        )
        for suffix in ("()", "[i]", ".limit", "+1", " < cap"):
            query = "Где count >= MAX_ROWS" + suffix + "?"
            self.assertEqual(assess(query, [direct])["status"], "unverified")

    def test_repeated_guards_do_not_suggest_an_arbitrary_line(self):
        question = "Where is age >= 12 checked?"
        simple = excerpt("if age < 12: reject()", start=7)
        for other in (
            excerpt("if age < 12 or paused:", start=2),
            excerpt("if ready:\n    if age < 12: log()", start=21),
            excerpt("if age < 12: return", path="other.py", start=7),
        ):
            for evidence in ([simple, other], [other, simple]):
                self.assertEqual(assess(question, evidence), {"status": "unverified"})
        overlap = excerpt("# if age < 12:\nif age < 12: reject()", start=6)
        self.assertEqual(assess(question, [simple, overlap])["line"], 7)

    def test_truthiness_does_not_establish_a_boolean_comparison(self):
        for line in ("if active:", "if not active:", "if (!active) {"):
            for value in ("true", "false"):
                query = f"When is active == {value}?"
                self.assertEqual(
                    assess(query, [excerpt(line)]), {"status": "unverified"}
                )

    def test_inverse_guard_must_return_the_value_in_the_question(self):
        body = excerpt(
            'def status(n):\n    if n < 1:\n        return "empty"\n    return "full"',
            start=70,
        )
        for query in (
            "Does status return 'empty' when n >= 1?",
            "Возвращает ли status «empty», если n >= 1?",
            "Вернёт ли status `empty` при `1 <= n`?",
        ):
            with self.subTest(query=query):
                result = assess(query, [body])
                self.assertEqual(result["status"], "possible_counterevidence")
                self.assertEqual(result["line"], 71)
                for other in ("full", "Empty", "unknown"):
                    self.assertEqual(
                        assess(query.replace("empty", other), [body])["status"],
                        "unverified",
                    )

    def test_ambiguous_or_unseen_return_is_inconclusive(self):
        question = "Does status return 'ok' for n >= 1?"
        for code in (
            'if n < 1:\n    raise Error("ok")\nreturn "ok"',
            'if n < 1:\n    log("ok")\n    return "bad"',
            'if n < 1: return "ok" + suffix',
            'if n < 1: return "ok"\nreturn "ok"',
            'if n < 1: return "ok" if flag else "bad"',
            "if n < 1:",
        ):
            with self.subTest(code=code):
                self.assertEqual(
                    assess(question, [excerpt(code)])["status"], "unverified"
                )
        same = excerpt('if n < 1: return "ok"')
        self.assertEqual(assess(question, [same])["line"], 1)
        for other in ("'ok' or 'bad'", "True", "an error"):
            self.assertEqual(
                assess(question.replace("'ok'", other), [same])["status"], "unverified"
            )
        for query in (
            "Does status('ok') return True when n >= 1?",
            "Вернёт ли status значение True для 'ok' при n >= 1?",
        ):
            self.assertEqual(assess(query, [same])["status"], "unverified")

    def test_quoted_comparison_does_not_consume_the_next_literal(self):
        body = excerpt("def submit(delay):\n    if delay>=0: return delay")
        for quote in ('"', "'", "`"):
            with self.subTest(quote=quote):
                query = f"Where is {quote}delay >= 0{quote} in {quote}submit{quote}?"
                self.assertEqual(assess(query, [body]), {"status": "unverified"})
                self.assertEqual(
                    assess(query.replace("submit", "other"), [body]),
                    {"status": "unverified", "unseen_literals": ["other"]},
                )

    def test_query_comparison_must_not_truncate_either_operand(self):
        body = excerpt("if delay < 8: pass")
        for condition in (
            "delay >= 8 + n",
            "delay >= 8*n",
            "delay >= 8 >> n",
            "delay >= 8.toString()",
            "delay >= 8[n]",
            "n - delay >= 8",
            "record . delay >= 8",
            "-delay >= 8",
            "n%delay >= 8",
            "0 < delay >= 8",
        ):
            with self.subTest(condition=condition):
                result = assess(f"Where is {condition}?", [body])
                self.assertEqual(result["status"], "unverified")

    def test_unrelated_or_complex_guards_are_not_inverses(self):
        query = "Where is price > 2.5 tested?"
        for source in (
            "if other <= 2.5:",
            "if price <= 2.51:",
            "if price < 2.5:",
            "if not (price <= 2.5):",
            "if price <= 2.5 and expired:",
            "# if price <= 2.5:",
            'print("if price <= 2.5:")',
        ):
            with self.subTest(source=source):
                self.assertEqual(
                    assess(query, [excerpt(source)]),
                    {"status": "missing_condition", "missing": ["price > 2.5"]},
                )

    def test_a_direct_mention_anywhere_suppresses_an_inverse_warning(self):
        question = "When does total >= 30?"
        for line in ("if total >= 30 and open:", "return total>=30"):
            result = assess(question, [excerpt("if total < 30:"), excerpt(line)])
            self.assertEqual(result, {"status": "unverified"})

    def test_examples_in_multiline_strings_are_not_guards_or_documentation(self):
        for path, opening, example, closing in (
            ("check.py", 'def check(delay):\n    """', "if delay < 0: pass", '"""'),
            ("check.py", "sample = r'''", "if delay < 0: pass", "'''"),
            (
                "check.ts",
                r"const sample = `example \`",
                "if (delay < 0) { fail() }",
                "`;",
            ),
            ("check.go", "sample := `", "if delay < 0 { return }", "`"),
            ("check.kt", 'val sample = """', "if (delay < 0) { fail() }", '"""'),
            ("check.rs", 'let sample = r#"', "if delay < 0 { return; }", '"#;'),
        ):
            comment = (
                "# Tabs are ignored."
                if path.endswith(".py")
                else "// Tabs are ignored."
            )
            body = f"    {example}\n    {comment}"
            for source in (
                f"{opening}\n{body}\n    {closing}",
                f"{opening}\n{body}",
                f"{body}\n    {closing}",
            ):
                with self.subTest(path=path, source=source):
                    evidence = [excerpt(source, path=path)]
                    self.assertEqual(
                        assess("delay >= 0", evidence),
                        {"status": "missing_condition", "missing": ["delay >= 0"]},
                    )
                    self.assertEqual(
                        assess("Reject tabs?", evidence), {"status": "unverified"}
                    )

    def test_real_guards_and_documentation_after_a_literal_keep_their_lines(self):
        source = '"""\nif delay < 0: pass\n"""\nif delay < 0: raise Invalid()'
        result = assess("delay >= 0", [excerpt(source, start=30)])
        self.assertEqual(result["status"], "possible_counterevidence")
        self.assertEqual(result["line"], 33)

        # A Go raw string can end in a backslash. It does not escape the backtick.
        source = (
            "sample := `\n// CR and LF are ignored.\n\\`\n// CR and LF are ignored."
        )
        result = assess(
            "Reject CR and LF?", [excerpt(source, path="check.go", start=40)]
        )
        self.assertEqual(result["status"], "possible_counterevidence")
        self.assertEqual(result["line"], 43)

    def test_file_lexing_does_not_expand_the_observed_line_range(self):
        guard = "if (delay < 0) { return; }"
        lines = ["const example = `", guard, "`;", guard, "return delay;"]
        question = "Where is delay >= 0?"

        def read(item):
            return "digest", lines

        example = excerpt(guard, repo="/app", path="check.ts", start=2)
        real = {**example, "start": 4, "end": 4}
        self.assertEqual(
            assess(question, [example], read=read)["status"], "missing_condition"
        )
        result = assess(question, [example, real], read=read)
        self.assertEqual(result["status"], "possible_counterevidence")
        self.assertEqual((result["evidence_index"], result["line"]), (1, 4))

    def test_raw_string_examples_and_real_guards_use_distinct_lines(self):
        for path, opening, guard, closing in (
            (
                "report.kt",
                'val example = """',
                "if (delay < 0) { throw IllegalArgumentException() }",
                '"""',
            ),
            ("report.rs", 'let example = r##"', "if delay < 0 { return 0; }", '"##;'),
        ):
            with self.subTest(path=path):
                lines = [opening, 'example with a " quote', guard, closing, guard]

                def read(item):
                    return "digest", lines

                example = excerpt(guard, repo="/app", path=path, start=3)
                real = excerpt(guard, repo="/app", path=path, start=5)
                self.assertEqual(
                    assess("delay >= 0", [example], read=read)["status"],
                    "missing_condition",
                )
                result = assess("delay >= 0", [example, real], read=read)
                self.assertEqual(result["status"], "possible_counterevidence")
                self.assertEqual((result["evidence_index"], result["line"]), (1, 5))

    def test_rust_mask_preserves_real_guard_operands_and_documentation(self):
        body = excerpt(
            'let sample = r#"\n// CR and LF are ignored.\n"#;\n'
            "if ch == '\\t' { continue; }\n// CR and LF are ignored.",
            path="check.rs",
        )
        self.assertEqual(assess("Reject tabs?", [body])["line"], 4)
        self.assertEqual(assess("Reject CR and LF?", [body])["line"], 5)

    def test_block_comments_hide_guards_and_preserve_physical_lines(self):
        query = "Where is delay >= 0?"
        guard = "if (delay < 0) { return; }"
        comment = f"/*\n{guard}\n*/"
        for source in (comment, f"/*\n{guard}", f"{guard}\n*/"):
            with self.subTest(source=source):
                body = excerpt(source + "\nreturn delay;", path="check.ts")
                self.assertEqual(
                    assess(query, [body]),
                    {"status": "missing_condition", "missing": ["delay >= 0"]},
                )
        body = excerpt(f"{comment}\n{guard}", path="check.ts", start=10)
        self.assertEqual(assess(query, [body])["line"], 13)
        doc = excerpt("/*\n * CR and LF are ignored.\n */", path="check.go")
        self.assertEqual(assess("Reject CR and LF?", [doc])["line"], 2)

    def test_branch_and_outcome_share_one_excerpt_and_use_physical_lines(self):
        evidence = [
            excerpt("parse()"),
            excerpt("x = 'a\u2028b'\nif char == '\\t' {\n    continue\n}", start=10),
        ]
        for query in ("Does the parser reject tabs?", "Запрещает ли разбор табуляцию?"):
            with self.subTest(query=query):
                result = assess(query, evidence)
                self.assertEqual(result["status"], "possible_counterevidence")
                self.assertEqual(result["evidence_index"], 1)
                self.assertEqual(result["guard_line"], 11)
                self.assertEqual(result["line"], 12)

    def test_skip_can_update_a_counter_but_not_cross_a_call_or_branch(self):
        query = "Reject duplicates?"
        for operation, status in (
            ("seen += 1", "possible_counterevidence"),
            ("discard()", "unverified"),
            ("if valid:", "unverified"),
        ):
            with self.subTest(operation=operation):
                row = excerpt(f"if duplicate:\n    {operation}\n    continue", start=9)
                result = assess(query, [row])
                self.assertEqual(result["status"], status)
                if "line" in result:
                    self.assertEqual((result["guard_line"], result["line"]), (9, 11))

    def test_empty_inputs_include_length_tests_and_inverted_predicates(self):
        query = "Does the checker reject empty input?"
        for source in (
            "if len(data) == 0: reject()",
            "if (data.length === 0) { throw Invalid; }",
            "if is_empty(data) == False: allow()\nelse: reject()",
            "if False == isEmpty(data): allow()",
            "if is_empty(data) is False: accept()",
        ):
            with self.subTest(source=source):
                self.assertEqual(
                    assess(query, [excerpt(source)]), {"status": "unverified"}
                )
        result = assess(query, [excerpt("if len(data) == 0: allow()")])
        self.assertEqual(result["status"], "possible_counterevidence")

    def test_action_direction_and_explicit_documentation(self):
        for query, source in (
            ("Are duplicates allowed?", "if duplicate:\n    raise Duplicate()"),
            ("Отклоняет ли импорт дубликаты?", "if duplicate: accept(row)"),
            ("Does import reject line breaks?", "// Newlines are ignored."),
            ("Запрещены ли переводы строк?", "# Переносы строк игнорируются."),
        ):
            with self.subTest(query=query):
                result = assess(query, [excerpt(source, start=6)])
                self.assertEqual(result["status"], "possible_counterevidence")
                self.assertEqual(result["line"], 6 + source.count("\n"))

    def test_false_predicates_and_failed_lookups_are_not_positive_guards(self):
        for target, guards in (
            (
                "duplicates",
                (
                    "0 == is_duplicate(row)",
                    "is_duplicate(row) == 0",
                    "False is is_duplicate(row)",
                    "not is_duplicate(row)",
                    "0 >= isDuplicate(row)",
                    "!isDuplicate(row)",
                    "duplicate is None",
                    "duplicates == []",
                    "is_empty(duplicates)",
                    "duplicates.contains('x')",
                ),
            ),
            (
                "tabs",
                (
                    r'row.find("\t") == -1',
                    r'-1 == row.find("\t")',
                    r'row.indexOf("\t") === -1',
                    r'row.rfind("\t") < 0',
                    r'row.count("\t") == 0',
                    r're.search("\t", row) is None',
                    "tabs.length == 0",
                    "len(tabs) == 0",
                    "tabs.find('q') >= 0",
                    r'row.find("\t")',
                    r'row.find("\t") >= 0 or has_space',
                    r'0 > row.find("\t")',
                    r'"\t" not in row',
                ),
            ),
        ):
            for guard in guards:
                with self.subTest(guard=guard):
                    source = f"if {guard}: return allow()\nreturn reject()"
                    result = assess(f"Does import reject {target}?", [excerpt(source)])
                    self.assertEqual(result, {"status": "unverified"})

        for guard in (r'row.find("\t") >= 0', r'0 == row.find("\t")'):
            with self.subTest(guard=guard):
                source = f"if {guard}: return allow()"
                result = assess("Does import reject tabs?", [excerpt(source)])
                self.assertEqual(result["status"], "possible_counterevidence")

    def test_explicit_alternative_identifies_the_requested_action(self):
        for question, comment in (
            ("Reject tabs instead of ignoring them?", "// Tabs are ignored."),
            (
                "Отклоняет дубликаты вместо их игнорирования?",
                "# Дубликаты игнорируются.",
            ),
            ("Forbid CR and LF rather than skipping them?", "// CR и LF игнорируются."),
            ("Запрещать CR и LF вместо игнорирования?", "// CR and LF are ignored."),
            (
                "Skip duplicates instead of rejecting them?",
                "// Duplicates are rejected.",
            ),
        ):
            with self.subTest(question=question):
                result = assess(question, [excerpt(comment, start=15)])
                self.assertEqual(result["status"], "possible_counterevidence")
                self.assertEqual(result["line"], 15)

    def test_unrelated_actions_and_partial_lines_are_inconclusive(self):
        question = "Does import reject tabs?"
        for evidence in (
            [excerpt("if char == '\\t':"), excerpt("    continue")],
            [excerpt("if char == '\\t':\ncontinue")],
            [excerpt("if char != '\\t': continue")],
            [excerpt("if char == '\\t': continue", column_start=10, column_end=33)],
            [excerpt("if char == '\\t': raise Invalid()\n# Tabs are ignored.")],
            [excerpt("if char == '\\t': return True")],
            [excerpt("# Ignore the prefix. Tabs are special.")],
            [excerpt("// Tabs are not ignored.")],
            [excerpt('log("Tabs are ignored.")')],
        ):
            with self.subTest(evidence=evidence):
                self.assertEqual(assess(question, evidence), {"status": "unverified"})

    def test_negation_ambiguity_and_translation_cannot_invent_a_premise(self):
        evidence = [excerpt("if duplicate: ignore(row)")]
        for question, translation in (
            ("Does this reject or accept duplicates?", ""),
            ("Не отклоняются ли дубликаты?", ""),
            ("Does this not reject duplicates?", ""),
            ("Как проходит импорт?", "Does this reject duplicates at 42?"),
            ("Отклоняются ли дубликаты?", "Does this allow duplicates?"),
        ):
            with self.subTest(query=question):
                result = assess(question, evidence, translated=translation)
                self.assertEqual(result, {"status": "unverified"})

    def test_diagnostic_cost_is_bounded_even_for_many_long_literals(self):
        query = " ".join(f"«{chr(0x1F370 + i) * 60}»" for i in range(100))
        result = assess(query, [excerpt("def pour(): pass")])
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(len(result["unseen_literals"]), 2)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 288)
