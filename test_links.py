import unittest

import links


class LinksTest(unittest.TestCase):
    def test_find(self):
        for text, want in [
            ("Look: https://example.com/a?b=1&c=2.", ["https://example.com/a?b=1&c=2"]),
            ("(see http://x.org/wiki/A_(b))", ["http://x.org/wiki/A_(b)"]),
            ("www.cbc.ca, ok", ["https://www.cbc.ca"]),
            ("go to cbc.ca.", ["https://cbc.ca"]),
            ("amzn.to/3xYz and bit.ly/q", ["https://amzn.to/3xYz", "https://bit.ly/q"]),
            ("https://a.com https://a.com\nhttps://b.com", ["https://a.com", "https://b.com"]),
            ("example.com?x=1", ["https://example.com?x=1"]),
            ("mail joe.smith@example.com or joe@mail.example.ca", []),
            ("See you then.Bye at 5 p.m. for 12.50, file.txt", []),
            ("https:// nothing", []),
            ("", []), (None, []),
        ]:
            with self.subTest(text=text):
                self.assertEqual(links.find(text), want)

    def test_site(self):
        self.assertEqual(links.site("https://www.cbc.ca/news"), "cbc.ca")
        self.assertEqual(links.site("https://bank.com@bad.example/x"), "bad.example")


if __name__ == "__main__":
    unittest.main()
