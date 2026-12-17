"""Offline regression tests for the photo export."""
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from photos import sync_photos as sync


class PhotoExportTests(unittest.TestCase):
    def test_all_accounts_and_archive_without_duplicate_status_rows(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            ATTACH DATABASE ':memory:' AS public;
            CREATE TABLE public.article(nm_id, vendor_code, local_vendor_code, account);
            CREATE TABLE public.card_data(article_id, subject_name, photo_link);
            CREATE TABLE public.card_status(nm_id, account, status);
            INSERT INTO public.article VALUES (1,'001','wild1','A'), (2,'2','wild1','B'),
                (3,'3','wild1','C'), (4,'4','wild2','C');
            INSERT INTO public.card_data VALUES (2,'b','https://example.org/b'),
                (3,'c','https://example.org/c'), (4,'d','https://example.org/d');
            INSERT INTO public.card_status VALUES (2,'B','deleted'), (2,'B','trashed'),
                (4,'C','trashed');
        """)
        cards = db.execute(sync.SQL).fetchall()
        old = [[1, "", "001", "None", "wild1", "A"]]
        rows = sync.export_rows(cards, old, ["A"])
        self.assertEqual([row[0] for row in rows], [3, 1, 2, 4])
        self.assertEqual(rows[1], old[0])
        self.assertEqual(rows, sync.export_rows(cards, rows, ["A"]))

    def test_account_identity_and_incomplete_source(self):
        card = (1, "", "0", "https://example.org/a", "wild", "A")
        other = (*card[:-1], "B")
        rows = sync.export_rows([card, other], [], ["A"])
        self.assertEqual(len(rows), 2)
        with self.assertRaises(ValueError):
            sync.export_rows([card], rows, ["A"])
        with self.assertRaises(ValueError):
            sync.export_rows([card, card], [], [])

    def test_existing_photo_keeps_priority(self):
        old = [[2, "item", 2, "https://example.org/b", "wild1", "B"]]
        cards = [(1, "item", "1", "https://example.org/a", "WILD1", "A"),
                 (2, "item", "2", "https://example.org/b", "wild1", "B")]
        self.assertEqual(sync.export_rows(cards, old, [])[0], old[0])

    def test_preview_and_capacity_growth(self):
        settings = Mock()
        settings.parent = Path(".")
        settings.read_text.return_value = '{"target":{"book":"test","gid":1,"title":"Photos"}}'
        session = Mock()
        card = (1, "item", "0", None, "wild", "new")
        with (patch.object(sync, "load_dotenv"),
              patch.dict(sync.os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": "unused"}),
              patch.object(sync, "Credentials"),
              patch.object(sync, "AuthorizedSession") as auth,
              patch.object(sync, "check_sheet", return_value=1),
              patch.object(sync, "read_sheet", side_effect=[[], [], [[1, "item", 0, "None", "wild", "new"]]]) as read,
              patch.object(sync, "read_cards", return_value=[card])):
            auth.return_value.__enter__.return_value = session
            sync.refresh(settings, preview=True)
            session.post.assert_not_called()
            session.put.assert_not_called()
            sync.refresh(settings, preview=False)
            growth = session.post.call_args.kwargs["json"]["requests"][0]["appendDimension"]
            self.assertEqual(growth, {"sheetId": 1, "dimension": "ROWS", "length": 1})
            session.put.assert_called_once()
            self.assertEqual(read.call_args.args[-1], "'Photos'!A1:G2")
