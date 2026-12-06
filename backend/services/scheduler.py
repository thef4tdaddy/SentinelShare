import os
import traceback
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler  # type: ignore
from sqlalchemy import or_, update
from sqlmodel import Session, col, select

from backend.database import engine
from backend.models import GlobalSettings, ProcessedEmail, ProcessingRun
from backend.security import encrypt_content, get_email_content_hash
from backend.services.categorizer import Categorizer
from backend.services.command_service import CommandService
from backend.services.detector import ReceiptDetector
from backend.services.email_service import EmailService
from backend.services.forwarder import EmailForwarder
from backend.services.learning_service import LearningService

scheduler = BackgroundScheduler()


def redact_email(email):
    """
    Redacts the middle part of an email for safer logging, e.g. "j****e@domain.com"
    """
    if not isinstance(email, str) or "@" not in email:
        return "[REDACTED]"
    name, domain = email.split("@", 1)
    if len(name) <= 2:
        redacted = "*" * len(name)
    else:
        redacted = name[0] + "*" * (len(name) - 2) + name[-1]
    return f"{redacted}@{domain}"


def process_emails():
    # 0. Check for SECRET_KEY to ensure encryption services are available
    if not os.environ.get("SECRET_KEY"):
        print(
            "❌ SECRET_KEY not set. Skipping email processing to prevent encryption errors."
        )
        return

    print("🔄 Checking for new emails...")

    # Get the poll interval for tracking
    poll_interval = int(os.environ.get("POLL_INTERVAL", "60"))

    # Initialize run_id to None in case of early exception
    run_id = None

    # Create a processing run record
    try:
        with Session(engine) as session:
            # Check if checking is disabled globally
            try:
                disable_setting = session.exec(
                    select(GlobalSettings).where(
                        GlobalSettings.key == "disable_checking"
                    )
                ).first()
                if disable_setting and disable_setting.value.lower() == "true":
                    print(
                        "⏸️ Email checking is disabled globally via settings. Skipping."
                    )
                    return
            except Exception as e:
                print(f"⚠️ Error checking disable_checking setting: {type(e).__name__}")

            processing_run = ProcessingRun(
                started_at=datetime.now(timezone.utc),
                check_interval_minutes=poll_interval,
                status="running",
            )
            session.add(processing_run)
            session.commit()
            session.refresh(processing_run)
            run_id = processing_run.id
    except Exception as e:
        print(f"❌ Error creating processing run record: {type(e).__name__}")
        return

    # Check for overlapping runs (Lock Mechanism)
    try:
        with Session(engine) as session:
            # Look for runs started in the last 5 minutes that are still running
            # This prevents double-execution if the scheduler is duplicated (e.g. multiple dynos)
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
            active_run = session.exec(
                select(ProcessingRun)
                .where(ProcessingRun.status == "running")
                .where(ProcessingRun.started_at > cutoff)
                .where(ProcessingRun.id != run_id)  # Exclude current run
            ).first()

            if active_run:
                print(
                    f"⚠️ Scheduler overlap detected (Run {active_run.id} is active). Skipping this execution."
                )
                # Mark current text run as skipped/duplicate
                run = session.get(ProcessingRun, run_id)
                if run:
                    run.status = "skipped"
                    run.error_message = f"Overlap with Run {active_run.id}"
                    run.completed_at = datetime.now(timezone.utc)
                    session.add(run)
                    session.commit()
                return

    except Exception:
        pass  # If DB check fails, proceed cautiously

    emails_checked = 0
    emails_processed_count = 0
    emails_forwarded_count = 0
    error_occurred = False
    error_msg = None

    def mailbox_messages():
        nonlocal error_occurred, error_msg
        configuration_errors: list[str] = []
        accounts = EmailService.get_all_accounts(errors=configuration_errors)
        if configuration_errors:
            error_occurred = True
            error_msg = configuration_errors[0]
        if not accounts:
            error_occurred = True
            error_msg = "No email accounts configured"
        for i, account in enumerate(accounts, 1):
            try:
                user = account["email"]
                method = account.get("auth_method", "password")
                token = None
                if method == "oauth2":
                    import asyncio

                    token = asyncio.run(
                        EmailService._get_oauth2_access_token(account["account_id"])
                    )
                    if not token:
                        raise ConnectionError("OAuth2 refresh failed")
                for message in EmailService.iter_recent_emails(
                    user,
                    account.get("password"),
                    account.get("imap_server", "imap.gmail.com"),
                    imap_port=account.get("imap_port", 993),
                    auth_method=method,
                    access_token=token,
                ):
                    message["account_email"] = user
                    yield message
            except Exception as exc:
                error_occurred = True
                error_msg = f"Error scanning account #{i}: Connection failed ({type(exc).__name__})"

    try:
        with Session(engine) as session:
            # Check target email (Wife)
            target_email = os.environ.get("WIFE_EMAIL")
            if not target_email:
                print("❌ WIFE_EMAIL not set, cannot forward.")
                error_msg = "WIFE_EMAIL not configured"
                # Update run with error
                run = session.get(ProcessingRun, run_id)
                if run:
                    run.completed_at = datetime.now(timezone.utc)
                    run.emails_checked = emails_checked
                    run.emails_processed = 0
                    run.emails_forwarded = 0
                    run.status = "error"
                    run.error_message = error_msg
                    session.add(run)
                    session.commit()
                return

            # Pre-fetch category rules for batch optimization
            from backend.models import CategoryRule

            category_rules = list(
                session.exec(
                    select(CategoryRule).order_by(CategoryRule.priority.desc())  # type: ignore
                ).all()
            )

            for email_data in mailbox_messages():
                emails_checked += 1
                try:
                    # Check if already processed (deduplication by Message-ID OR Content Hash)
                    msg_id = email_data.get("message_id")
                    content_hash = get_email_content_hash(email_data)

                    existing = None
                    if msg_id:
                        existing = session.exec(
                            select(ProcessedEmail).where(
                                ProcessedEmail.email_id == msg_id
                            )
                        ).first()

                    if not existing:
                        existing = session.exec(
                            select(ProcessedEmail).where(
                                ProcessedEmail.content_hash == content_hash
                            )
                        ).first()

                    if existing:
                        print(
                            f"⚠️ Email {msg_id or content_hash[:8]} already processed. Skipping."
                        )
                        continue

                    # This is a new email to process
                    emails_processed_count += 1

                    # Get the account this email belongs to
                    account_email = email_data.get("account_email", "unknown")

                    # Checks for Command (Reply from Wife)

                    if CommandService.is_command_email(email_data):
                        print(
                            f"   💬 Detected command email from {email_data.get('from')}"
                        )
                        if CommandService.process_command(email_data):
                            status = "command_executed"
                            reason = "User command"
                        else:
                            status = "ignored"
                            reason = "Command from wife (no action)"

                        # Log it (with encryption and retention if needed, though commands usually don't need body retention)
                        processed = ProcessedEmail(
                            email_id=msg_id or "unknown",
                            subject=email_data.get("subject", ""),
                            sender=email_data.get("from", ""),
                            received_at=datetime.now(timezone.utc),
                            processed_at=datetime.now(timezone.utc),
                            status=status,
                            account_email=account_email,
                            category="command",
                            reason=reason,
                            content_hash=content_hash,
                            retention_expires_at=datetime.now(timezone.utc)
                            + timedelta(hours=24),
                            encrypted_body=encrypt_content(email_data.get("body", "")),
                            encrypted_html=encrypt_content(
                                email_data.get("html_body", "")
                            ),
                        )
                        session.add(processed)
                        session.commit()
                        print(f"✅ Command processed with status: {status}")
                        continue

                    # Detect (passing session for manual rules/preferences)
                    is_receipt = ReceiptDetector.is_receipt(email_data, session=session)

                    # Use new smart categorization system
                    category = Categorizer.predict_category(
                        email_data, session=session, rules=category_rules
                    )
                    # Fallback to hardcoded logic if no rules matched
                    if category == "other":
                        category = Categorizer.get_fallback_category(email_data)

                    LearningService.run_shadow_mode(session, email_data)

                    print(
                        f"   🔍 Analyzing: {email_data.get('subject')} | From: {email_data.get('from')}"
                    )
                    print(f"      -> Is Receipt: {is_receipt} | Category: {category}")

                    status = "ignored"
                    reason = "Not a receipt"

                    if is_receipt:
                        # Forward
                        print(f"      🚀 Forwarding to {target_email}...")
                        success = EmailForwarder.forward_email(email_data, target_email)
                        status = "forwarded" if success else "error"
                        reason = "Detected as receipt" if success else "SMTP Error"
                        if success:
                            emails_forwarded_count += 1
                        else:
                            error_occurred = True
                            error_msg = "SMTP delivery failed"

                    # Save to DB
                    processed = ProcessedEmail(
                        email_id=msg_id or "unknown",
                        subject=email_data.get("subject", ""),
                        sender=email_data.get("from", ""),
                        received_at=datetime.now(timezone.utc),  # Approximate
                        processed_at=datetime.now(timezone.utc),
                        status=status,
                        account_email=account_email,
                        category=category,
                        reason=reason,
                        content_hash=content_hash,
                        retention_expires_at=datetime.now(timezone.utc)
                        + timedelta(hours=24),
                        encrypted_body=encrypt_content(email_data.get("body", "")),
                        encrypted_html=encrypt_content(email_data.get("html_body", "")),
                    )
                    session.add(processed)
                    session.commit()
                    print(f"💾 Saved status: {status} (Account: {account_email})")

                except Exception as e:
                    print(
                        f"❌ Error processing individual email {email_data.get('subject', 'unknown')}: {e}"
                    )
                    traceback.print_exc()
                    session.rollback()
                    # Mark that an error occurred during this run and update error message
                    error_occurred = True
                    subject = email_data.get("subject", "unknown")
                    if error_msg:
                        error_msg += f"; error processing email '{subject}'"
                    else:
                        error_msg = f"Error processing email '{subject}'"
                    # Continue to next email

            # Update the processing run with final counts
            run = session.get(ProcessingRun, run_id)
            if run:
                run.completed_at = datetime.now(timezone.utc)
                run.emails_checked = emails_checked
                run.emails_processed = emails_processed_count
                run.emails_forwarded = emails_forwarded_count
                run.status = "error" if error_occurred else "completed"
                run.error_message = error_msg
                session.add(run)

                # Run rule promotion logic
                if emails_checked:
                    LearningService.auto_promote_rules(session)

                session.commit()

    except Exception as e:
        print(f"❌ Error during email processing: {type(e).__name__}")
        # Update run with error only if run_id was successfully created
        if run_id is not None:
            with Session(engine) as session:
                run = session.get(ProcessingRun, run_id)
                if run:
                    run.completed_at = datetime.now(timezone.utc)
                    run.status = "error"
                    run.error_message = str(e)
                    session.add(run)
                    session.commit()


def start_scheduler():
    poll_interval = int(os.environ.get("POLL_INTERVAL", "60"))
    scheduler.add_job(process_emails, "interval", minutes=poll_interval)
    # Register the cleanup job
    scheduler.add_job(cleanup_expired_emails, "interval", hours=1)
    scheduler.start()
    print(f"⏰ Scheduler started. Polling every {poll_interval} minutes.")


def cleanup_expired_emails():
    """Cleanup encrypted bodies and HTML for emails older than 24 hours."""
    print("🧹 Cleaning up expired email bodies...")
    try:
        with Session(engine) as session:
            now = datetime.now(timezone.utc)
            session.execute(
                update(ProcessedEmail)
                .where(
                    col(ProcessedEmail.retention_expires_at) < now,
                    or_(
                        col(ProcessedEmail.encrypted_body).is_not(None),
                        col(ProcessedEmail.encrypted_html).is_not(None),
                    ),
                )
                .values(encrypted_body=None, encrypted_html=None)
            )
            session.commit()
    except Exception as e:
        print(f"❌ Error during cleanup: {type(e).__name__}")


def stop_scheduler():
    scheduler.shutdown()
    print("🛑 Scheduler stopped.")
