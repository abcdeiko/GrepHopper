import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from grephopper.local_model import _cited, _findings, complete
from grephopper.research import _validate_claims


class LocalFormats(unittest.TestCase):
    evidence = [dict(id="E2", path="a.py", start=4, end=6)]

    def test_cited_answer(self):
        result = json.loads(_cited("Sources: E2\nAnswer: Explanation.\nSEARCH more"))
        self.assertEqual(result["follow_up_queries"], ["more"])
        self.assertEqual(
            _validate_claims(result["claims"], self.evidence)[1], "Explanation. [E2]"
        )

    def test_single_line_answer_excludes_search_directives(self):
        result = json.loads(_cited("Е2 | Объяснение.\nSEARCH: more"))
        self.assertEqual(result["follow_up_queries"], ["more"])
        self.assertEqual(
            _validate_claims(result["claims"], self.evidence)[1], "Объяснение. [E2]"
        )
        abstention = json.loads(_cited("НЕДОСТАТОЧНО ДАННЫХ"))
        self.assertTrue(abstention["abstain"])
        self.assertEqual(abstention["claims"], [])
        self.assertEqual(
            json.loads(_cited("E2 | НЕДОСТАТОЧНО ДАННЫХ.\nSEARCH validation")),
            {"claims": [], "abstain": True, "follow_up_queries": ["validation"]},
        )

    def test_unknown_ids_fail(self):
        with self.assertRaises(ValueError):
            _validate_claims(
                json.loads(_cited("Sources: E5\nAnswer: claim"))["claims"],
                self.evidence,
            )

    def test_multiple_claims_keep_their_own_citations(self):
        evidence = [*self.evidence, dict(id="E3", path="b.py", start=1, end=2)]
        result = json.loads(
            _cited("Е2,E2 | First fact.\nE3 | Second fact.\nSEARCH more")
        )
        self.assertEqual(result["follow_up_queries"], ["more"])
        self.assertEqual(
            _validate_claims(result["claims"], evidence)[1],
            "First fact. [E2]\n\nSecond fact. [E3]",
        )
        with self.assertRaisesRegex(ValueError, "unknown evidence references"):
            _validate_claims(result["claims"], self.evidence)

    def test_abstention_with_citations_or_inline_search(self):
        for reply, queries in [
            ("НЕДОСТАТОЧНО ДАННЫХ | E1,Е2", []),
            ("НЕДОСТАТОЧНО ДАННЫХ | SEARCH read_u8", ["read_u8"]),
            ("NOT ENOUGH EVIDENCE. SEARCH: read_u8", ["read_u8"]),
            ("E1 | NOT ENOUGH EVIDENCE.\nSEARCH read_u8", ["read_u8"]),
        ]:
            with self.subTest(reply=reply):
                self.assertEqual(
                    json.loads(_cited(reply)),
                    {"claims": [], "abstain": True, "follow_up_queries": queries},
                )

    def test_abstention_with_empty_citation_field(self):
        for reply, queries in [
            (" | НЕДОСТАТОЧНО ДАННЫХ", []),
            (
                "| НЕДОСТАТОЧНО ДАННЫХ\nSEARCH gjson.go arrayOrMap",
                ["gjson.go arrayOrMap"],
            ),
            ("| NOT ENOUGH EVIDENCE.\nSEARCH: read_u8", ["read_u8"]),
            (
                "| НЕДОСТАТОЧНО ДАННЫХ: нет кода.\r\n \t\r\n SEARCH: read_u8",
                ["read_u8"],
            ),
        ]:
            with self.subTest(reply=reply):
                self.assertEqual(
                    json.loads(_cited(reply)),
                    {"claims": [], "abstain": True, "follow_up_queries": queries},
                )

    def test_explained_abstention_requires_separate_search_and_discards_prose(self):
        for line in [
            "НЕДОСТАТОЧНО ДАННЫХ | Не показана реализация.",
            "НЕДОСТАТОЧНО ДАННЫХ: код не показан.",
            " | НЕДОСТАТОЧНО ДАННЫХ: код загрузки NullUUID из SQL не показан.",
            "E1 | НЕДОСТАТОЧНО ДАННЫХ для определения результата.",
            "E3 | НЕДОСТАТОЧНО ДАННЫХ о форме хранения.",
            "E5 | НЕДОСТАТОЧНО ДАННЫХ. Видна только сортировка по |a, b| b.cmp(a).",
            "NOT ENOUGH EVIDENCE: only a || b is visible.",
            "E1,E2 | НЕДОСТАТОЧНО ДАННЫХ. Maybe устанавливает optional = true.",
        ]:
            with self.subTest(line=line):
                with self.assertRaises(ValueError):
                    _cited(line)
                self.assertEqual(
                    json.loads(_cited(f"{line}  \nSEARCH: impl Scan")),
                    {"claims": [], "abstain": True, "follow_up_queries": ["impl Scan"]},
                )

    def test_rejects_mixed_or_unstructured_research_replies(self):
        for reply in [
            "| Uncited fact.\nSEARCH more",
            "НЕДОСТАТОЧНО ДАННЫХ | E2 | Fact.\nSEARCH more",
            "НЕДОСТАТОЧНО ДАННЫХ: нет кода | Е1,Е2 | Fact.\nSEARCH more",
            "Uncited fact.\nSEARCH more",
            "| НЕДОСТАТОЧНО ДАННЫХ\nE2 | Fact.\nSEARCH more",
            "E2 | Fact.\n| НЕДОСТАТОЧНО ДАННЫХ: нет кода.\nSEARCH more",
            "НЕДОСТАТОЧНО ДАННЫХ | нет кода.\nE2 | Fact.\nSEARCH more",
            "E2 | НЕДОСТАТОЧНО ДАННЫХ: нет кода. SEARCH more",
            "НЕДОСТАТОЧНО ДАННЫХ: нет кода.\nSEARCH:   ",
            "НЕДОСТАТОЧНО ДАННЫХ | SEARCH:\nSEARCH more",
            "| НЕДОСТАТОЧНО ДАННЫХ\nSEARCH\nSEARCH more",
            "SEARCH: more",
            "E2 | Fact.\nE3 | NOT ENOUGH EVIDENCE",
            "НЕДОСТАТОЧНО ДАННЫХ | E2\nE2 | Fact.",
            "НЕДОСТАТОЧНО ДАННЫХ | E2 | Fact.",
            "E2 | НЕДОСТАТОЧНО ДАННЫХ because the code is missing.",
            "E2 | SEARCH: locate missing code",
            "E2 | SEARCH:",
            "E1 | E2",
            "E1 | E2,Е3",
            "E1 | E2 | E3",
            "Unstructured commentary\nE2 | Fact.",
            "E2 | Fact.\nUncited continuation.",
            "E2 | Fact.\nSEARCH more\nE3 | Another fact.",
            "SEARCH more",
            "E2 | First.\nE2 | E999 |",
            "E2 | First.\nE2 | E999\t|",
            "E2 | First.\nE2 | , |",
            "E2 | First.\nE2 | | E999 | Unsupported",
            "E2 | First.\nE2 | E999, | Unsupported",
            "E2 | First.\nE2 | NOT ENOUGH EVIDENCE, SEARCH missing",
            "Sources: E2\nAnswer: First.\nE999 | Unsupported",
        ]:
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                _cited(reply)

    def test_line_derived_references(self):
        for text in [
            "VERDICT: 5 | high | defect",
            "Line: 5-5\nSeverity: High\nBug: defect",
        ]:
            claim = json.loads(_findings(text, "a.py", self.evidence))["findings"][0]
            self.assertEqual(claim["citations"], ["E2"])
            self.assertEqual(claim["line"], 5)
        for path, line in [("b.py", 5), ("a.py", 8)]:
            claims = json.loads(
                _findings(f"{line} | high | defect", path, self.evidence)
            )["findings"]
            with self.assertRaises(ValueError):
                _validate_claims(claims, self.evidence)

    def test_malformed_review_fails(self):
        with self.assertRaises(ValueError):
            _findings("Unknown", "a.py", self.evidence)

    def test_structured_generation_uses_direct_model_template(self):
        tokenizer = Mock()
        tokenizer.apply_chat_template.return_value = "prompt"
        tokenizer.encode.return_value = [1]
        mlx = SimpleNamespace(generate=Mock(return_value='"ok":true}'))
        sampling = SimpleNamespace(make_logits_processors=Mock())
        messages = [{"role": "user", "content": '{"task": {}, "evidence": []}'}]
        with (
            patch.dict(sys.modules, {"mlx_lm": mlx, "mlx_lm.sample_utils": sampling}),
            patch("grephopper.local_model._load", return_value=(object(), tokenizer)),
        ):
            content, _ = complete("local", messages, 128)
        self.assertEqual(json.loads(content), {"ok": True})
        tokenizer.apply_chat_template.assert_called_once_with(
            messages, tokenize=False, add_generation_prompt=True, enable_thinking=False
        )

    def test_research_generation_uses_stream_count_and_rejects_truncation(self):
        tokenizer = Mock()
        tokenizer.apply_chat_template.return_value = "prompt"
        tokenizer.encode.return_value = [1]
        mlx = SimpleNamespace(stream_generate=Mock())
        sampling = SimpleNamespace(make_logits_processors=Mock())
        task = {"mode": "research", "question": "How does it work?"}
        messages = [
            {"role": "user", "content": json.dumps({"task": task, "evidence": []})}
        ]
        model = object()
        with (
            patch.dict(sys.modules, {"mlx_lm": mlx, "mlx_lm.sample_utils": sampling}),
            patch("grephopper.local_model._load", return_value=(model, tokenizer)),
        ):
            for finish_reason in ["stop", "length", None]:
                with self.subTest(finish_reason=finish_reason):
                    mlx.stream_generate.return_value = iter(
                        [
                            SimpleNamespace(text="E2 | Fact.\nE3", finish_reason=None),
                            SimpleNamespace(
                                text=" | Another fact.",
                                finish_reason=finish_reason,
                                generation_tokens=17,
                            ),
                        ]
                    )
                    if finish_reason == "stop":
                        content, count = complete("local", messages, 1200)
                        self.assertEqual(count, 17)
                        self.assertEqual(len(json.loads(content)["claims"]), 2)
                    else:
                        with self.assertRaisesRegex(
                            ValueError, "Incomplete local research response"
                        ):
                            complete("local", messages, 1200)

        mlx.stream_generate.assert_called_with(
            model,
            tokenizer,
            prompt=[1],
            max_tokens=128,
            logits_processors=sampling.make_logits_processors.return_value,
        )
