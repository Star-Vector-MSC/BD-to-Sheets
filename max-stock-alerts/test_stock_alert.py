from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from stock_alert import AlertError, apply_alerts, message_batches, read_notified, send_message, stock_days


class StocksTest(unittest.TestCase):
    def test_category_numeric_days_and_message(self):
        data = [
            ["wild", "Модель", "Товарная группа", "Предмет"],
            ["wild1", "Ореховая смесь", "Россия", "Орехи"],
            ["wild2", "Модель", "Аромадиффузор", "Парфюм для дома"],
            ["wild3", "Аромадиффузор", None, "Парфюм для дома"],
            ["wild4", "Духи", "", "Парфюм для дома"],
            ["wild5", "Орехи", "", "Орехи"],
            ["wild6", "Орехи", "", "Орехи"],
            ["wild7", "Орехи", "", "Орехи"],
            ["wild3", "Аромадиффузор", "", "Парфюм для дома"],
            ["wild8", "Орехи", "", "Орехи"],
            ["wild9", "Орехи", "", "Орехи"],
        ]
        days = [
            ["Остаток\nна дней"], [Decimal(0)], [Decimal(1)], [Decimal("1.21")], [Decimal(0)],
            ["Нет продаж"], [Decimal(5)], [], [Decimal(8)], ["#N/A"],
        ]
        batches = list(message_batches(stock_days(data, days), set()))
        self.assertEqual(
            batches, [[("wild1", "wild1 — 0 дней"), ("wild2", "wild2 — 1 день"), ("wild3", "wild3 — 1,21 дня")]]
        )

    def test_rejects_shifted_header(self):
        with self.assertRaises(AlertError):
            stock_days([["wild", "Модель", "Товарная группа", "Предмет"]], [["FBS остаток на дней"]])

    def test_no_duplicates_and_rearm_on_five(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            sent = Mock()
            self.assertEqual(apply_alerts({"wild1": Decimal(0)}, path, sent), 1)
            self.assertEqual(apply_alerts({"wild1": Decimal(1)}, path, sent), 0)
            self.assertEqual(apply_alerts({}, path, sent), 0)
            self.assertEqual(apply_alerts({"wild1": Decimal(2)}, path, sent), 0)
            self.assertEqual(apply_alerts({"wild1": Decimal(5)}, path, sent), 0)
            self.assertEqual(apply_alerts({"wild1": Decimal("4.99")}, path, sent), 1)
            self.assertEqual(sent.call_count, 2)

    def test_failed_delivery_does_not_consume_alert(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            first = {"wild1": Decimal(0)}
            with self.assertRaises(AlertError):
                apply_alerts(first, path, Mock(side_effect=AlertError("failure")))
            self.assertEqual(read_notified(path), set())
            self.assertEqual(apply_alerts(first, path, Mock()), 1)

    def test_partial_delivery_retries_only_unsent_batch(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            stocks = {f"wild{index}": Decimal(0) for index in range(250)}
            send = Mock(side_effect=[None, AlertError("failure")])
            with self.assertRaises(AlertError):
                apply_alerts(stocks, path, send, pause=Mock())
            confirmed = read_notified(path)
            self.assertTrue(0 < len(confirmed) < 250)
            self.assertEqual(apply_alerts(stocks, path, Mock(), pause=Mock()), 250 - len(confirmed))

    def test_max_requires_message_id_and_uses_private_recipient(self):
        with patch("stock_alert.max_request", return_value={"message": {"body": {"mid": "mid.example"}}}) as request:
            send_message("example", 123, "wild1 — 0 дней")
            request.assert_called_once_with("example", "/messages?user_id=123", {"text": "wild1 — 0 дней"})
            request.return_value = {"message": "error"}
            with self.assertRaises(AlertError):
                send_message("example", 123, "wild1 — 0 дней")


if __name__ == "__main__":
    unittest.main()
