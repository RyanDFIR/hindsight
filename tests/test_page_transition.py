import unittest

from pyhindsight.utils import decode_page_transition


class TestDecodePageTransition(unittest.TestCase):

    def test_core_and_qualifiers(self):
        # typed, From Address Bar, chain start and end
        self.assertEqual(decode_page_transition(0x32000001),
                         'typed; From Address Bar; Navigation Chain Start; Navigation Chain End; ')

    def test_signed_value_from_an_older_database(self):
        # link with Server Redirect and Navigation Chain End, stored as a negative int32
        self.assertEqual(decode_page_transition(0xA0000000 - (1 << 32)),
                         'link; Navigation Chain End; Server Redirect; ')

    def test_unknown_core_keeps_its_number(self):
        # Before, an unknown core type was dropped and only the qualifiers were shown.
        self.assertEqual(decode_page_transition(0x10000000 | 42),
                         '[Error - Unknown Transition: 42]; Navigation Chain Start; ')

    def test_unknown_qualifier_bits_keep_their_number(self):
        # 0x00400000 was FROM_API_2 in Chrome 87 to 92, which Hindsight has no label for.
        self.assertEqual(decode_page_transition(0x00400000 | 0),
                         'link; [Error - Unknown Qualifier Bits: 0x00400000]; ')

    def test_none_and_strings_pass_through(self):
        self.assertIsNone(decode_page_transition(None))
        self.assertEqual(decode_page_transition('Typed'), 'Typed')


if __name__ == '__main__':
    unittest.main()
