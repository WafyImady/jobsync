import base64
import json
import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("GEMINI_API_KEY", "test-key")

import worker


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _make_gmail_message(from_addr, subject, body, date_str="Tue, 01 Dec 2026 10:00:00 +0000"):
    return {
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": from_addr},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": date_str},
            ],
            "body": {"data": _b64(body)},
        },
    }


class WorkerTests(unittest.TestCase):
    def test_html_body_skips_style_and_script_tags(self):
        html = (
            "<html><head><style>.btn { color: red; }</style>"
            "<script>console.log('tracking');</script></head>"
            "<body><p>Thank you for applying to <b>IBM</b>.</p>"
            "<p>Next steps soon.</p></body></html>"
        )
        payload = {"mimeType": "text/html", "body": {"data": _b64(html)}}

        body = worker._email_body(payload)

        self.assertEqual(body, "Thank you for applying to IBM. Next steps soon.")

    def test_plain_text_parts_are_joined(self):
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("Part one")}},
                {"mimeType": "text/plain", "body": {"data": _b64("Part two")}},
            ],
        }

        self.assertEqual(worker._email_body(payload), "Part one\nPart two")

    def test_fetch_candidate_messages_paginates_and_reverses_order(self):
        service = MagicMock()
        list_call = service.users.return_value.messages.return_value.list
        list_call.return_value.execute.side_effect = [
            {
                "messages": [{"id": "newest"}, {"id": "middle"}],
                "nextPageToken": "page-2",
            },
            {
                "messages": [{"id": "middle"}, {"id": "oldest"}],
            },
        ]

        messages = worker.fetch_candidate_messages(service, max_pages=5)

        self.assertEqual([m["id"] for m in messages], ["oldest", "middle", "newest"])
        self.assertEqual(list_call.call_count, 2)

    def test_should_skip_email_filters_promos_and_keeps_job_emails(self):
        self.assertTrue(
            worker._should_skip_email(
                ["INBOX", "CATEGORY_PROMOTIONS"],
                "careers@example.com",
                "Application update",
                "Thank you for applying",
            )
        )
        self.assertTrue(
            worker._should_skip_email(
                ["INBOX"],
                "deals@bank.example",
                "Special credit card offer just for you",
                "Get 5% cashback with this limited time offer.",
            )
        )
        self.assertFalse(
            worker._should_skip_email(
                ["INBOX"],
                "no-reply@greenhouse.io",
                "Next steps with Acme",
                "We would love to schedule a chat.",
            )
        )
        self.assertFalse(
            worker._should_skip_email(
                ["INBOX"],
                "hr@company.com",
                "Pleased to offer you the Software Engineer role",
                "Please review the attached details.",
            )
        )

    def test_upsert_application_guards_older_date_received(self):
        mock_cursor = MagicMock()
        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        with patch.object(worker.psycopg, "connect", return_value=mock_conn):
            worker.upsert_application("IBM", "AI Engineer", "Interviewing", "msg-1", None)

        sql = mock_cursor.execute.call_args[0][0]
        self.assertIn("applications.date_received IS NULL", sql)
        self.assertIn("EXCLUDED.date_received >= applications.date_received", sql)

    def test_process_recent_emails_preserves_acronyms_and_skips_ignore_upsert(self):
        service = MagicMock()
        service.users.return_value.messages.return_value.list.return_value.execute.return_value = {
            "messages": [
                {"id": "msg-job"},
                {"id": "msg-ignore"},
                {"id": "msg-promo"},
            ]
        }

        msg_map = {
            "msg-promo": _make_gmail_message("deals@shop.com", "Limited time offer!", "Save 40% today."),
            "msg-ignore": _make_gmail_message("jobs@newsletter.com", "Weekly hiring digest", "Top roles this week."),
            "msg-job": _make_gmail_message("recruiting@ibm.com", "Interview Invitation", "Interview for AI Engineer at IBM."),
        }

        service.users.return_value.messages.return_value.get.side_effect = (
            lambda userId, id, format: MagicMock(execute=MagicMock(return_value=msg_map[id]))
        )

        extract_side_effect = [
            {"company_name": "Newsletter", "role_title": "Digest", "status": "ignore"},
            {"company_name": "IBM", "role_title": "AI Engineer", "status": "Interviewing"},
        ]

        with (
            patch.object(worker, "get_processed_email_ids", return_value=set()),
            patch.object(worker, "extract_job_data", side_effect=extract_side_effect) as mock_extract,
            patch.object(worker, "upsert_application") as mock_upsert,
            patch.object(worker, "record_processed_email") as mock_record,
            patch.object(worker.time, "sleep"),
        ):
            worker.process_recent_emails(service)

        # msg-promo skipped locally without calling Gemini
        self.assertEqual(mock_extract.call_count, 2)
        self.assertIn("From: recruiting@ibm.com", mock_extract.call_args_list[1][0][0])

        # msg-ignore is recorded but not upserted into applications; msg-job keeps exact acronym casing
        mock_upsert.assert_called_once()
        upserted_args = mock_upsert.call_args[0]
        self.assertEqual(upserted_args[0], "IBM")
        self.assertEqual(upserted_args[1], "AI Engineer")
        self.assertEqual(upserted_args[2], "Interviewing")
        self.assertEqual(upserted_args[3], "msg-job")

        mock_record.assert_any_call("msg-promo", "skipped_filtered")
        mock_record.assert_any_call("msg-ignore", "ignore")
        mock_record.assert_any_call("msg-job")

    def test_extract_job_data_falls_back_on_transient_error(self):
        fallback_response = MagicMock(
            text=json.dumps(
                {"company_name": "Acme", "role_title": "Backend Engineer", "status": "applied"}
            )
        )
        with patch.object(
            worker.gemini_client.models,
            "generate_content",
            side_effect=[RuntimeError("503 service unavailable"), fallback_response],
        ) as mock_generate:
            result = worker.extract_job_data("Thank you for applying to Acme")

        self.assertEqual(mock_generate.call_count, 2)
        self.assertEqual(mock_generate.call_args_list[0].kwargs["model"], "gemini-3.8-flash")
        self.assertEqual(mock_generate.call_args_list[1].kwargs["model"], "gemini-3.6-flash")
        self.assertEqual(
            result,
            {"company_name": "Acme", "role_title": "Backend Engineer", "status": "Applied"},
        )

    def test_extract_job_data_raises_on_invalid_json_or_status(self):
        bad_status = MagicMock(
            text=json.dumps({"company_name": "Acme", "role_title": "SWE", "status": "Pending"})
        )
        with patch.object(worker.gemini_client.models, "generate_content", return_value=bad_status):
            with self.assertRaises(ValueError):
                worker.extract_job_data("Application received")

        bad_json = MagicMock(text="not-json")
        with patch.object(worker.gemini_client.models, "generate_content", return_value=bad_json):
            with self.assertRaises(json.JSONDecodeError):
                worker.extract_job_data("Application received")

    def test_process_recent_emails_stops_on_daily_quota_and_defers_remaining(self):
        service = MagicMock()
        service.users.return_value.messages.return_value.list.return_value.execute.return_value = {
            "messages": [{"id": "msg-3"}, {"id": "msg-2"}, {"id": "msg-1"}]
        }
        msg_map = {
            msg_id: _make_gmail_message("hr@acme.com", "Application update", "Your application status.")
            for msg_id in ("msg-1", "msg-2", "msg-3")
        }
        service.users.return_value.messages.return_value.get.side_effect = (
            lambda userId, id, format: MagicMock(execute=MagicMock(return_value=msg_map[id]))
        )

        with (
            patch.object(worker, "get_processed_email_ids", return_value=set()),
            patch.object(
                worker,
                "extract_job_data",
                side_effect=worker.GeminiDailyQuotaExceeded("quota exhausted"),
            ) as mock_extract,
            patch.object(worker, "upsert_application") as mock_upsert,
            patch.object(worker, "record_processed_email") as mock_record,
        ):
            worker.process_recent_emails(service)

        self.assertEqual(mock_extract.call_count, 1)
        mock_upsert.assert_not_called()
        mock_record.assert_not_called()

    def test_process_recent_emails_skips_empty_body_without_using_ai_cap(self):
        service = MagicMock()
        message_ids = ["msg-empty"] + [f"msg-{i}" for i in range(31)]
        service.users.return_value.messages.return_value.list.return_value.execute.return_value = {
            "messages": [{"id": msg_id} for msg_id in reversed(message_ids)]
        }

        msg_map = {"msg-empty": _make_gmail_message("hr@acme.com", "Update", "")}
        for i in range(31):
            msg_map[f"msg-{i}"] = _make_gmail_message(
                "hr@acme.com",
                f"Application {i}",
                f"Thank you for applying to role {i}.",
            )

        service.users.return_value.messages.return_value.get.side_effect = (
            lambda userId, id, format: MagicMock(execute=MagicMock(return_value=msg_map[id]))
        )

        with (
            patch.object(worker, "get_processed_email_ids", return_value=set()),
            patch.object(
                worker,
                "extract_job_data",
                return_value={"company_name": "Acme", "role_title": "SWE", "status": "Applied"},
            ) as mock_extract,
            patch.object(worker, "upsert_application") as mock_upsert,
            patch.object(worker, "record_processed_email") as mock_record,
            patch.object(worker.time, "sleep"),
        ):
            worker.process_recent_emails(service)

        mock_record.assert_any_call("msg-empty", "skipped_no_body")
        self.assertEqual(mock_extract.call_count, 30)
        self.assertEqual(mock_upsert.call_count, 30)


if __name__ == "__main__":
    unittest.main()
