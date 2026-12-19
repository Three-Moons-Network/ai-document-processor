"""
AI Document Processor — Lambda Handler

S3 file uploads trigger this handler. It reads the file content (PDF text, image OCR),
passes it to Claude for structured extraction based on document type, writes results
to DynamoDB, and sends an SES notification.

Supported document types:
  - invoice:   Vendor, amount, date, line items, payment terms
  - receipt:   Vendor, amount, date, category, payment method
  - contract:  Parties, dates, key terms, obligations, renewal terms
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import anthropic
import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "2048"))
DYNAMODB_TABLE = os.environ.get("DYNAMODB_TABLE", "documents")
DYNAMODB_REGION = os.environ.get("AWS_REGION", "us-east-1")
SES_SENDER = os.environ.get("SES_SENDER_EMAIL", "noreply@example.com")
SES_REGION = os.environ.get("AWS_REGION", "us-east-1")

# Supported document types and their extraction schemas
DOCUMENT_TYPES = {"invoice", "receipt", "contract"}

EXTRACTION_SCHEMAS: dict[str, str] = {
    "invoice": """{
  "vendor": "Company name",
  "vendor_email": "Email if available",
  "invoice_number": "Invoice ID",
  "date": "YYYY-MM-DD",
  "due_date": "YYYY-MM-DD or null",
  "amount": "Decimal as string",
  "currency": "USD, EUR, etc.",
  "line_items": [
    {"description": "Item description", "quantity": 1, "unit_price": "0.00", "total": "0.00"}
  ],
  "subtotal": "0.00",
  "tax": "0.00",
  "total": "0.00",
  "payment_terms": "Net 30, Due on receipt, etc.",
  "notes": "Any additional info"
}""",
    "receipt": """{
  "vendor": "Business name",
  "date": "YYYY-MM-DD",
  "time": "HH:MM or null",
  "amount": "Decimal as string",
  "currency": "USD, EUR, etc.",
  "category": "Groceries, Office, Travel, Other",
  "items": [
    {"description": "Item description", "quantity": 1, "price": "0.00"}
  ],
  "payment_method": "Cash, Credit Card, Debit Card, etc.",
  "location": "Physical location if available",
  "notes": "Any additional info"
}""",
    "contract": """{
  "title": "Contract title or name",
  "parties": ["Party 1", "Party 2", "..."],
  "effective_date": "YYYY-MM-DD or null",
  "end_date": "YYYY-MM-DD or null",
  "contract_type": "NDA, Service Agreement, Lease, etc.",
  "key_terms": [
    {"term": "Name of term", "description": "What it means"}
  ],
  "obligations": [
    {"party": "Party name", "obligation": "What they must do"}
  ],
  "renewal_terms": "Auto-renew, Must provide notice X days prior, etc.",
  "termination_conditions": "How the contract can be terminated",
  "jurisdiction": "Governing law / jurisdiction",
  "notes": "Any additional important info"
}""",
}

SYSTEM_PROMPTS: dict[str, str] = {
    "invoice": (
        "You are an expert invoice processor. Extract all relevant information from the provided invoice. "
        "Return ONLY valid JSON matching the schema provided. Be precise with dates (YYYY-MM-DD format), "
        "amounts (as decimal strings), and currencies. If a field is not present, use null. "
        "For line items, extract each distinct item."
    ),
    "receipt": (
        "You are an expert receipt processor. Extract all relevant information from the provided receipt. "
        "Return ONLY valid JSON matching the schema provided. Dates must be YYYY-MM-DD format. "
        "Amounts must be decimal strings. If a field is not available, use null. "
        "For items, extract each distinct purchase."
    ),
    "contract": (
        "You are an expert legal contract analyst. Extract the key information from the provided contract. "
        "Return ONLY valid JSON matching the schema provided. Dates must be YYYY-MM-DD format or null. "
        "Extract all parties, key terms, obligations, and renewal conditions. "
        "Focus on capturing the most important obligations and terms."
    ),
}


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class DocumentRecord:
    """DynamoDB record for an extracted document."""

    document_id: str
    document_type: str
    s3_bucket: str
    s3_key: str
    extracted_data: dict[str, Any]
    extraction_status: str  # "success" or "failed"
    error_message: str | None
    processing_time_ms: int
    timestamp: str  # ISO 8601
    notify_email: str | None


@dataclass
class ExtractionResult:
    """Result of document extraction."""

    success: bool
    data: dict[str, Any] | None
    error: str | None
    latency_ms: int


# ---------------------------------------------------------------------------
# AWS Clients
# ---------------------------------------------------------------------------


def get_s3_client() -> boto3.client:
    """Get S3 client."""
    return boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def get_dynamodb_client() -> boto3.client:
    """Get DynamoDB client."""
    return boto3.client("dynamodb", region_name=DYNAMODB_REGION)


def get_ses_client() -> boto3.client:
    """Get SES client."""
    return boto3.client("ses", region_name=SES_REGION)


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------


def detect_document_type(s3_key: str, file_content: str) -> str:
    """
    Detect document type from S3 key prefix or file content heuristics.

    Prefers explicit prefixes: invoices/, receipts/, contracts/
    Falls back to content inspection.
    """
    key_lower = s3_key.lower()

    if "invoice" in key_lower:
        return "invoice"
    if "receipt" in key_lower:
        return "receipt"
    if "contract" in key_lower:
        return "contract"

    # Heuristic: look for keywords in content
    content_lower = file_content.lower()
    if "invoice" in content_lower and (
        "vendor" in content_lower or "bill to" in content_lower
    ):
        return "invoice"
    if "receipt" in content_lower or "total:" in content_lower:
        return "receipt"
    if "agreement" in content_lower or "contract" in content_lower:
        return "contract"

    # Default to invoice if uncertain
    return "invoice"


def read_s3_file(bucket: str, key: str) -> str:
    """
    Read a file from S3 and return its text content.

    Handles text files, PDFs (basic text extraction), and image files (placeholder).
    """
    s3 = get_s3_client()

    try:
        response = s3.get_object(Bucket=bucket, Key=key)
        file_bytes = response["Body"].read()

        # If text file or JSON
        if key.lower().endswith((".txt", ".json", ".csv")):
            return file_bytes.decode("utf-8", errors="replace")

        # If PDF, attempt basic text extraction (in production, use pdfplumber or similar)
        if key.lower().endswith(".pdf"):
            # For this template, we'll return a placeholder message
            # In production, integrate pdfplumber or pypdf
            return f"[PDF Document: {key}]\n(PDF text extraction requires pdfplumber or pypdf library)\n{file_bytes[:500]}"

        # If image, return placeholder (in production, use OCR like pytesseract)
        if key.lower().endswith((".png", ".jpg", ".jpeg", ".gif")):
            return f"[Image Document: {key}]\n(Image OCR requires pytesseract or textract integration)"

        # Default: try to decode as text
        return file_bytes.decode("utf-8", errors="replace")

    except ClientError as e:
        logger.error(f"S3 read error: {e}")
        raise


def extract_with_claude(
    content: str,
    document_type: str,
) -> ExtractionResult:
    """
    Call Claude to extract structured data from document content.

    Returns parsed JSON if successful, error details otherwise.
    """
    if document_type not in DOCUMENT_TYPES:
        return ExtractionResult(
            success=False,
            data=None,
            error=f"Unsupported document type: {document_type}",
            latency_ms=0,
        )

    client = anthropic.Anthropic()
    system_prompt = SYSTEM_PROMPTS[document_type]
    schema = EXTRACTION_SCHEMAS[document_type]

    user_message = f"""Extract data from this {document_type} document. Return ONLY valid JSON.

Schema:
{schema}

Document:
{content}
"""

    start = time.monotonic()

    try:
        response = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=MAX_TOKENS,
            system=system_prompt,
            messages=[{"role": "user", "content": user_message}],
        )

        latency_ms = int((time.monotonic() - start) * 1000)
        result_text = response.content[0].text

        # Parse JSON response
        try:
            data = json.loads(result_text)
            return ExtractionResult(
                success=True, data=data, error=None, latency_ms=latency_ms
            )
        except json.JSONDecodeError as e:
            return ExtractionResult(
                success=False,
                data=None,
                error=f"Invalid JSON from Claude: {e!s}",
                latency_ms=latency_ms,
            )

    except anthropic.APIError as e:
        latency_ms = int((time.monotonic() - start) * 1000)
        logger.error(f"Anthropic API error: {e}")
        return ExtractionResult(
            success=False,
            data=None,
            error=f"Claude API error: {getattr(e, 'status_code', 'unknown')}",
            latency_ms=latency_ms,
        )


def save_to_dynamodb(record: DocumentRecord) -> bool:
    """Save extracted document record to DynamoDB."""
    dynamodb = get_dynamodb_client()

    item = {
        "document_id": {"S": record.document_id},
        "document_type": {"S": record.document_type},
        "s3_bucket": {"S": record.s3_bucket},
        "s3_key": {"S": record.s3_key},
        "extracted_data": {"S": json.dumps(record.extracted_data)},
        "extraction_status": {"S": record.extraction_status},
        "processing_time_ms": {"N": str(record.processing_time_ms)},
        "timestamp": {"S": record.timestamp},
    }

    if record.error_message:
        item["error_message"] = {"S": record.error_message}

    if record.notify_email:
        item["notify_email"] = {"S": record.notify_email}

    try:
        dynamodb.put_item(TableName=DYNAMODB_TABLE, Item=item)
        logger.info(f"Saved document {record.document_id} to DynamoDB")
        return True
    except ClientError as e:
        logger.error(f"DynamoDB save error: {e}")
        return False


def send_notification(record: DocumentRecord) -> bool:
    """Send SES notification of extraction result."""
    if not record.notify_email:
        return True  # No email to send

    ses = get_ses_client()

    status_icon = "✓" if record.extraction_status == "success" else "✗"
    subject = f"{status_icon} Document Extraction: {record.document_type.title()}"

    if record.extraction_status == "success":
        body_text = f"""Document extraction completed successfully.

Document Type: {record.document_type.title()}
Document ID: {record.document_id}
S3 Location: s3://{record.s3_bucket}/{record.s3_key}
Processing Time: {record.processing_time_ms}ms

Extracted Data:
{json.dumps(record.extracted_data, indent=2)}
"""
        body_html = f"""<html><body>
<h2>Document Extraction Complete</h2>
<p><strong>Document Type:</strong> {record.document_type.title()}</p>
<p><strong>Document ID:</strong> {record.document_id}</p>
<p><strong>S3 Location:</strong> s3://{record.s3_bucket}/{record.s3_key}</p>
<p><strong>Processing Time:</strong> {record.processing_time_ms}ms</p>
<h3>Extracted Data:</h3>
<pre>{json.dumps(record.extracted_data, indent=2)}</pre>
</body></html>"""
    else:
        body_text = f"""Document extraction failed.

Document Type: {record.document_type.title()}
Document ID: {record.document_id}
S3 Location: s3://{record.s3_bucket}/{record.s3_key}
Error: {record.error_message}
"""
        body_html = f"""<html><body>
<h2>Document Extraction Failed</h2>
<p><strong>Document Type:</strong> {record.document_type.title()}</p>
<p><strong>Document ID:</strong> {record.document_id}</p>
<p><strong>S3 Location:</strong> s3://{record.s3_bucket}/{record.s3_key}</p>
<p><strong>Error:</strong> {record.error_message}</p>
</body></html>"""

    try:
        ses.send_email(
            Source=SES_SENDER,
            Destination={"ToAddresses": [record.notify_email]},
            Message={
                "Subject": {"Data": subject},
                "Body": {
                    "Text": {"Data": body_text},
                    "Html": {"Data": body_html},
                },
            },
        )
        logger.info(f"Sent notification email to {record.notify_email}")
        return True
    except ClientError as e:
        logger.error(f"SES send error: {e}")
        return False


# ---------------------------------------------------------------------------
# Lambda entry point
# ---------------------------------------------------------------------------


def lambda_handler(event: dict, context: Any) -> dict:
    """
    AWS Lambda handler for S3 event notifications.

    Expects an S3 event with bucket and key. Extracts the document using Claude,
    saves results to DynamoDB, and sends SES notification.

    Returns:
      - Success response with document ID
      - Error response with details
    """
    logger.info("Processing document extraction", extra={"event": event})

    try:
        # Parse S3 event
        if "Records" not in event or not event["Records"]:
            raise ValueError("No S3 records in event")

        record = event["Records"][0]
        bucket = record["s3"]["bucket"]["name"]
        key = record["s3"]["object"]["key"]

        logger.info("Processing S3 object", extra={"bucket": bucket, "key": key})

        # Extract notification email from S3 object tags if available
        notify_email = None
        if "x-amz-meta-notify-email" in record.get("s3", {}).get("object", {}):
            notify_email = record["s3"]["object"]["x-amz-meta-notify-email"]

        # Read file from S3
        start_total = time.monotonic()
        file_content = read_s3_file(bucket, key)

        # Detect document type
        document_type = detect_document_type(key, file_content)
        logger.info(f"Detected document type: {document_type}")

        # Extract with Claude
        extraction = extract_with_claude(file_content, document_type)

        # Prepare DynamoDB record
        document_id = str(uuid4())
        total_ms = int((time.monotonic() - start_total) * 1000)

        db_record = DocumentRecord(
            document_id=document_id,
            document_type=document_type,
            s3_bucket=bucket,
            s3_key=key,
            extracted_data=extraction.data or {},
            extraction_status="success" if extraction.success else "failed",
            error_message=extraction.error,
            processing_time_ms=total_ms,
            timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            notify_email=notify_email,
        )

        # Save to DynamoDB
        db_success = save_to_dynamodb(db_record)

        # Send notification
        notify_success = send_notification(db_record)

        return {
            "statusCode": 200 if extraction.success else 400,
            "body": json.dumps(
                {
                    "document_id": document_id,
                    "document_type": document_type,
                    "success": extraction.success,
                    "extraction_status": db_record.extraction_status,
                    "error": extraction.error,
                    "data": extraction.data,
                    "processing_time_ms": total_ms,
                    "dynamodb_saved": db_success,
                    "notification_sent": notify_success,
                }
            ),
        }

    except Exception as e:
        logger.exception("Unexpected error in document processor")
        return {
            "statusCode": 500,
            "body": json.dumps(
                {
                    "error": "Internal server error",
                    "details": str(e),
                }
            ),
        }
