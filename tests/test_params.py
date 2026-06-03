from __future__ import annotations

import io
import unittest

import openpyxl

from src.runtime.params import (
    derive_params_workbook_candidates,
    find_placeholders,
    format_missing_parameters_file_error,
    format_unresolved_parameters_error,
    parse_params_workbook,
    substitute_placeholders,
)


class ParamsTests(unittest.TestCase):
    def test_find_placeholders_returns_sorted_unique_names(self) -> None:
        script = (
            'page.goto("{{url}}")\n'
            'page.get_by_role("textbox").fill("{{first_name}}")\n'
            'page.get_by_role("textbox").fill("{{url}}")\n'
        )

        self.assertEqual(find_placeholders(script), ["first_name", "url"])

    def test_find_placeholders_returns_empty_list_when_script_is_raw(self) -> None:
        script = 'page.goto("https://example.test")\npage.click("text=Submit")\n'

        self.assertEqual(find_placeholders(script), [])

    def test_derive_params_workbook_candidates_uses_sibling_xlsx(self) -> None:
        self.assertEqual(
            derive_params_workbook_candidates("recordings/demo/demo.py"),
            ["recordings/demo/demo_params.xlsx"],
        )

    def test_parse_params_workbook_reads_requested_data_row(self) -> None:
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "params"
        sheet.append(["url", "first_name"])
        sheet.append(["https://example.test", "john"])
        sheet.append(["https://second.test", "jane"])

        raw = io.BytesIO()
        workbook.save(raw)

        self.assertEqual(
            parse_params_workbook(raw.getvalue(), row_index=1),
            {"url": "https://second.test", "first_name": "jane"},
        )

    def test_substitute_placeholders_rewrites_string_literals(self) -> None:
        script = (
            'page.goto("{{url}}")\n'
            'page.get_by_role("textbox").fill("{{first_name}}")\n'
        )

        prepared, resolved, unresolved = substitute_placeholders(
            script,
            {"url": "https://example.test", "first_name": 'Jane "JJ" Doe'},
        )

        self.assertIn("https://example.test", prepared)
        self.assertIn('Jane "JJ" Doe', prepared)
        self.assertEqual(resolved, ["first_name", "url"])
        self.assertEqual(unresolved, [])

    def test_substitute_placeholders_reports_missing_workbook_keys(self) -> None:
        prepared, resolved, unresolved = substitute_placeholders(
            'page.goto("{{url}}")\npage.fill("input", "{{first_name}}")\n',
            {"url": "https://example.test"},
        )

        self.assertIn("https://example.test", prepared)
        self.assertEqual(resolved, ["url"])
        self.assertEqual(unresolved, ["first_name"])

    def test_parameter_error_messages_reference_workbook_contract(self) -> None:
        missing = format_missing_parameters_file_error(
            "recordings/demo/demo.py",
            ["recordings/demo/demo_params.xlsx"],
        )
        unresolved = format_unresolved_parameters_error(
            ["first_name", "url"],
            parameters_file_key="recordings/demo/demo_params.xlsx",
        )

        self.assertIn("demo_params.xlsx", missing)
        self.assertIn("first_name, url", unresolved)
        self.assertIn("demo_params.xlsx", unresolved)


if __name__ == "__main__":
    unittest.main()
