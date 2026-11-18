import unittest
from unittest.mock import Mock, patch
import requests
from google.auth.exceptions import TransportError
from export_payments import api, verify


class PaymentRetryTests(unittest.TestCase):
    def ok(self):
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {'done': True}
        return response

    def test_token_transport_error_recovers_without_logging_exception_text(self):
        session = Mock()
        session.request.side_effect = [TransportError('private details'), self.ok()]
        with patch('export_payments.time.sleep') as sleep, patch('builtins.print') as log:
            self.assertEqual(api(session, 'GET', 'https://example'), {'done': True})
        sleep.assert_called_once_with(15)
        self.assertNotIn('private details', str(log.call_args_list))
        self.assertNotIn('https://example', str(log.call_args_list))

    def test_retries_temporary_http_responses(self):
        for status in (408, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                session = Mock()
                session.request.side_effect = [Mock(ok=False, status_code=status), self.ok()]
                with patch('export_payments.time.sleep'), patch('builtins.print'):
                    self.assertEqual(api(session, 'GET', 'https://example'), {'done': True})
                self.assertEqual(session.request.call_count, 2)

    def test_absolute_write_can_be_replayed_after_lost_response(self):
        session = Mock()
        session.request.side_effect = [requests.exceptions.ReadTimeout(), self.ok()]
        payload = {'requests': [{'updateCells': {'rows': []}}, {'repeatCell': {}}]}
        with patch('export_payments.time.sleep'), patch('builtins.print'):
            api(session, 'POST', 'https://example:batchUpdate', json=payload)
        first, second = session.request.call_args_list
        self.assertEqual(first, second)

    def test_uncertain_row_append_is_never_repeated(self):
        session = Mock()
        session.request.side_effect = requests.exceptions.ReadTimeout()
        with patch('export_payments.time.sleep') as sleep, patch('builtins.print'):
            with self.assertRaises(requests.exceptions.ReadTimeout):
                api(session, 'POST', 'https://example:batchUpdate',
                    json={'requests': [{'appendDimension': {}}]})
        session.request.assert_called_once()
        sleep.assert_not_called()

    def test_permanent_http_errors_fail_without_retry(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                session = Mock()
                session.request.return_value = Mock(ok=False, status_code=status)
                with patch('export_payments.time.sleep') as sleep:
                    with self.assertRaisesRegex(RuntimeError, str(status)):
                        api(session, 'GET', 'https://example')
                session.request.assert_called_once()
                sleep.assert_not_called()

    def test_network_failure_stops_after_five_attempts(self):
        for error in (TransportError, requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            with self.subTest(error=error):
                session = Mock()
                session.request.side_effect = error()
                with patch('export_payments.time.sleep') as sleep, patch('builtins.print'):
                    with self.assertRaises(error):
                        api(session, 'GET', 'https://example')
                self.assertEqual(session.request.call_count, 5)
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [15, 30, 45, 60])

    def test_verification_still_rejects_missing_rows_and_changed_values(self):
        rows = [['account', 'id', 1.5, 100.0, 'RUB', 'ok', '', '']]
        verify(rows, rows)
        for actual in ([], [['account', 'id', 1.5, 99.0, 'RUB', 'ok', '', '']]):
            with self.assertRaises(ValueError):
                verify(actual, rows)


if __name__ == '__main__':
    unittest.main()
