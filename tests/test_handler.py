"""
Tests for the AI Document Processor Lambda handler.

Uses mocking to avoid real S3/DynamoDB/SES/Anthropic API calls during CI.
"""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock, patch


from src.handler import (
    detect_document_type,
    extract_with_claude,
    lambda_handler,
)


# ---------------------------------------------------------------------------
# detect_document_type
# ---------------------------------------------------------------------------


class TestDetectDocumentType:
    def test_detect_invoice_by_prefix(self):
        dtype = detect_document_type("invoices/inv-2024-001.txt", "Some content")
        assert dtype == "invoice"

    def test_detect_receipt_by_prefix(self):
        dtype = detect_document_type("receipts/receipt-001.txt", "Some content")
        assert dtype == "receipt"

    def test_detect_contract_by_prefix(self):
        dtype = detect_document_type("contracts/nda-2024.txt", "Some content")
        assert dtype == "contract"

    def test_detect_invoice_by_content(self):
        content = "Invoice #123456\nVendor: ACME Corp\nBill To: Client\nTotal: $500"
        dtype = detect_document_type("documents/doc.txt", content)
        assert dtype == "invoice"

    def test_detect_receipt_by_content(self):
        content = "Receipt\nDate: 2024-01-15\nTotal: $25.99"
        dtype = detect_document_type("documents/doc.txt", content)
        assert dtype == "receipt"

    def test_detect_contract_by_content(self):
        content = "Service Agreement\nBetween Company A and Company B..."
        dtype = detect_document_type("documents/doc.txt", content)
        assert dtype == "contract"

    def test_default_to_invoice(self):
        dtype = detect_document_type("unknown/doc.txt", "Random content")
        assert dtype == "invoice"


# ---------------------------------------------------------------------------
# extract_with_claude
# ---------------------------------------------------------------------------


def _mock_anthropic_response(json_str: str) -> MagicMock:
    """Build a mock anthropic.messages.create() response with JSON data."""
    response = MagicMock()
    response.content = [MagicMock(text=json_str)]
    response.model = "claude-sonnet-4-20250514"
    response.usage.input_tokens = 100
    response.usage.output_tokens = 50
    return response


class TestExtractWithClaude:
    @patch("src.handler.anthropic.Anthropic")
    def test_successful_invoice_extraction(self, mock_client_cls):
        mock_response_json = json.dumps(
            {
                "vendor": "ACME Corp",
                "invoice_number": "INV-001",
                "date": "2024-01-15",
                "amount": "1500.00",
                "currency": "USD",
                "total": "1500.00",
            }
        )
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            mock_response_json
        )
        mock_client_cls.return_value = mock_client

        result = extract_with_claude("Invoice content", "invoice")
        assert result.success
        assert result.data is not None
        assert result.data["vendor"] == "ACME Corp"
        assert result.error is None
        assert result.latency_ms >= 0

    @patch("src.handler.anthropic.Anthropic")
    def test_successful_receipt_extraction(self, mock_client_cls):
        mock_response_json = json.dumps(
            {
                "vendor": "Starbucks",
                "date": "2024-01-15",
                "amount": "6.50",
                "currency": "USD",
                "category": "Food & Beverage",
            }
        )
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            mock_response_json
        )
        mock_client_cls.return_value = mock_client

        result = extract_with_claude("Receipt content", "receipt")
        assert result.success
        assert result.data["category"] == "Food & Beverage"

    @patch("src.handler.anthropic.Anthropic")
    def test_successful_contract_extraction(self, mock_client_cls):
        mock_response_json = json.dumps(
            {
                "title": "Service Agreement",
                "parties": ["Company A", "Company B"],
                "effective_date": "2024-01-01",
                "contract_type": "Service Agreement",
            }
        )
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            mock_response_json
        )
        mock_client_cls.return_value = mock_client

        result = extract_with_claude("Contract content", "contract")
        assert result.success
        assert result.data["title"] == "Service Agreement"

    def test_invalid_document_type(self):
        result = extract_with_claude("Content", "invalid_type")
        assert not result.success
        assert "Unsupported document type" in result.error

    @patch("src.handler.anthropic.Anthropic")
    def test_invalid_json_response(self, mock_client_cls):
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            "not valid json {{{"
        )
        mock_client_cls.return_value = mock_client

        result = extract_with_claude("Content", "invoice")
        assert not result.success
        assert "Invalid JSON" in result.error

    @patch("src.handler.anthropic.Anthropic")
    def test_anthropic_api_error(self, mock_client_cls):
        import anthropic as anthropic_mod

        mock_client = MagicMock()
        mock_client.messages.create.side_effect = anthropic_mod.APIError(
            message="rate limited",
            request=MagicMock(),
            body=None,
        )
        mock_client_cls.return_value = mock_client

        result = extract_with_claude("Content", "invoice")
        assert not result.success
        assert "API error" in result.error


# ---------------------------------------------------------------------------
# lambda_handler
# ---------------------------------------------------------------------------


class TestLambdaHandler:
    @patch("src.handler.send_notification")
    @patch("src.handler.save_to_dynamodb")
    @patch("src.handler.extract_with_claude")
    @patch("src.handler.read_s3_file")
    def test_successful_document_processing(
        self,
        mock_read_s3,
        mock_extract,
        mock_save_db,
        mock_send_email,
    ):
        mock_read_s3.return_value = "Invoice content"
        mock_extract.return_value = MagicMock(
            success=True,
            data={"vendor": "ACME", "amount": "100.00"},
            error=None,
            latency_ms=500,
        )
        mock_save_db.return_value = True
        mock_send_email.return_value = True

        event = {
            "Records": [
                {
                    "s3": {
                        "bucket": {"name": "my-bucket"},
                        "object": {"key": "invoices/inv-001.txt"},
                    }
                }
            ]
        }

        result = lambda_handler(event, None)
        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["success"]
        assert body["document_type"] == "invoice"
        assert "document_id" in body
        assert body["dynamodb_saved"]
        assert body["notification_sent"]

    @patch("src.handler.send_notification")
    @patch("src.handler.save_to_dynamodb")
    @patch("src.handler.extract_with_claude")
    @patch("src.handler.read_s3_file")
    def test_extraction_failure_still_saves(
        self,
        mock_read_s3,
        mock_extract,
        mock_save_db,
        mock_send_email,
    ):
        mock_read_s3.return_value = "Invalid content"
        mock_extract.return_value = MagicMock(
            success=False,
            data=None,
            error="Invalid JSON from Claude",
            latency_ms=300,
        )
        mock_save_db.return_value = True
        mock_send_email.return_value = True

        event = {
            "Records": [
                {
                    "s3": {
                        "bucket": {"name": "my-bucket"},
                        "object": {"key": "receipts/receipt-001.txt"},
                    }
                }
            ]
        }

        result = lambda_handler(event, None)
        assert result["statusCode"] == 400
        body = json.loads(result["body"])
        assert not body["success"]
        assert body["extraction_status"] == "failed"
        assert "Invalid JSON" in body["error"]
        assert body["dynamodb_saved"]

    def test_missing_s3_records(self):
        event = {"Records": []}
        result = lambda_handler(event, None)
        assert result["statusCode"] == 500
        assert "No S3 records" in result["body"]

    @patch("src.handler.send_notification")
    @patch("src.handler.save_to_dynamodb")
    @patch("src.handler.extract_with_claude")
    @patch("src.handler.read_s3_file")
    def test_document_record_timestamp_iso(
        self,
        mock_read_s3,
        mock_extract,
        mock_save_db,
        mock_send_email,
    ):
        """Verify timestamp is ISO 8601 format."""
        mock_read_s3.return_value = "Content"
        mock_extract.return_value = MagicMock(
            success=True,
            data={},
            error=None,
            latency_ms=100,
        )
        mock_save_db.return_value = True
        mock_send_email.return_value = True

        event = {
            "Records": [
                {
                    "s3": {
                        "bucket": {"name": "bucket"},
                        "object": {"key": "doc.txt"},
                    }
                }
            ]
        }

        lambda_handler(event, None)

        # Verify save_to_dynamodb was called with a record
        assert mock_save_db.called
        call_args = mock_save_db.call_args
        record = call_args[0][0]
        assert record.timestamp.endswith("Z")
        # Verify it's parseable as ISO
        datetime.fromisoformat(record.timestamp.rstrip("Z"))
