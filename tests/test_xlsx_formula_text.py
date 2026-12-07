import datetime
import io
import unittest
import zipfile

import openpyxl
import xlsxwriter

from pyhindsight.analysis import AnalysisSession, NoneSafeWorksheet
from pyhindsight.browsers.webbrowser import WebBrowser

UTC = datetime.timezone.utc

# What a site could put in a cookie, a storage value or a response header.
PAYLOADS = [
    '=HYPERLINK("http://attacker.example/","click")',
    '=WEBSERVICE("http://attacker.example/")',
    "=cmd|'/c calc'!A1",
    '=1+1',
    # xlsxwriter writes "{=...}" as an array formula even with strings_to_formulas off.
    '{=1+1}',
    '{=HYPERLINK("http://attacker.example/","click")}',
]


def _cookie(n, payload):
    item = WebBrowser.CookieItem(
        profile='p', host_key=f'.site{n}.test', path='/', name=f'cookie-{n}', value=payload,
        creation_utc=datetime.datetime(2024, 6, 1, 0, 0, n, tzinfo=UTC),
        last_access_utc=None, secure=False, http_only=False)
    item.interpretation = payload
    item.source_item = 'Cookies'
    return item


def _local_storage(n, payload):
    return WebBrowser.LocalStorageItem(
        profile='p', origin='https://example.test', key=f'key-{n}', value=payload, seq=n,
        state='Live', source_path='Local Storage/leveldb', last_modified=None)


class TestXlsxFormulaText(unittest.TestCase):
    """A value from the evidence that starts with "=" is written as text.

    xlsxwriter's write() turns such a string into a formula unless the workbook is
    told not to. Most columns go through write(), and their values come from the sites
    the user visited, so a site could put a live formula in the examiner's report, or
    a malformed one that makes Excel call the workbook corrupt.
    """

    @classmethod
    def setUpClass(cls):
        session = AnalysisSession.__new__(AnalysisSession)
        session.parsed_artifacts = [_cookie(n, p) for n, p in enumerate(PAYLOADS)]
        session.parsed_storage = [_local_storage(n, p) for n, p in enumerate(PAYLOADS)]
        session.parsed_extension_data = []
        session.parsed_sync_data = []
        session.preferences = []
        session.installed_extensions = None
        session.plugin_results = {}
        session.timezone = UTC
        session.artifact_filter = None

        buffer = io.BytesIO()
        session.generate_excel(buffer)
        buffer.seek(0)
        workbook = openpyxl.load_workbook(buffer)
        cls.cells = [cell for sheet in workbook for row in sheet.iter_rows() for cell in row
                     if cell.value is not None]

    def test_no_cell_is_a_formula(self):
        formulas = [f'{cell.parent.title}!{cell.coordinate}: {cell.value}'
                    for cell in self.cells if cell.data_type == 'f']
        self.assertEqual([], formulas)

    def test_the_values_are_kept_as_written(self):
        # In both the Timeline and Storage sheets, unchanged: not dropped, not escaped.
        for sheet in ('Timeline', 'Storage'):
            values = {cell.value for cell in self.cells if cell.parent.title == sheet}
            for payload in PAYLOADS:
                with self.subTest(sheet=sheet, payload=payload):
                    self.assertIn(payload, values)


class TestWriteFormulaText(unittest.TestCase):
    """NoneSafeWorksheet.write() keeps formula-like strings as text.

    Uses the workbook options generate_excel() uses. With those, the only string
    write() would still make a formula is one that starts with "{=" and ends with "}"
    (an array formula); "=..." is covered by strings_to_formulas being off.
    """

    def _write(self, values):
        buffer = io.BytesIO()
        workbook = xlsxwriter.Workbook(
            buffer, {'in_memory': True, 'strings_to_urls': False, 'strings_to_formulas': False})
        workbook.worksheet_class = NoneSafeWorksheet
        worksheet = workbook.add_worksheet('Sheet')
        for col, value in enumerate(values):
            worksheet.write(0, col, value)
        workbook.close()
        buffer.seek(0)
        with zipfile.ZipFile(buffer) as archive:
            sheet_xml = archive.read('xl/worksheets/sheet1.xml').decode('utf-8')
        buffer.seek(0)
        row = next(openpyxl.load_workbook(buffer)['Sheet'].iter_rows(max_col=len(values)))
        return sheet_xml, row

    def assertText(self, value):
        sheet_xml, (cell,) = self._write([value])
        self.assertNotIn('<f', sheet_xml)
        self.assertEqual('s', cell.data_type)
        self.assertEqual(value, cell.value)

    def test_array_formula_is_text(self):
        for value in ('{=1+1}', '{=SUM(A1:A2)}', '{=}', '{=HYPERLINK("http://x.example/")}'):
            with self.subTest(value=value):
                self.assertText(value)

    def test_leading_equals_stays_text(self):
        for value in ('=1+1', '=HYPERLINK("http://x.example/")', "=cmd|'/c calc'!A1"):
            with self.subTest(value=value):
                self.assertText(value)

    def test_near_misses_stay_text(self):
        for value in ('{=1+1', '{ =1+1}', 'x{=1+1}', '{1+1}'):
            with self.subTest(value=value):
                self.assertText(value)

    def test_urls_and_numeric_strings_stay_text(self):
        for value in ('http://example.com/', 'mailto:a@example.com', '123', '1e5'):
            with self.subTest(value=value):
                self.assertText(value)

    def test_long_array_formula_is_truncated_with_marker(self):
        value = '{=' + 'A' * NoneSafeWorksheet.MAX_CELL_LENGTH + '}'
        sheet_xml, (cell,) = self._write([value])
        self.assertNotIn('<f', sheet_xml)
        self.assertEqual(NoneSafeWorksheet.MAX_CELL_LENGTH, len(cell.value))
        self.assertTrue(cell.value.endswith(NoneSafeWorksheet.TRUNCATION_SUFFIX))

    def test_other_types_unchanged(self):
        _, row = self._write([42, 1.5, None, '', True, 'plain'])
        self.assertEqual([42, 1.5, None, None, True, 'plain'], [cell.value for cell in row])
        self.assertEqual(['n', 'n', 'n', 'n', 'b', 's'], [cell.data_type for cell in row])


if __name__ == '__main__':
    unittest.main()
