import io
import unittest

import openpyxl
import xlsxwriter
import xlsxwriter.worksheet

from pyhindsight.analysis import NoneSafeWorksheet


def _build_workbook():
    """Build a workbook wired up the way generate_excel() does."""
    buffer = io.BytesIO()
    workbook = xlsxwriter.Workbook(buffer, {'in_memory': True, 'strings_to_urls': False, 'strings_to_formulas': False})
    workbook.worksheet_class = NoneSafeWorksheet
    return workbook, buffer


class TestXlsxNoneSafety(unittest.TestCase):
    """A None in one column must not silently drop the rest of the row.

    The typed writers raise on None (len(None) / isnan(None)). Rows are written
    column by column inside one try/except, so an unguarded None used to abort the
    row partway through. The columns already written stayed, everything after was
    lost, and the result looked like a complete row. None is legitimate in the data:
    Firefox stores NULL in moz_places.title, and items read from flat JSON (DNR
    rules.json) have no LevelDB seq/offset.
    """

    def test_stock_xlsxwriter_still_raises_on_none(self):
        # Guards the premise: if xlsxwriter ever starts accepting None on its own,
        # this test fails and the workaround can be reconsidered.
        buffer = io.BytesIO()
        workbook = xlsxwriter.Workbook(buffer, {'in_memory': True})
        worksheet = workbook.add_worksheet('stock')

        with self.assertRaises(TypeError):
            worksheet.write_string(0, 0, None)
        with self.assertRaises(TypeError):
            worksheet.write_number(0, 1, None)

        workbook.close()

    def test_none_does_not_truncate_the_rest_of_the_row(self):
        workbook, buffer = _build_workbook()
        cell_format = workbook.add_format({'font_color': 'blue'})
        worksheet = workbook.add_worksheet('Timeline')

        # A Firefox history row whose title is NULL in moz_places.
        worksheet.write_string(0, 0, 'url', cell_format)
        worksheet.write_string(0, 2, 'http://example.com/', cell_format)
        worksheet.write_string(0, 3, None, cell_format)  # the NULL title
        worksheet.write(0, 6, r'P:\profile', cell_format)
        worksheet.write(0, 13, 18, cell_format)
        worksheet.write_string(0, 16, 'Redirect (temporary)', cell_format)

        # A DNR rules.json row, which has no LevelDB sequence number.
        worksheet.write_string(1, 0, 'dnr extension rules', cell_format)
        worksheet.write_number(1, 9, None, cell_format)  # the absent seq
        worksheet.write_string(1, 10, 'Live', cell_format)

        workbook.close()

        rows = list(openpyxl.load_workbook(io.BytesIO(buffer.getvalue())).active.iter_rows(values_only=True))

        # The None renders as an empty cell rather than a fabricated '' or 0 ...
        self.assertIsNone(rows[0][3])
        self.assertIsNone(rows[1][9])

        # ... and every column after it still reaches the sheet.
        self.assertEqual(rows[0][6], r'P:\profile')
        self.assertEqual(rows[0][13], 18)
        self.assertEqual(rows[0][16], 'Redirect (temporary)')
        self.assertEqual(rows[1][10], 'Live')

    def test_long_string_is_truncated_with_marker(self):
        # Excel caps cells at 32,767 characters. Stock xlsxwriter truncates to that
        # limit silently, so the file stays openable but a reader can't tell the
        # value was cut. Marking it makes the cut visible in the output itself.
        workbook, buffer = _build_workbook()
        worksheet = workbook.add_worksheet('long')

        long_value = 'x' * 40000
        worksheet.write_string(0, 0, long_value)
        worksheet.write(0, 1, long_value)  # generic write() dispatch for strings

        workbook.close()

        rows = list(openpyxl.load_workbook(io.BytesIO(buffer.getvalue())).active.iter_rows(values_only=True))

        for cell in (rows[0][0], rows[0][1]):
            self.assertEqual(len(cell), NoneSafeWorksheet.MAX_CELL_LENGTH)
            self.assertTrue(cell.endswith(NoneSafeWorksheet.TRUNCATION_SUFFIX))

    def test_utf16_overflow_keeps_whole_code_points_and_marker(self):
        workbook, buffer = _build_workbook()
        worksheet = workbook.add_worksheet('utf16')
        emoji = '\U0001f600'
        worksheet.write_string(0, 0, emoji * 16384)
        # The suffix leaves room for 32,756 units. With a leading BMP
        # character, the next emoji would straddle the cutoff.
        worksheet.write(0, 1, 'x' + emoji * 16384)
        workbook.close()

        sheet = openpyxl.load_workbook(buffer).active
        for address, length, prefix in (
            ('A1', 32767, emoji * 16378),
            ('B1', 32766, 'x' + emoji * 16377),
        ):
            with self.subTest(cell=address):
                value = sheet[address].value
                self.assertEqual(len(value.encode('utf-16-le')) // 2, length)
                self.assertEqual(value, prefix + '<TRUNCATED>')

    def test_string_at_utf16_limit_is_unaffected(self):
        workbook, buffer = _build_workbook()
        worksheet = workbook.add_worksheet('utf16')
        value = 'x' + '\U0001f600' * 16383
        worksheet.write_string(0, 0, value)
        workbook.close()

        sheet = openpyxl.load_workbook(buffer).active
        self.assertEqual(sheet['A1'].value, value)

    def test_short_string_is_unaffected(self):
        workbook, buffer = _build_workbook()
        worksheet = workbook.add_worksheet('short')
        worksheet.write_string(0, 0, 'a normal value')
        workbook.close()

        rows = list(openpyxl.load_workbook(io.BytesIO(buffer.getvalue())).active.iter_rows(values_only=True))
        self.assertEqual(rows[0][0], 'a normal value')

    def test_a1_notation_still_works(self):
        # The overrides keep the base class's @convert_cell_args behaviour.
        workbook, buffer = _build_workbook()
        worksheet = workbook.add_worksheet('a1')

        worksheet.write_string('A1', 'text')
        worksheet.write_number('B1', 42)

        workbook.close()

        rows = list(openpyxl.load_workbook(io.BytesIO(buffer.getvalue())).active.iter_rows(values_only=True))
        self.assertEqual(rows[0][0], 'text')
        self.assertEqual(rows[0][1], 42)


class TestXlsxNonTextValues(unittest.TestCase):
    """A number or BLOB in a text column is written as text, and the row is kept.

    SQLite doesn't enforce column types. A number used to stop the row at that column
    (len() raised), and short bytes got past write_string but failed the whole workbook
    when it was saved.
    """

    def _row(self, value, writer='write_string'):
        workbook, buffer = _build_workbook()
        worksheet = workbook.add_worksheet('values')
        worksheet.write_string(0, 0, 'before')
        getattr(worksheet, writer)(0, 1, value)
        worksheet.write_string(0, 2, 'after')
        workbook.close()
        return next(openpyxl.load_workbook(io.BytesIO(buffer.getvalue())).active.iter_rows(values_only=True))

    def test_numbers_are_written_as_their_text(self):
        for value, shown in ((12345, '12345'), (1.5, '1.5'), (True, 'True')):
            with self.subTest(value=value):
                self.assertEqual(self._row(value), ('before', shown, 'after'))

    def test_bytes_are_written_escaped(self):
        for value in (b'abc', bytearray(b'a\x00\xff'), memoryview(b' x ')):
            with self.subTest(value=value):
                self.assertEqual(self._row(value), ('before', repr(bytes(value)), 'after'))

    def test_long_bytes_are_truncated_like_text(self):
        cell = self._row(b'x' * 40000)[1]
        self.assertEqual(len(cell), NoneSafeWorksheet.MAX_CELL_LENGTH)
        self.assertTrue(cell.startswith("b'xxx"))
        self.assertTrue(cell.endswith(NoneSafeWorksheet.TRUNCATION_SUFFIX))

    def test_bytes_through_generic_write(self):
        self.assertEqual(self._row(b'abc', writer='write'), ('before', "b'abc'", 'after'))

    def test_numeric_looking_bytes_through_generic_write_stay_text(self):
        # write() tries float() on a type it doesn't know, and float() accepts bytes.
        for value in (b'123', bytearray(b'nan'), memoryview(b'1e5')):
            with self.subTest(value=value):
                self.assertEqual(self._row(value, writer='write'), ('before', repr(bytes(value)), 'after'))

    def test_long_bytes_are_cut_before_escaping(self):
        # Escaping can quadruple the size, so only what fits in a cell is escaped.
        limit = NoneSafeWorksheet.MAX_CELL_LENGTH
        text = NoneSafeWorksheet.cell_text(b'\x00' * (limit * 10))
        self.assertEqual(text, repr(b'\x00' * limit))
        cell = self._row(b'\x00' * (limit * 10))[1]
        self.assertTrue(cell.startswith("b'\\x00\\x00"))
        self.assertTrue(cell.endswith(NoneSafeWorksheet.TRUNCATION_SUFFIX))


if __name__ == '__main__':
    unittest.main()
