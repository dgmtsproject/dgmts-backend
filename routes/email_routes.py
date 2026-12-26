from flask import Blueprint, request, jsonify
from services.email_service import send_email
from services import graph_mailer
from services.alert_service import (
    check_and_send_tiltmeter_alerts,
    check_and_send_seismograph_alert,
    check_and_send_smg3_seismograph_alert,
    check_and_send_seismograph_instrument_13453_alert,
    _check_single_syscom_background_instrument,
)
from services.connection_monitor_service import check_and_send_connection_lost_alerts
from services.instrument_utils import get_display_instrument_id
from supabase import create_client, Client
from config import Config
from models.static_db import static_db
from services import email_outbox_service
from datetime import datetime, timezone
import pytz
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
import requests

# Initialize Supabase client
supabase = create_client(Config.SUPABASE_URL, Config.SUPABASE_KEY)

# Create Blueprint
email_bp = Blueprint('email', __name__, url_prefix='/api')

@email_bp.route('/dgmts-static/send-mail', methods=['POST', 'OPTIONS'])
def dgmts_static_send_mail():
    """
    Universal email sending endpoint - replicates Deno serverless function
    
    Supports multiple email types:
    - test: Test email configuration
    - payment: Payment confirmation emails
    - newsletter: Newsletter welcome email
    - subscriber_notification: Admin-sent newsletters/updates
    - contact: Contact form submissions (default)
    
    Request body (JSON):
    {
        "type": "test|payment|newsletter|subscriber_notification|contact",
        "name": "Sender Name",
        "email": "recipient@example.com",
        "message": "Email message content",
        "subject": "Custom subject (optional)",
        "htmlContent": "Custom HTML content (optional)",
        "attachments": [{name, url/data, type, size}] (optional),
        "embeddedImages": [{cid, name, data, type}] (optional for CID images),
        "token": "Subscriber token (optional)",
        "includeHeaderFooter": true/false (optional),
        "paymentData": {...} (for payment type)
    }
    """
    # Handle OPTIONS for CORS
    if request.method == 'OPTIONS':
        return '', 200, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'content-type, authorization, x-client-info, apikey',
            'Access-Control-Allow-Methods': 'POST, OPTIONS'
        }
    
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No request body provided'}), 400
        
        # Extract parameters
        email_type = data.get('type', 'contact')
        name = data.get('name')
        email = data.get('email')
        message = data.get('message')
        subject = data.get('subject')
        html_content = data.get('htmlContent')
        attachments = data.get('attachments')  # New: array of attachments
        embedded_images = data.get('embeddedImages')  # New: CID embedded images
        token = data.get('token')
        include_header_footer = data.get('includeHeaderFooter', False)  # New: header/footer toggle
        # Custom header/footer as structured objects with user-friendly fields
        custom_header = data.get('customHeader')  # {backgroundColor, heading, tagline}
        custom_footer = data.get('customFooter')  # {footerText, linkText, linkUrl}
        is_test_mode = data.get('isTestMode', False)  # New: test mode to use secondary email
        payment_data = data.get('paymentData')
        payment_id = data.get('paymentId') or data.get('payment_id')
        try:
            payment_id = int(payment_id) if payment_id is not None else None
        except (TypeError, ValueError):
            payment_id = None
        
        print(f'Email request received: type={email_type}, email={email}, payment_id={payment_id}')
        
        # Email configs now come from the LOCAL Postgres (dgmts_static_db) — the same
        # copy the admin panel edits — instead of the old DGMTS Static Supabase.
        # load_email_configs() returns usable rows SECONDARY FIRST because the
        # primary row holds stale credentials that fail SMTP auth.
        try:
            email_configs = email_outbox_service.load_email_configs()
            use_graph = graph_mailer.is_enabled()
            if not email_configs and not use_graph:
                return jsonify({'error': 'Email configuration not found. Please configure email settings in the admin panel.'}), 500
            if not email_configs:
                # Microsoft Graph sends everything as the notifications mailbox: no email_config rows needed.
                email_configs = [{'type': 'graph', 'email_id': graph_mailer.sender_address(), 'from_email_name': Config.GRAPH_MAIL_SENDER_NAME}]

            primary_config = next(
                (c for c in email_configs if c.get('type') == 'primary'),
                email_configs[-1]
            )
            secondary_config = next(
                (c for c in email_configs if c.get('type') == 'secondary'),
                None
            )

            print(f'Primary config found: {primary_config.get("email_id") if primary_config else "None"}')
            print(f'Secondary config found: {secondary_config.get("email_id") if secondary_config else "None"}')

        except Exception as db_error:
            import traceback
            print(f'Database error: {db_error}')
            traceback.print_exc()
            return jsonify({'error': f'Failed to fetch email configuration from database: {str(db_error)}'}), 500
        
        # Helper function to get SMTP settings
        def get_smtp_settings(email_id):
            email_lower = email_id.lower()
            if '@gmail.com' in email_lower:
                return {'host': 'smtp.gmail.com', 'port': 587}
            elif any(domain in email_lower for domain in ['@outlook.com', '@hotmail.com', '@live.com', 'dullesgeotechnical.com']):
                return {'host': 'smtp.office365.com', 'port': 587}
            else:
                return {'host': 'smtp.office365.com', 'port': 587}
        
        # Use the secondary config by default (primary credentials are stale and
        # fail SMTP auth); primary remains available as fallback.
        active_config = email_configs[0]
        if graph_mailer.is_enabled():
            # Every email is sent as the notifications mailbox (the display name stays the configured one).
            active_config = {'type': 'graph', 'email_id': graph_mailer.sender_address(),
                             'from_email_name': active_config.get('from_email_name') or Config.GRAPH_MAIL_SENDER_NAME}
        from_email_name = (active_config.get('from_email_name') or 'DGMTS').strip()
        print(f"Using {active_config.get('type', '?')} config ({active_config['email_id']}) as active sender")
        
        # BCC and admin emails
        bcc_emails = ["iaziz@dullesgeotechnical.com", "info@dullesgeotechnical.com", "qhaider@dullesgeotechnical.com", "thamid@dullesgeotechnical.com"]
        # noreply.dullesgeotechnical@gmail.com bcc'd temporarily so delivery can be
        # tested/verified from the sending mailbox itself while dullesgeotechnical.com
        # mail (M365) is being quarantined.
        payment_cc_emails = ["accounting@dullesgeotechnical.com", "iaziz@dullesgeotechnical.com", "qhaider@dullesgeotechnical.com", "thamid@dullesgeotechnical.com", "mhussaini@dullesgeotechnical.com", "noreply.dullesgeotechnical@gmail.com"]
        
        # Function to send email with fallback
        def send_email_with_fallback(mail_options, config_to_use=None, _allow_fallback=True):
            if graph_mailer.is_enabled() and config_to_use is None:
                try:
                    graph_mailer.send_mail_options(mail_options, app='website')
                    return {'success': True, 'used_config': 'graph'}
                except Exception as graph_err:
                    if not graph_mailer.fallback_to_smtp():
                        raise
                    print(f"Graph send failed ({graph_err}); GRAPH_MAIL_FALLBACK_SMTP is on, trying SMTP")
                    config_to_use = next((c for c in email_outbox_service.load_email_configs()), None)
                    if config_to_use is None:
                        raise
            config = config_to_use or active_config
            smtp_settings = get_smtp_settings(config['email_id'])
            
            try:
                print(f"Attempting to send email using {config.get('type', 'primary')} config ({config['email_id']})...")
                
                # Check if we have embedded images - use 'related' for CID images
                has_embedded_images = 'embedded_images' in mail_options and mail_options['embedded_images']
                
                if has_embedded_images:
                    # Create multipart/related message for embedded images
                    msg = MIMEMultipart('related')
                    msg_alternative = MIMEMultipart('alternative')
                    msg.attach(msg_alternative)
                else:
                    msg = MIMEMultipart('alternative')
                    msg_alternative = msg
                
                msg['From'] = mail_options['from']
                msg['To'] = mail_options['to'] if isinstance(mail_options['to'], str) else ', '.join(mail_options['to'])
                msg['Subject'] = mail_options['subject']
                
                # Add BCC if present
                if 'bcc' in mail_options:
                    msg['Bcc'] = ', '.join(mail_options['bcc']) if isinstance(mail_options['bcc'], list) else mail_options['bcc']
                
                # Add Reply-To if present
                if 'reply_to' in mail_options:
                    msg['Reply-To'] = mail_options['reply_to']
                
                # Add text and HTML parts
                if 'text' in mail_options:
                    msg_alternative.attach(MIMEText(mail_options['text'], 'plain'))
                if 'html' in mail_options:
                    msg_alternative.attach(MIMEText(mail_options['html'], 'html'))
                
                # Add embedded images with CID
                if has_embedded_images:
                    import base64
                    for img in mail_options['embedded_images']:
                        try:
                            # Get base64 data (remove data URL prefix if present)
                            img_data = img.get('data', '')
                            if ',' in img_data:
                                img_data = img_data.split(',')[1]
                            
                            # Determine MIME type
                            img_type = img.get('type', 'image/png')
                            maintype, subtype = img_type.split('/')
                            
                            img_part = MIMEBase(maintype, subtype)
                            img_part.set_payload(base64.b64decode(img_data))
                            encoders.encode_base64(img_part)
                            img_part.add_header('Content-ID', f'<{img.get("cid")}>')
                            img_part.add_header('Content-Disposition', 'inline', filename=img.get('name', 'image.png'))
                            msg.attach(img_part)
                        except Exception as img_err:
                            print(f"Error adding embedded image: {img_err}")
                
                # Add attachments (supports multiple file types)
                if 'attachments' in mail_options and mail_options['attachments']:
                    import base64
                    for attachment in mail_options['attachments']:
                        try:
                            attachment_data = None
                            
                            # Get attachment data from URL or base64
                            if attachment.get('url'):
                                try:
                                    response = requests.get(attachment['url'], timeout=10)
                                    if response.status_code == 200:
                                        attachment_data = response.content
                                except Exception as url_err:
                                    print(f"Error fetching attachment URL: {url_err}")
                            elif attachment.get('data'):
                                # Base64 data
                                data_str = attachment['data']
                                if ',' in data_str:
                                    data_str = data_str.split(',')[1]
                                attachment_data = base64.b64decode(data_str)
                            
                            if attachment_data:
                                # Determine MIME type
                                mime_type = attachment.get('type', 'application/octet-stream')
                                if '/' in mime_type:
                                    maintype, subtype = mime_type.split('/', 1)
                                else:
                                    maintype, subtype = 'application', 'octet-stream'
                                
                                part = MIMEBase(maintype, subtype)
                                part.set_payload(attachment_data)
                                encoders.encode_base64(part)
                                part.add_header('Content-Disposition', 'attachment', filename=attachment.get('name', 'attachment'))
                                msg.attach(part)
                        except Exception as att_err:
                            print(f"Error adding attachment: {att_err}")
                
                # Connect and send
                server = smtplib.SMTP(smtp_settings['host'], smtp_settings['port'])
                server.starttls()
                server.login(config['email_id'].strip(), config['email_password'].strip())
                
                # Get all recipients
                recipients = []
                if isinstance(mail_options['to'], list):
                    recipients.extend(mail_options['to'])
                else:
                    recipients.append(mail_options['to'])
                if 'bcc' in mail_options:
                    if isinstance(mail_options['bcc'], list):
                        recipients.extend(mail_options['bcc'])
                    else:
                        recipients.append(mail_options['bcc'])
                
                server.sendmail(config['email_id'], recipients, msg.as_string())
                server.quit()
                
                print(f"Email sent successfully using {config.get('type', 'primary')} config")
                return {'success': True, 'used_config': config.get('type', 'primary')}
                
            except Exception as e:
                print(f"Email send failed using {config.get('type', '?')} config ({config['email_id']}): {e}")

                # Try the other config once (secondary <-> primary)
                other_config = next(
                    (c for c in email_configs if c is not config),
                    None
                )
                if _allow_fallback and other_config:
                    print(f"Retrying with {other_config.get('type', '?')} config ({other_config['email_id']})...")
                    return send_email_with_fallback(mail_options, other_config, _allow_fallback=False)
                raise
        
        # Build mail options based on type
        mail_options = {}
        
        if email_type == 'test':
            # Test email
            if not email:
                return jsonify({'error': 'Missing required field: email'}), 400
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': email,
                'subject': 'Test Email from DGMTS Email Configuration',
                'text': 'TEST EMAIL FROM DGMTS\n\nThis is a test email. If you received this, your email configuration is working correctly!',
                'html': '''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body { font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; }
        .header { background: linear-gradient(135deg, #4a90e2 0%, #357abd 100%); color: white; padding: 30px; text-align: center; }
        .content { padding: 30px; background: #f9f9f9; }
        .success-box { background: white; padding: 25px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #28a745; }
        .footer { background: #333; color: white; padding: 15px; text-align: center; font-size: 12px; }
    </style>
</head>
<body>
    <div class="header">
        <h1>✅ Test Email Successful!</h1>
        <p>DGMTS Email Configuration</p>
    </div>
    <div class="content">
        <div class="success-box">
            <h2 style="margin-top: 0; color: #28a745;">Email Configuration Working</h2>
            <p>If you received this email, your email configuration is working correctly!</p>
        </div>
        <p>Best regards,<br><strong>DGMTS Email System</strong></p>
    </div>
    <div class="footer">
        <p>This is an automated test email from the DGMTS email configuration system.</p>
    </div>
</body>
</html>
                '''
            }
            
        elif email_type == 'payment':
            # Payment emails - sends TWO separate emails:
            # 1. Payment Processed (to accounting team)
            # 2. Payment Confirmation (to customer)
            if not payment_data or not email:
                return jsonify({'error': 'Missing required fields for payment email: paymentData and email'}), 400
            
            customer_name = payment_data.get('customerName', 'Valued Customer')
            customer_email = payment_data.get('customerEmail', email)
            customer_address = payment_data.get('customerAddress', '')
            invoice_no = payment_data.get('invoiceNo', 'N/A')
            payment_note = payment_data.get('paymentNote', '')
            transaction_id = payment_data.get('transactionId', 'N/A')
            amount = float(payment_data.get('amount', 0))
            invoice_amount = float(payment_data.get('invoiceAmount', 0))
            service_charge = float(payment_data.get('serviceCharge', 0))
            payment_method = payment_data.get('paymentMethod', 'Credit Card')
            
            formatted_amount = f"${amount:,.2f}"
            formatted_invoice_amount = f"${invoice_amount:,.2f}"
            formatted_service_charge = f"${service_charge:,.2f}"
            payment_date = datetime.now().strftime('%B %d, %Y')
            
            # EMAIL 1: Payment Processed - sent to accounting team
            processed_mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': ['thamid@dullesgeotechnical.com', 'accounting@dullesgeotechnical.com'],
                # noreply.dullesgeotechnical@gmail.com bcc'd temporarily so delivery
                # can be tested/verified from the sending mailbox itself while the
                # dullesgeotechnical.com mail (M365) is being quarantined.
                'bcc': ['iaziz@dullesgeotechnical.com', 'qhaider@dullesgeotechnical.com', 'mhussaini@dullesgeotechnical.com', 'noreply.dullesgeotechnical@gmail.com'],
                'subject': f"💰 Payment Processed - Invoice #{invoice_no}",
                'text': f'''
PAYMENT PROCESSED

A payment has been received and processed successfully.

CUSTOMER INFORMATION:
- Customer Name: {customer_name}
- Customer Email: {customer_email}
{f"- Customer Address: {customer_address}" if customer_address else ""}

TRANSACTION DETAILS:
- Transaction ID: {transaction_id}
- Invoice Number: {invoice_no}
- Payment Method: {payment_method}
- Payment Date: {payment_date}

PAYMENT SUMMARY:
- Invoice Amount: {formatted_invoice_amount}
- Service Charge: {formatted_service_charge}
- Total Amount Paid: {formatted_amount}

{f"PAYMENT NOTE:\\n{payment_note}\\n" if payment_note else ""}

This is an internal notification. The customer has received a separate confirmation email.

DGMTS Payment System
                ''',
                'html': f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; }}
        .header {{ background: linear-gradient(135deg, #0056d2 0%, #007bff 100%); color: white; padding: 30px; text-align: center; }}
        .content {{ padding: 30px; background: #f9f9f9; }}
        .info-box {{ background: white; padding: 25px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #0056d2; }}
        .details-box {{ background: white; padding: 20px; border-radius: 8px; margin: 20px 0; }}
        .summary-box {{ background: #f8f9fa; padding: 20px; border-radius: 8px; margin: 20px 0; border: 2px solid #0056d2; }}
        .footer {{ background: #333; color: white; padding: 15px; text-align: center; font-size: 12px; }}
        .label {{ font-weight: bold; color: #0056d2; }}
        .amount {{ font-size: 1.2em; font-weight: bold; color: #0056d2; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>💰 Payment Processed</h1>
        <p>Internal Notification</p>
    </div>
    <div class="content">
        <p><strong>A payment has been received and processed successfully.</strong></p>
        <div class="info-box">
            <h3>Customer Information</h3>
            <p><span class="label">Customer Name:</span> {customer_name}</p>
            <p><span class="label">Customer Email:</span> {customer_email}</p>
            {f'<p><span class="label">Customer Address:</span> {customer_address}</p>' if customer_address else ''}
        </div>
        <div class="details-box">
            <h3>Transaction Details</h3>
            <p><span class="label">Transaction ID:</span> {transaction_id}</p>
            <p><span class="label">Invoice Number:</span> {invoice_no}</p>
            <p><span class="label">Payment Method:</span> {payment_method}</p>
            <p><span class="label">Payment Date:</span> {payment_date}</p>
        </div>
        <div class="summary-box">
            <h3 style="color: #0056d2; margin-top: 0;">Payment Summary</h3>
            <p><span class="label">Invoice Amount:</span> {formatted_invoice_amount}</p>
            <p><span class="label">Service Charge:</span> {formatted_service_charge}</p>
            <hr>
            <p><span class="label">Total Amount Paid:</span> <span class="amount">{formatted_amount}</span></p>
        </div>
        {f'<div class="info-box"><h3>Payment Note</h3><p>{payment_note}</p></div>' if payment_note else ''}
        <p style="margin-top: 20px; padding: 15px; background: #e7f3ff; border-radius: 5px; font-size: 14px;">
            <strong>Note:</strong> This is an internal notification. The customer has received a separate confirmation email.
        </p>
    </div>
    <div class="footer">
        <p>This is an automated internal notification from DGMTS Payment System.</p>
    </div>
</body>
</html>
                '''
            }
            
            # EMAIL 2: Payment Confirmation - sent to customer
            confirmation_mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': customer_email,
                'bcc': payment_cc_emails,
                'subject': f"✅ Payment Confirmation - Invoice #{invoice_no}",
                'text': f'''
PAYMENT CONFIRMATION

Dear {customer_name},

Thank you for your Payment. Your transaction has been processed successfully.

TRANSACTION DETAILS:
- Transaction ID: {transaction_id}
- Invoice Number: {invoice_no}
- Payment Method: {payment_method}
- Payment Date: {payment_date}

PAYMENT SUMMARY:
- Invoice Amount: {formatted_invoice_amount}
- Service Charge: {formatted_service_charge}
- Total Amount Paid: {formatted_amount}

{f"PAYMENT NOTE:\\n{payment_note}\\n" if payment_note else ""}

Best regards,
DGMTS Team
                ''',
                'html': f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; }}
        .header {{ background: linear-gradient(135deg, #28a745 0%, #20c997 100%); color: white; padding: 30px; text-align: center; }}
        .content {{ padding: 30px; background: #f9f9f9; }}
        .success-box {{ background: white; padding: 25px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #28a745; }}
        .details-box {{ background: white; padding: 20px; border-radius: 8px; margin: 20px 0; }}
        .summary-box {{ background: #f8f9fa; padding: 20px; border-radius: 8px; margin: 20px 0; border: 2px solid #28a745; }}
        .footer {{ background: #333; color: white; padding: 15px; text-align: center; font-size: 12px; }}
        .label {{ font-weight: bold; color: #2795d0; }}
        .amount {{ font-size: 1.2em; font-weight: bold; color: #28a745; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>✅ Payment Confirmation</h1>
        <p>Thank You for Your Payment</p>
    </div>
    <div class="content">
        <p>Dear <strong>{customer_name}</strong>,</p>
        <p>Thank you for your Payment. Your transaction has been processed successfully.</p>
        <div class="success-box">
            <h2 style="margin-top: 0; color: #28a745;">Payment Received</h2>
            <p>Your payment has been processed. Please keep this email for your records.</p>
        </div>
        <div class="details-box">
            <h3>Transaction Details</h3>
            <p><span class="label">Transaction ID:</span> {transaction_id}</p>
            <p><span class="label">Invoice Number:</span> {invoice_no}</p>
            <p><span class="label">Payment Method:</span> {payment_method}</p>
            <p><span class="label">Payment Date:</span> {payment_date}</p>
        </div>
        <div class="summary-box">
            <h3 style="color: #28a745; margin-top: 0;">Payment Summary</h3>
            <p><span class="label">Invoice Amount:</span> {formatted_invoice_amount}</p>
            <p><span class="label">Service Charge:</span> {formatted_service_charge}</p>
            <hr>
            <p><span class="label">Total Amount Paid:</span> <span class="amount">{formatted_amount}</span></p>
        </div>
        {f'<div class="success-box"><h3>Payment Note</h3><p>{payment_note}</p></div>' if payment_note else ''}
        <p>Best regards,<br><strong>DGMTS Team</strong></p>
    </div>
    <div class="footer">
        <p>This is an automated payment confirmation from DGMTS.</p>
    </div>
</body>
</html>
                '''
            }
            
            # TEST MODE: if testRecipient is set, BOTH emails go ONLY to that
            # address — no accounting/team recipients, no bcc. Used by
            # /api/test-payment-email so tests never reach real staff.
            test_recipient = data.get('testRecipient')
            if test_recipient:
                for opts in (processed_mail_options, confirmation_mail_options):
                    opts['to'] = test_recipient
                    opts.pop('bcc', None)
                    opts['subject'] = f"[TEST] {opts['subject']}"
                print(f"Payment test mode: all recipients overridden to {test_recipient}")

            # Durable delivery: persist both emails to the email_outbox table
            # BEFORE attempting to send. If the inline send fails (SMTP outage,
            # Gmail block, killed Gunicorn worker, ...), the scheduler retries
            # them every 2 minutes until they go out — payment emails are never lost.
            processed_outbox_id = None
            confirmation_outbox_id = None
            try:
                processed_outbox_id = email_outbox_service.enqueue(
                    'payment_processed', processed_mail_options, payment_id=payment_id)
                confirmation_outbox_id = email_outbox_service.enqueue(
                    'payment_confirmation', confirmation_mail_options, payment_id=payment_id)
            except Exception as enqueue_error:
                # Outbox unavailable — fall back to best-effort inline send below.
                print(f"Warning: could not enqueue payment emails to outbox: {enqueue_error}")

            processed_sent = email_outbox_service.send_outbox_email(
                processed_outbox_id, processed_mail_options, email_configs)
            confirmation_sent = email_outbox_service.send_outbox_email(
                confirmation_outbox_id, confirmation_mail_options, email_configs)

            queued_for_retry = [
                outbox_id for outbox_id, sent in (
                    (processed_outbox_id, processed_sent),
                    (confirmation_outbox_id, confirmation_sent),
                ) if outbox_id is not None and not sent
            ]

            if not processed_sent or not confirmation_sent:
                print(f"Payment email(s) not sent inline; queued for retry: {queued_for_retry}")

            # Emails are either sent or safely queued; only report failure if an
            # email could neither be sent nor queued.
            unrecoverable = (
                (not processed_sent and processed_outbox_id is None) or
                (not confirmation_sent and confirmation_outbox_id is None)
            )
            if unrecoverable:
                return jsonify({
                    'error': 'Failed to send payment emails and could not queue them for retry',
                    'success': False,
                    'details': {
                        'processedEmailSent': processed_sent,
                        'confirmationEmailSent': confirmation_sent
                    }
                }), 500, {
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Headers': 'content-type, authorization, x-client-info, apikey',
                    'Access-Control-Allow-Methods': 'POST, OPTIONS'
                }

            return jsonify({
                'message': 'Payment emails sent successfully'
                           if (processed_sent and confirmation_sent)
                           else 'Payment emails queued; delivery will be retried automatically',
                'success': True,
                'details': {
                    'processedEmailSent': processed_sent,
                    'confirmationEmailSent': confirmation_sent,
                    'queuedForRetry': queued_for_retry
                }
            }), 200, {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Headers': 'content-type, authorization, x-client-info, apikey',
                'Access-Control-Allow-Methods': 'POST, OPTIONS'
            }
            
        elif email_type == 'newsletter':
            # Newsletter subscription welcome email
            if not email:
                return jsonify({'error': 'Missing required field: email'}), 400
            
            subscriber_name = name or email.split('@')[0]
            subscriber_token = token
            
            if not subscriber_token:
                subscriber_row = static_db.query_one(
                    'SELECT token FROM subscribers WHERE email = %s', (email,))
                if subscriber_row:
                    subscriber_token = subscriber_row.get('token')
            
            unsubscribe_url = f"https://dullesgeotechnical.com/unsubscribe?token={subscriber_token}" if subscriber_token else f"https://dullesgeotechnical.com/unsubscribe?email={email}"
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': email,
                'bcc': bcc_emails,
                'subject': '🎉 Welcome to DGMTS Newsletter!',
                'text': f'''
WELCOME TO DGMTS NEWSLETTER

Dear {subscriber_name},

Thank you for subscribing to the DGMTS newsletter! We're excited to have you join our community.

Best regards,
The DGMTS Team

---
You can unsubscribe at any time by visiting: {unsubscribe_url}
                ''',
                'html': f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; }}
        .header {{ background: linear-gradient(135deg, #2795d0 0%, #28a745 100%); color: white; padding: 30px; text-align: center; }}
        .content {{ padding: 30px; background: #f9f9f9; }}
        .welcome-box {{ background: white; padding: 25px; border-radius: 8px; margin: 20px 0; }}
        .footer {{ background: #333; color: white; padding: 15px; text-align: center; font-size: 12px; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>🎉 Welcome to DGMTS Newsletter!</h1>
        <p>Thank You for Subscribing</p>
    </div>
    <div class="content">
        <p>Dear <strong>{subscriber_name}</strong>,</p>
        <p>Thank you for subscribing to the DGMTS newsletter!</p>
        <p>Best regards,<br><strong>The DGMTS Team</strong></p>
    </div>
    <div class="footer">
        <p>This email was sent to {email} because you subscribed to our newsletter.</p>
        <p><a href="{unsubscribe_url}" style="color: #4a90e2;">Unsubscribe</a></p>
    </div>
</body>
</html>
                '''
            }
            
        elif email_type == 'subscriber_notification':
            # Admin-sent newsletter/update
            if not email or not message:
                return jsonify({'error': 'Missing required fields: email and message'}), 400
            
            subscriber_name = name or email.split('@')[0]
            email_subject = subject or '📢 Important Update from DGMTS'
            subscriber_token = token
            
            if not subscriber_token:
                subscriber_row = static_db.query_one(
                    'SELECT token FROM subscribers WHERE email = %s', (email,))
                if subscriber_row:
                    subscriber_token = subscriber_row.get('token')
            
            unsubscribe_url = f"https://dullesgeotechnical.com/unsubscribe?token={subscriber_token}" if subscriber_token else f"https://dullesgeotechnical.com/unsubscribe?email={email}"
            
            # Check if complete HTML document
            is_complete_html = html_content and (html_content.strip().lower().startswith('<!doctype') or html_content.strip().lower().startswith('<html'))
            
            # Determine if we should use header/footer template
            use_template = include_header_footer and not is_complete_html
            
            if is_complete_html:
                # Inject unsubscribe footer
                unsubscribe_footer = f'''
<div style="text-align: center; padding: 20px; margin-top: 20px; border-top: 1px solid #ddd; font-size: 12px; color: #666;">
    <p>This email was sent to {email} because you are subscribed to our newsletter.</p>
    <p><a href="{unsubscribe_url}" style="color: #4a90e2;">Unsubscribe</a></p>
</div>
                '''
                if '</body>' in html_content.lower():
                    html_body = html_content.replace('</body>', unsubscribe_footer + '</body>')
                else:
                    html_body = html_content + unsubscribe_footer
            elif use_template:
                # Use DGMTS template wrapper with header and footer
                # Extract custom header fields (if provided)
                header_bg_color = '#4a90e2'  # Default blue
                header_heading = '📰 DGMTS Newsletter'
                header_tagline = ''
                
                if custom_header and isinstance(custom_header, dict):
                    if custom_header.get('backgroundColor'):
                        header_bg_color = custom_header['backgroundColor']
                    if custom_header.get('heading'):
                        header_heading = custom_header['heading']
                    if custom_header.get('tagline'):
                        header_tagline = custom_header['tagline']
                
                # Build header HTML
                tagline_html = f'<p style="margin: 10px 0 0 0; font-size: 14px; opacity: 0.9;">{header_tagline}</p>' if header_tagline else ''
                header_html = f'''
    <div style="background: {header_bg_color}; color: white; padding: 40px 30px; text-align: center;">
        <h1 style="margin: 0; font-size: 24px;">{header_heading}</h1>
        {tagline_html}
    </div>'''
                
                # Extract custom footer fields (if provided)
                footer_text = ''
                footer_link_text = ''
                footer_link_url = ''
                
                if custom_footer and isinstance(custom_footer, dict):
                    footer_text = custom_footer.get('footerText', '')
                    footer_link_text = custom_footer.get('linkText', '')
                    footer_link_url = custom_footer.get('linkUrl', '')
                
                # Build footer HTML
                footer_text_html = f'<p style="margin: 0 0 10px 0;">{footer_text}</p>' if footer_text else ''
                footer_link_html = f'<p style="margin: 0 0 10px 0;"><a href="{footer_link_url}" style="color: #4a90e2;">{footer_link_text}</a></p>' if footer_link_text and footer_link_url else ''
                
                # If no custom footer content, use default message
                if not footer_text and not footer_link_text:
                    footer_content_html = f'<p style="margin: 0 0 10px 0;">This email was sent to {email} because you are subscribed to our newsletter.</p>'
                else:
                    footer_content_html = footer_text_html + footer_link_html
                
                footer_html = f'''
    <div style="background: #2c3e50; color: white; padding: 25px; text-align: center; font-size: 12px;">
        {footer_content_html}
        <p style="margin: 10px 0 0 0;"><a href="{unsubscribe_url}" style="color: #4a90e2;">Unsubscribe</a></p>
    </div>'''
                
                html_body = f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; }}
        img {{ max-width: 100%; height: auto; }}
    </style>
</head>
<body>
{header_html}
    <div style="padding: 40px 30px; background: #ffffff;">
        <p>Dear <strong>{subscriber_name}</strong>,</p>
        <div>{html_content or message.replace(chr(10), '<br>')}</div>
        <p>Best regards,<br><strong>The DGMTS Team</strong></p>
    </div>
{footer_html}
</body>
</html>
                '''
            else:
                # No template - send content as-is with just unsubscribe footer
                content_html = html_content or message.replace(chr(10), '<br>')
                unsubscribe_footer = f'''
<div style="text-align: center; padding: 20px; margin-top: 20px; border-top: 1px solid #ddd; font-size: 12px; color: #666;">
    <p>This email was sent to {email} because you are subscribed to our newsletter.</p>
    <p><a href="{unsubscribe_url}" style="color: #4a90e2;">Unsubscribe</a></p>
</div>
                '''
                html_body = f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px; }}
        img {{ max-width: 100%; height: auto; }}
    </style>
</head>
<body>
    {content_html}
    {unsubscribe_footer}
</body>
</html>
                '''
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': email,
                'subject': email_subject,
                'text': f'{email_subject}\n\n{message}\n\nBest regards,\nThe DGMTS Team',
                'html': html_body
            }
            
            # Add embedded images for CID references
            if embedded_images and isinstance(embedded_images, list) and len(embedded_images) > 0:
                mail_options['embedded_images'] = embedded_images
            
            # Add attachments (supports multiple file types)
            if attachments and isinstance(attachments, list) and len(attachments) > 0:
                mail_options['attachments'] = attachments
        
        elif email_type == 'payment_portal_approval':
            # Payment Portal Approval Email - send login credentials to approved user
            applicant_email = data.get('applicantEmail')
            applicant_name = data.get('applicantName')
            user_id = data.get('userId')
            password = data.get('password')
            
            if not all([applicant_email, applicant_name, user_id, password]):
                return jsonify({'error': 'Missing required fields for payment_portal_approval: applicantEmail, applicantName, userId, password'}), 400
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': applicant_email,
                'subject': 'Payment Registration Approval',
                'text': f'''
Hello,

Thank you for registering with us.

Your registration has been completed successfully. Please find your login details below:

User ID: {user_id}
Password: {password}

You can now login at: https://dgmts-static.vercel.app/payment-login

If you have any questions or need assistance, please feel free to contact us.

Thank you,
Best Regards
DGMTS Team
                ''',
                'html': f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ 
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; 
            line-height: 1.6; 
            color: #333; 
            max-width: 600px; 
            margin: 0 auto; 
            background-color: #f4f4f4;
        }}
        .email-container {{
            background-color: #ffffff;
            margin: 20px;
            border-radius: 8px;
            overflow: hidden;
            box-shadow: 0 2px 8px rgba(0,0,0,0.1);
        }}
        .header {{ 
            background: linear-gradient(135deg, #28a745 0%, #218838 100%);
            color: white; 
            padding: 30px 20px; 
            text-align: center; 
        }}
        .header h1 {{
            margin: 0;
            font-size: 24px;
            font-weight: 600;
        }}
        .content {{ 
            padding: 30px 20px; 
        }}
        .credentials-box {{ 
            background: #e7f9ef; 
            padding: 20px; 
            border-radius: 8px; 
            margin: 20px 0; 
            border-left: 4px solid #28a745; 
        }}
        .credentials-box h2 {{
            color: #28a745;
            font-size: 18px;
            margin: 0 0 15px 0;
        }}
        .credential-row {{
            display: flex;
            padding: 8px 0;
            border-bottom: 1px solid #c3e6cb;
        }}
        .credential-row:last-child {{
            border-bottom: none;
        }}
        .label {{ 
            font-weight: 600; 
            color: #155724; 
            min-width: 100px;
        }}
        .value {{
            color: #155724;
            font-family: 'Courier New', monospace;
            background: #d4edda;
            padding: 4px 8px;
            border-radius: 4px;
        }}
        .login-button {{
            display: inline-block;
            padding: 14px 30px;
            background: #28a745;
            color: white;
            text-decoration: none;
            border-radius: 6px;
            font-weight: 600;
            margin: 20px 0;
        }}
        .footer {{ 
            background: #f8f9fa; 
            color: #6c757d; 
            padding: 20px; 
            text-align: center; 
            font-size: 12px;
            border-top: 1px solid #e0e0e0;
        }}
    </style>
</head>
<body>
    <div class="email-container">
        <div class="header">
            <h1>✓ Registration Approved!</h1>
        </div>
        
        <div class="content">
            <p>Hello <strong>{applicant_name}</strong>,</p>
            
            <p>Thank you for registering with us.</p>
            
            <p>Your registration has been completed successfully. Please find your login details below:</p>
            
            <div class="credentials-box">
                <h2>🔐 Your Login Credentials</h2>
                <div class="credential-row">
                    <span class="label">User ID:</span>
                    <span class="value">{user_id}</span>
                </div>
                <div class="credential-row">
                    <span class="label">Password:</span>
                    <span class="value">{password}</span>
                </div>
            </div>
            
            <div style="text-align: center;">
                <a href="https://dgmts-static.vercel.app/payment-login" class="login-button">
                    Login Now
                </a>
            </div>
            
            <p style="margin-top: 20px;">If you have any questions or need assistance, please feel free to contact us.</p>
            
            <p>Thank you,<br>
            <strong>Best Regards</strong><br>
            DGMTS Team</p>
        </div>
        
        <div class="footer">
            <p><strong>DGMTS Payment Portal System</strong></p>
            <p>This is an automated message. Please do not reply to this email.</p>
        </div>
    </div>
</body>
</html>
                '''
            }
        
        elif email_type == 'payment_portal_denial':
            # Payment Portal Denial Email - notify user of denial with reason
            applicant_email = data.get('applicantEmail')
            applicant_name = data.get('applicantName')
            reason = data.get('reason')
            
            if not all([applicant_email, applicant_name, reason]):
                return jsonify({'error': 'Missing required fields for payment_portal_denial: applicantEmail, applicantName, reason'}), 400
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': applicant_email,
                'subject': 'Payment Registration Request – Denied',
                'text': f'''
Hello,

Thank you for submitting your request to register for payment access.

After careful review, we regret to inform you that your registration request has been denied at this time.

Reason: {reason}

You may reapply once the above requirements are fulfilled. If you have any questions or need clarification, please feel free to contact us.

We appreciate your understanding and look forward to assisting you in the future.

Thanks & Regards
DGMTS Team
                ''',
                'html': f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ 
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; 
            line-height: 1.6; 
            color: #333; 
            max-width: 600px; 
            margin: 0 auto; 
            background-color: #f4f4f4;
        }}
        .email-container {{
            background-color: #ffffff;
            margin: 20px;
            border-radius: 8px;
            overflow: hidden;
            box-shadow: 0 2px 8px rgba(0,0,0,0.1);
        }}
        .header {{ 
            background: linear-gradient(135deg, #dc3545 0%, #c82333 100%);
            color: white; 
            padding: 30px 20px; 
            text-align: center; 
        }}
        .header h1 {{
            margin: 0;
            font-size: 24px;
            font-weight: 600;
        }}
        .content {{ 
            padding: 30px 20px; 
        }}
        .reason-box {{ 
            background: #fff3cd; 
            padding: 20px; 
            border-radius: 8px; 
            margin: 20px 0; 
            border-left: 4px solid #ffc107; 
        }}
        .reason-box h2 {{
            color: #856404;
            font-size: 18px;
            margin: 0 0 10px 0;
        }}
        .reason-box p {{
            color: #856404;
            margin: 0;
            font-size: 14px;
        }}
        .info-box {{
            background: #e7f3ff;
            border-left: 4px solid #2196f3;
            padding: 15px;
            margin: 20px 0;
            border-radius: 4px;
        }}
        .footer {{ 
            background: #f8f9fa; 
            color: #6c757d; 
            padding: 20px; 
            text-align: center; 
            font-size: 12px;
            border-top: 1px solid #e0e0e0;
        }}
    </style>
</head>
<body>
    <div class="email-container">
        <div class="header">
            <h1>Registration Request Update</h1>
        </div>
        
        <div class="content">
            <p>Hello <strong>{applicant_name}</strong>,</p>
            
            <p>Thank you for submitting your request to register for payment access.</p>
            
            <p>After careful review, we regret to inform you that your registration request has been denied at this time.</p>
            
            <div class="reason-box">
                <h2>📋 Reason for Denial</h2>
                <p>{reason}</p>
            </div>
            
            <div class="info-box">
                <p><strong>What's Next?</strong></p>
                <p>You may reapply once the above requirements are fulfilled. If you have any questions or need clarification, please feel free to contact us.</p>
            </div>
            
            <p>We appreciate your understanding and look forward to assisting you in the future.</p>
            
            <p>Thanks & Regards,<br>
            <strong>DGMTS Team</strong></p>
        </div>
        
        <div class="footer">
            <p><strong>DGMTS Payment Portal System</strong></p>
            <p>This is an automated message. Please do not reply to this email.</p>
        </div>
    </div>
</body>
</html>
                '''
            }
        
        elif email_type == 'payment_portal_registration':
            # Payment Portal Registration Email - sent to DGMTS contact person for approval
            applicant_name = data.get('applicantName')
            applicant_email = data.get('applicantEmail')
            applicant_phone = data.get('applicantPhone')
            applicant_company_name = data.get('applicantCompanyName')  # optional, can be null
            contact_person_email = data.get('contactPersonEmail')
            contact_person_name = data.get('contactPersonName')
            user_id = data.get('userId')
            site_url = data.get('siteUrl')
            
            if not all([applicant_name, applicant_email, applicant_phone, contact_person_email, contact_person_name, user_id, site_url]):
                return jsonify({'error': 'Missing required fields for payment_portal_registration: applicantName, applicantEmail, applicantPhone, contactPersonEmail, contactPersonName, userId, siteUrl'}), 400
            
            # Build approval/denial URLs
            approve_url = f"{site_url}/payment-portal-approval?action=approve&userId={user_id}"
            deny_url = f"{site_url}/payment-portal-approval?action=deny&userId={user_id}"
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': contact_person_email,
                'subject': 'New User Payment Portal Registration Request',
                'text': f'''
NEW USER PAYMENT PORTAL REGISTRATION REQUEST
============================================

Hello {contact_person_name},

A new user has submitted a request to register for the payment portal.

APPLICANT DETAILS:
------------------
Name: {applicant_name}
{f"Company: {applicant_company_name}" + chr(10) if applicant_company_name else ""}Email: {applicant_email}
Phone: {applicant_phone}

Please review this request and take action:

APPROVE: {approve_url}
DENY: {deny_url}

If you need any additional information, you may contact the applicant directly at {applicant_email}.

---
This is an automated message from the DGMTS Payment Portal System.
                ''',
                'html': f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ 
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; 
            line-height: 1.6; 
            color: #333; 
            max-width: 600px; 
            margin: 0 auto; 
            background-color: #f4f4f4;
        }}
        .email-container {{
            background-color: #ffffff;
            margin: 20px;
            border-radius: 8px;
            overflow: hidden;
            box-shadow: 0 2px 8px rgba(0,0,0,0.1);
        }}
        .header {{ 
            background: linear-gradient(135deg, #4a90e2 0%, #1e7bb5 100%);
            color: white; 
            padding: 30px 20px; 
            text-align: center; 
        }}
        .header h1 {{
            margin: 0;
            font-size: 24px;
            font-weight: 600;
        }}
        .header p {{
            margin: 5px 0 0 0;
            opacity: 0.9;
            font-size: 14px;
        }}
        .content {{ 
            padding: 30px 20px; 
        }}
        .greeting {{
            font-size: 16px;
            margin-bottom: 20px;
            color: #333;
        }}
        .applicant-details {{ 
            background: #f8f9fa; 
            padding: 20px; 
            border-radius: 8px; 
            margin: 20px 0; 
            border-left: 4px solid #4a90e2; 
        }}
        .applicant-details h2 {{
            color: #4a90e2;
            font-size: 18px;
            margin: 0 0 15px 0;
            font-weight: 600;
        }}
        .detail-row {{
            display: flex;
            padding: 8px 0;
            border-bottom: 1px solid #e0e0e0;
        }}
        .detail-row:last-child {{
            border-bottom: none;
        }}
        .label {{ 
            font-weight: 600; 
            color: #555; 
            min-width: 100px;
            font-size: 14px;
        }}
        .value {{
            color: #333;
            font-size: 14px;
            word-break: break-word;
        }}
        .action-section {{
            background: #fff3cd;
            border: 2px solid #ffc107;
            border-radius: 8px;
            padding: 20px;
            margin: 25px 0;
            text-align: center;
        }}
        .action-section p {{
            margin: 0 0 20px 0;
            font-size: 15px;
            font-weight: 600;
            color: #856404;
        }}
        .button-container {{
            display: flex;
            gap: 15px;
            justify-content: center;
            flex-wrap: wrap;
        }}
        .btn {{
            display: inline-block;
            padding: 14px 30px;
            text-decoration: none;
            border-radius: 6px;
            font-weight: 600;
            font-size: 15px;
            text-align: center;
            transition: all 0.3s ease;
        }}
        .btn-approve {{
            background-color: #28a745;
            color: white;
        }}
        .btn-approve:hover {{
            background-color: #218838;
        }}
        .btn-deny {{
            background-color: #dc3545;
            color: white;
        }}
        .btn-deny:hover {{
            background-color: #c82333;
        }}
        .note {{
            background: #e7f3ff;
            border-left: 4px solid #2196f3;
            padding: 15px;
            margin: 20px 0;
            border-radius: 4px;
            font-size: 14px;
            color: #0d47a1;
        }}
        .footer {{ 
            background: #f8f9fa; 
            color: #6c757d; 
            padding: 20px; 
            text-align: center; 
            font-size: 12px;
            border-top: 1px solid #e0e0e0;
        }}
        .footer p {{
            margin: 5px 0;
        }}
        
        /* Responsive */
        @media only screen and (max-width: 600px) {{
            .email-container {{
                margin: 0;
                border-radius: 0;
            }}
            .content {{
                padding: 20px 15px;
            }}
            .button-container {{
                flex-direction: column;
            }}
            .btn {{
                width: 100%;
            }}
            .detail-row {{
                flex-direction: column;
            }}
            .label {{
                margin-bottom: 4px;
            }}
        }}
    </style>
</head>
<body>
    <div class="email-container">
        <div class="header">
            <h1>🔔 New Payment Portal Registration</h1>
            <p>Action Required</p>
        </div>
        
        <div class="content">
            <div class="greeting">
                Hello <strong>{contact_person_name}</strong>,
            </div>
            
            <p>A new user has submitted a request to register for the payment portal.</p>
            
            <div class="applicant-details">
                <h2>👤 Applicant Details</h2>
                <div class="detail-row">
                    <span class="label">Name:</span>
                    <span class="value">{applicant_name}</span>
                </div>
                {f'<div class="detail-row"><span class="label">Company:</span><span class="value">{applicant_company_name}</span></div>' if applicant_company_name else ''}
                <div class="detail-row">
                    <span class="label">Email:</span>
                    <span class="value"><a href="mailto:{applicant_email}" style="color: #4a90e2; text-decoration: none;">{applicant_email}</a></span>
                </div>
                <div class="detail-row">
                    <span class="label">Phone:</span>
                    <span class="value"><a href="tel:{applicant_phone}" style="color: #4a90e2; text-decoration: none;">{applicant_phone}</a></span>
                </div>
            </div>
            
            <div class="action-section">
                <p>⚡ Please review the request and take action:</p>
                <div class="button-container">
                    <a href="{approve_url}" class="btn btn-approve">
                        ✓ Approve Access
                    </a>
                    <a href="{deny_url}" class="btn btn-deny">
                        ✗ Deny Access
                    </a>
                </div>
            </div>
            
            <div class="note">
                <strong>📞 Need More Information?</strong><br>
                You may contact the applicant directly at <a href="mailto:{applicant_email}" style="color: #0d47a1;">{applicant_email}</a> or <a href="tel:{applicant_phone}" style="color: #0d47a1;">{applicant_phone}</a>.
            </div>
        </div>
        
        <div class="footer">
            <p><strong>DGMTS Payment Portal System</strong></p>
            <p>This is an automated message. Please do not reply to this email.</p>
            <p>If you have questions, contact your system administrator.</p>
        </div>
    </div>
</body>
</html>
                '''
            }
        
        elif email_type == 'payment_portal_password_reset_request':
            # Password Reset Request Email - notify contact person
            applicant_name = data.get('applicantName')
            applicant_email = data.get('applicantEmail')
            contact_person_email = data.get('contactPersonEmail')
            contact_person_name = data.get('contactPersonName')
            site_url = data.get('siteUrl', 'https://dullesgeotechnical.com')
            user_id = data.get('userId')
            
            if not all([applicant_name, applicant_email, contact_person_email, contact_person_name, user_id]):
                return jsonify({'error': 'Missing required fields for payment_portal_password_reset_request: applicantName, applicantEmail, contactPersonEmail, contactPersonName, userId'}), 400
            
            reset_url = f"{site_url}/password-reset-by-contact?userId={user_id}"
            current_year = datetime.now().year
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': contact_person_email,
                'subject': '🔑 Password Reset Request - Payment Portal',
                'text': f'''PASSWORD RESET REQUEST - PAYMENT PORTAL
========================================

Hello {contact_person_name},

A user has requested a password reset for their payment portal account.

USER INFORMATION:
Name: {applicant_name}
Email: {applicant_email}

ACTION REQUIRED:
Click the link below to reset this user's password:

{reset_url}

You will be able to:
- View the current password
- Generate a new secure password
- The new password will be automatically emailed to the user

If you did not expect this request or have questions, please contact your administrator.

Best regards,
DGMTS Payment Portal System

---
This is an automated notification from the DGMTS Payment Portal system.
© {current_year} DGMTS. All rights reserved.
                ''',
                'html': f'''<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ 
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; 
            line-height: 1.6; 
            color: #333; 
            max-width: 600px; 
            margin: 0 auto; 
            background-color: #f4f4f4; 
        }}
        .email-container {{ 
            background: white; 
            margin: 20px auto; 
            box-shadow: 0 2px 8px rgba(0,0,0,0.1); 
        }}
        .header {{ 
            background: linear-gradient(135deg, #dc3545 0%, #c82333 100%); 
            color: white; 
            padding: 40px 30px; 
            text-align: center; 
        }}
        .header h1 {{ 
            margin: 0; 
            font-size: 28px; 
            font-weight: 600; 
        }}
        .header p {{ 
            margin: 10px 0 0 0; 
            font-size: 16px; 
            opacity: 0.9; 
        }}
        .content {{ 
            padding: 40px 30px; 
            background: #ffffff; 
        }}
        .info-box {{
            background: #f8f9fa;
            border-left: 4px solid #dc3545;
            padding: 20px;
            margin: 20px 0;
            border-radius: 4px;
        }}
        .info-box h3 {{
            margin-top: 0;
            color: #dc3545;
        }}
        .info-item {{
            margin: 10px 0;
        }}
        .label {{
            font-weight: 600;
            color: #666;
        }}
        .value {{
            color: #333;
        }}
        .action-button {{
            display: inline-block;
            padding: 16px 32px;
            background: #4a90e2;
            color: white;
            text-decoration: none;
            border-radius: 8px;
            font-weight: 600;
            font-size: 16px;
            margin: 20px 0;
        }}
        .action-button:hover {{
            background: #357abd;
        }}
        .instructions {{
            background: #fff3cd;
            border: 1px solid #ffc107;
            padding: 15px;
            border-radius: 4px;
            margin: 20px 0;
        }}
        .footer {{ 
            background: #2c3e50; 
            color: white; 
            padding: 25px; 
            text-align: center; 
            font-size: 12px; 
            line-height: 1.8; 
        }}
        @media only screen and (max-width: 600px) {{
            .content {{ padding: 20px; }}
            .header {{ padding: 30px 20px; }}
            .header h1 {{ font-size: 24px; }}
        }}
    </style>
</head>
<body>
    <div class="email-container">
        <div class="header">
            <h1>🔑 Password Reset Request</h1>
            <p>Payment Portal Access</p>
        </div>
        
        <div class="content">
            <p>Hello <strong>{contact_person_name}</strong>,</p>
            
            <p>A user has requested a password reset for their payment portal account.</p>
            
            <div class="info-box">
                <h3>👤 User Information</h3>
                <div class="info-item">
                    <span class="label">Name:</span> 
                    <span class="value">{applicant_name}</span>
                </div>
                <div class="info-item">
                    <span class="label">Email:</span> 
                    <span class="value">{applicant_email}</span>
                </div>
            </div>
            
            <div class="instructions">
                <strong>⚠️ Action Required:</strong>
                <p style="margin: 10px 0 0 0;">
                    Click the button below to reset this user's password. You will be able to:
                </p>
                <ul style="margin: 10px 0 0 20px;">
                    <li>View the current password</li>
                    <li>Generate a new secure password</li>
                    <li>The new password will be automatically emailed to the user</li>
                </ul>
            </div>
            
            <div style="text-align: center;">
                <a href="{reset_url}" class="action-button">
                    🔐 Reset User Password
                </a>
            </div>
            
            <p style="margin-top: 30px; font-size: 14px; color: #666;">
                If you did not expect this request or have questions, please contact your administrator.
            </p>
            
            <p style="margin-top: 30px;">Best regards,<br><strong>DGMTS Payment Portal System</strong></p>
        </div>
        
        <div class="footer">
            <p>This is an automated notification from the DGMTS Payment Portal system.</p>
            <p style="margin-top: 10px; opacity: 0.8;">© {current_year} DGMTS. All rights reserved.</p>
        </div>
    </div>
</body>
</html>
                '''
            }
        
        elif email_type == 'payment_portal_password_updated':
            # Password Updated Email - notify user that password has been reset
            applicant_email = data.get('applicantEmail')
            applicant_name = data.get('applicantName')
            new_password = data.get('newPassword')
            login_url = data.get('loginUrl', 'https://dullesgeotechnical.com/payment-portal-login')
            
            if not all([applicant_email, applicant_name, new_password]):
                return jsonify({'error': 'Missing required fields for payment_portal_password_updated: applicantEmail, applicantName, newPassword'}), 400
            
            current_year = datetime.now().year
            
            mail_options = {
                'from': f"{from_email_name} <{active_config['email_id']}>",
                'to': applicant_email,
                'subject': '✅ Your Payment Portal Password Has Been Reset',
                'text': f'''PASSWORD RESET SUCCESSFUL - PAYMENT PORTAL
===========================================

Hello {applicant_name},

Your payment portal password has been successfully reset as per your request.

YOUR NEW PASSWORD:
{new_password}

Please copy this password and keep it in a safe place.

Login to Payment Portal:
{login_url}

SECURITY RECOMMENDATIONS:
- Change this password after your first login
- Use a strong, unique password
- Never share your password with anyone
- Contact us immediately if you notice any suspicious activity

If you did not request this password reset, please contact your DGMTS contact person immediately.

Best regards,
The DGMTS Team

---
This is an automated notification from the DGMTS Payment Portal system.
© {current_year} DGMTS. All rights reserved.
                ''',
                'html': f'''<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ 
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; 
            line-height: 1.6; 
            color: #333; 
            max-width: 600px; 
            margin: 0 auto; 
            background-color: #f4f4f4; 
        }}
        .email-container {{ 
            background: white; 
            margin: 20px auto; 
            box-shadow: 0 2px 8px rgba(0,0,0,0.1); 
        }}
        .header {{ 
            background: linear-gradient(135deg, #28a745 0%, #218838 100%); 
            color: white; 
            padding: 40px 30px; 
            text-align: center; 
        }}
        .header h1 {{ 
            margin: 0; 
            font-size: 28px; 
            font-weight: 600; 
        }}
        .header p {{ 
            margin: 10px 0 0 0; 
            font-size: 16px; 
            opacity: 0.9; 
        }}
        .content {{ 
            padding: 40px 30px; 
            background: #ffffff; 
        }}
        .password-box {{
            background: #d4edda;
            border: 2px solid #28a745;
            padding: 20px;
            margin: 20px 0;
            border-radius: 8px;
            text-align: center;
        }}
        .password-box h3 {{
            margin-top: 0;
            color: #155724;
        }}
        .password-value {{
            font-family: 'Courier New', monospace;
            font-size: 24px;
            font-weight: 700;
            color: #155724;
            letter-spacing: 2px;
            padding: 15px;
            background: white;
            border-radius: 6px;
            margin: 10px 0;
        }}
        .action-button {{
            display: inline-block;
            padding: 16px 32px;
            background: #4a90e2;
            color: white;
            text-decoration: none;
            border-radius: 8px;
            font-weight: 600;
            font-size: 16px;
            margin: 20px 0;
        }}
        .action-button:hover {{
            background: #357abd;
        }}
        .security-note {{
            background: #fff3cd;
            border: 1px solid #ffc107;
            padding: 15px;
            border-radius: 4px;
            margin: 20px 0;
        }}
        .footer {{ 
            background: #2c3e50; 
            color: white; 
            padding: 25px; 
            text-align: center; 
            font-size: 12px; 
            line-height: 1.8; 
        }}
        @media only screen and (max-width: 600px) {{
            .content {{ padding: 20px; }}
            .header {{ padding: 30px 20px; }}
            .header h1 {{ font-size: 24px; }}
            .password-value {{ font-size: 18px; }}
        }}
    </style>
</head>
<body>
    <div class="email-container">
        <div class="header">
            <h1>✅ Password Reset Successful</h1>
            <p>Payment Portal Access</p>
        </div>
        
        <div class="content">
            <p>Hello <strong>{applicant_name}</strong>,</p>
            
            <p>Your payment portal password has been successfully reset as per your request.</p>
            
            <div class="password-box">
                <h3>🔑 Your New Password</h3>
                <div class="password-value">{new_password}</div>
                <p style="margin: 0; font-size: 13px; color: #155724;">
                    Please copy this password and keep it in a safe place.
                </p>
            </div>
            
            <div style="text-align: center;">
                <a href="{login_url}" class="action-button">
                    🔐 Login to Payment Portal
                </a>
            </div>
            
            <div class="security-note">
                <strong>🔒 Security Recommendations:</strong>
                <ul style="margin: 10px 0 0 20px;">
                    <li>Change this password after your first login</li>
                    <li>Use a strong, unique password</li>
                    <li>Never share your password with anyone</li>
                    <li>Contact us immediately if you notice any suspicious activity</li>
                </ul>
            </div>
            
            <p style="margin-top: 30px; font-size: 14px; color: #666;">
                If you did not request this password reset, please contact your DGMTS contact person immediately.
            </p>
            
            <p style="margin-top: 30px;">Best regards,<br><strong>The DGMTS Team</strong></p>
        </div>
        
        <div class="footer">
            <p>This is an automated notification from the DGMTS Payment Portal system.</p>
            <p style="margin-top: 10px; opacity: 0.8;">© {current_year} DGMTS. All rights reserved.</p>
        </div>
    </div>
</body>
</html>
                '''
            }
        
        else:
            # Contact form (default)
            if not name or not email or not message:
                return jsonify({'error': 'Missing required fields: name, email, message'}), 400
            
            mail_options = {
                'from': f"{from_email_name} Contact Form <{active_config['email_id']}>",
                'to': 'info@dullesgeotechnical.com',
                'bcc': bcc_emails,
                'reply_to': email,
                'subject': f"🔔 New Contact Form Submission from {name}",
                'text': f'''
NEW CONTACT FORM SUBMISSION

You have received a new message through your website contact form.

SENDER DETAILS:
Name: {name}
Email: {email}

MESSAGE:
{message}

---
Reply directly to this email to respond to {name}.
                ''',
                'html': f'''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; }}
        .header {{ background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 20px; text-align: center; }}
        .content {{ padding: 30px; background: #f9f9f9; }}
        .sender-info {{ background: white; padding: 20px; border-radius: 8px; margin: 20px 0; }}
        .footer {{ background: #333; color: white; padding: 15px; text-align: center; font-size: 12px; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>🔔 New Contact Form Submission</h1>
        <p>DGMTS Website</p>
    </div>
    <div class="content">
        <div class="sender-info">
            <h3>👤 Sender Information</h3>
            <p><strong>Name:</strong> {name}</p>
            <p><strong>Email:</strong> {email}</p>
        </div>
        <div class="sender-info">
            <h3>💬 Message</h3>
            <p>{message.replace(chr(10), '<br>')}</p>
        </div>
    </div>
    <div class="footer">
        <p>This email was automatically generated from your DGMTS website contact form.</p>
    </div>
</body>
</html>
                '''
            }
        
        # Send email with fallback (active_config is secondary-first by default)
        result = send_email_with_fallback(mail_options)
        
        return jsonify({
            'message': 'Email sent successfully',
            'config_used': result['used_config']
        }), 200, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'content-type, authorization, x-client-info, apikey',
            'Access-Control-Allow-Methods': 'POST, OPTIONS'
        }
        
    except Exception as e:
        print(f'Error in send-mail function: {e}')
        import traceback
        traceback.print_exc()
        return jsonify({
            'message': str(e),
            'error': str(e)
        }), 500, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'content-type, authorization, x-client-info, apikey',
            'Access-Control-Allow-Methods': 'POST, OPTIONS'
        }

@email_bp.route('/test-email', methods=['POST'])
def test_email():
    """Test endpoint to verify email functionality"""
    data = request.get_json()
    test_email = data.get('email', 'mahmerraza19@gmail.com')
    
    subject = "Test Email - DGMTS"
    body = """
    <html>
    <body>
        <h2>Test Email</h2>
        <p>This is a test email to verify the email functionality is working.</p>
        <p>If you receive this email, the email configuration is correct.</p>
        <p>Best regards,<br>DGMTS Team</p>
    </body>
    </html>
    """
    
    if send_email(test_email, subject, body):
        return jsonify({"message": "Test email sent successfully"})
    else:
        return jsonify({"error": "Failed to send test email"}), 500

@email_bp.route('/test-tiltmeter-alert', methods=['POST'])
def test_tiltmeter_alert():
    """Test endpoint to send a sample tiltmeter alert email using actual data"""
    try:
        # Get email addresses from request body
        data = request.get_json() or {}
        test_emails = data.get('emails', ['mahmerraza19@gmail.com'])
        
        # Ensure test_emails is a list
        if isinstance(test_emails, str):
            test_emails = [email.strip() for email in test_emails.split(',') if email.strip()]
        elif not isinstance(test_emails, list):
            test_emails = ['mahmerraza19@gmail.com']
        
        # Get latest sensor readings for both nodes
        node_ids = [142939, 143969]
        actual_alerts = {}
        
        for node_id in node_ids:
            instrument_id = Config.NODE_TO_INSTRUMENT_ID.get(node_id)
            if not instrument_id:
                continue
                
            # Get instrument settings
            instrument_resp = supabase.table('instruments').select('*').eq('instrument_id', instrument_id).execute()
            instrument = instrument_resp.data[0] if instrument_resp.data else None
            if not instrument:
                continue
            
            # Get reference values
            reference_resp = supabase.table('reference_values').select('*').eq('instrument_id', instrument_id).execute()
            reference_values = reference_resp.data[0] if reference_resp.data else None
            
            # Get latest sensor reading for this node
            latest_resp = supabase.table('sensor_readings') \
                .select('*') \
                .eq('node_id', node_id) \
                .order('timestamp', desc=True) \
                .limit(1) \
                .execute()
            latest_reading = latest_resp.data[0] if latest_resp.data else None
            
            # Get threshold values
            xyz_alert_values = instrument.get('x_y_z_alert_values')
            xyz_warning_values = instrument.get('x_y_z_warning_values')
            xyz_shutdown_values = instrument.get('x_y_z_shutdown_values')
            
            print(f"DEBUG TEST {node_id}: Latest reading found: {latest_reading is not None}")
            print(f"DEBUG TEST {node_id}: xyz_alert_values={xyz_alert_values}")
            print(f"DEBUG TEST {node_id}: reference_values enabled={reference_values.get('enabled', False) if reference_values else False}")
            
            if not latest_reading:
                continue
            
            # Process the latest reading
            timestamp = latest_reading['timestamp']
            x = latest_reading.get('x_value')
            y = latest_reading.get('y_value')
            z = latest_reading.get('z_value')
            
            # Format timestamp to EST
            try:
                dt_utc = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                est = pytz.timezone('US/Eastern')
                dt_est = dt_utc.astimezone(est)
                formatted_time = dt_est.strftime('%m-%d-%Y %I:%M %p EST')
            except Exception as e:
                print(f"Failed to parse/convert timestamp: {timestamp}, error: {e}")
                formatted_time = timestamp
            
            messages = []
            
            # Calculate calibrated values when reference values are enabled
            if reference_values and reference_values.get('enabled', False):
                ref_x = reference_values.get('reference_x_value', 0)
                ref_y = reference_values.get('reference_y_value', 0)
                ref_z = reference_values.get('reference_z_value', 0)
                
                # Convert to float to ensure proper calculation
                ref_x = float(ref_x) if ref_x is not None else 0.0
                ref_y = float(ref_y) if ref_y is not None else 0.0
                ref_z = float(ref_z) if ref_z is not None else 0.0
                
                # Calculate calibrated values (raw - reference)
                calibrated_x = float(x) - ref_x if x is not None else None
                calibrated_y = float(y) - ref_y if y is not None else None
                calibrated_z = float(z) - ref_z if z is not None else None
                
                print(f"DEBUG TEST {node_id}: Calibrated values - x={calibrated_x}, y={calibrated_y}, z={calibrated_z}")
                print(f"DEBUG TEST {node_id}: Reference values - ref_x={ref_x}, ref_y={ref_y}, ref_z={ref_z}")
                
                # Use original (unadjusted) thresholds for comparison
                base_xyz_alert_values = instrument.get('x_y_z_alert_values')
                base_xyz_warning_values = instrument.get('x_y_z_warning_values')
                base_xyz_shutdown_values = instrument.get('x_y_z_shutdown_values')
                
                # Check shutdown thresholds using calibrated values (X and Z only, no Y)
                for axis, calibrated_value, axis_key, axis_desc in [('X', calibrated_x, 'x', 'Longitudinal'), ('Z', calibrated_z, 'z', 'Transverse')]:
                    if calibrated_value is None:
                        continue
                    axis_shutdown_value = base_xyz_shutdown_values.get(axis_key) if base_xyz_shutdown_values else None
                    if axis_shutdown_value and abs(calibrated_value) >= axis_shutdown_value:
                        messages.append(f"<b>Shutdown threshold reached on {axis}-axis ({axis_desc}) > {axis_shutdown_value:.3f}: value- {calibrated_value:.6f} at {formatted_time}")
                
                # Check warning thresholds using calibrated values (X and Z only, no Y)
                for axis, calibrated_value, axis_key, axis_desc in [('X', calibrated_x, 'x', 'Longitudinal'), ('Z', calibrated_z, 'z', 'Transverse')]:
                    if calibrated_value is None:
                        continue
                    axis_warning_value = base_xyz_warning_values.get(axis_key) if base_xyz_warning_values else None
                    if axis_warning_value and abs(calibrated_value) >= axis_warning_value:
                        messages.append(f"<b>Warning threshold reached on {axis}-axis ({axis_desc}) > {axis_warning_value:.3f}: value- {calibrated_value:.6f} at {formatted_time}")
                
                # Check alert thresholds using calibrated values (X and Z only, no Y)
                for axis, calibrated_value, axis_key, axis_desc in [('X', calibrated_x, 'x', 'Longitudinal'), ('Z', calibrated_z, 'z', 'Transverse')]:
                    if calibrated_value is None:
                        continue
                    axis_alert_value = base_xyz_alert_values.get(axis_key) if base_xyz_alert_values else None
                    print(f"DEBUG TEST {node_id} {axis}: calibrated_value={calibrated_value}, axis_alert_value={axis_alert_value}, abs(calibrated_value)={abs(calibrated_value)}, threshold_check={abs(calibrated_value) >= axis_alert_value if axis_alert_value else False}")
                    if axis_alert_value and abs(calibrated_value) >= axis_alert_value:
                        messages.append(f"<b>Alert threshold reached on {axis}-axis ({axis_desc}) > {axis_alert_value:.3f}: value- {calibrated_value:.6f} at {formatted_time}")
            else:
                print(f"DEBUG TEST {node_id}: Reference values not enabled, using raw values")
                print(f"DEBUG TEST {node_id}: Raw values - x={x}, y={y}, z={z}")
                print(f"DEBUG TEST {node_id}: Threshold values - alert={xyz_alert_values}, warning={xyz_warning_values}, shutdown={xyz_shutdown_values}")
                
                # Use original logic when reference values are not enabled (X and Z only, no Y)
                # Check shutdown thresholds
                for axis, value, axis_key, axis_desc in [('X', x, 'x', 'Longitudinal'), ('Z', z, 'z', 'Transverse')]:
                    if value is None:
                        continue
                    axis_shutdown_value = xyz_shutdown_values.get(axis_key) if xyz_shutdown_values else None
                    if axis_shutdown_value and abs(value) >= axis_shutdown_value:
                        messages.append(f"<b>Shutdown threshold reached on {axis}-axis ({axis_desc}) > {axis_shutdown_value:.3f}: value- {value:.6f} at {formatted_time}")
                
                # Check warning thresholds
                for axis, value, axis_key, axis_desc in [('X', x, 'x', 'Longitudinal'), ('Z', z, 'z', 'Transverse')]:
                    if value is None:
                        continue
                    axis_warning_value = xyz_warning_values.get(axis_key) if xyz_warning_values else None
                    if axis_warning_value and abs(value) >= axis_warning_value:
                        messages.append(f"<b>Warning threshold reached on {axis}-axis ({axis_desc}) > {axis_warning_value:.3f}: value- {value:.6f} at {formatted_time}")
                
                # Check alert thresholds
                for axis, value, axis_key, axis_desc in [('X', x, 'x', 'Longitudinal'), ('Z', z, 'z', 'Transverse')]:
                    if value is None:
                        continue
                    axis_alert_value = xyz_alert_values.get(axis_key) if xyz_alert_values else None
                    if axis_alert_value and abs(value) >= axis_alert_value:
                        messages.append(f"<b>Alert threshold reached on {axis}-axis ({axis_desc}) > {axis_alert_value:.3f}: value- {value:.6f} at {formatted_time}")
            
            if messages:
                node_messages = [f"<u><b>Timestamp: {formatted_time}</b></u><br>" + "<br>".join(messages)]
                actual_alerts[node_id] = node_messages
        
        # If no actual alerts found, return empty response
        if not actual_alerts:
            return jsonify({
                "message": "No tiltmeter alerts found in latest readings. No email sent.",
                "note": "Only sends emails when actual thresholds are exceeded"
            })
        
        # Create email body with professional styling
        body = f"""
        <html>
        <head>
            <style>
                body {{ font-family: Arial, sans-serif; margin: 0; padding: 20px; background-color: #f5f5f5; }}
                .container {{ max-width: 600px; margin: 0 auto; background-color: white; border-radius: 8px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); overflow: hidden; }}
                .header {{ background: linear-gradient(135deg, #0056d2 0%, #007bff 100%); color: white; padding: 20px; text-align: center; }}
                .header h1 {{ margin: 0; font-size: 24px; font-weight: bold; }}
                .header p {{ margin: 5px 0 0 0; opacity: 0.9; }}
                .content {{ padding: 30px; }}
                .alert-section {{ margin-bottom: 25px; }}
                .alert-section h3 {{ color: #0056d2; border-bottom: 2px solid #0056d2; padding-bottom: 10px; margin-bottom: 15px; }}
                .alert-item {{ background-color: #f8f9fa; border-left: 4px solid #dc3545; padding: 15px; margin-bottom: 10px; border-radius: 4px; }}
                .alert-item.warning {{ border-left-color: #ffc107; }}
                .alert-item.alert {{ border-left-color: #fd7e14; }}
                .alert-item.shutdown {{ border-left-color: #dc3545; }}
                .timestamp {{ font-weight: bold; color: #495057; margin-bottom: 10px; }}
                .alert-message {{ color: #212529; line-height: 1.5; }}
                .footer {{ background-color: #f8f9fa; padding: 20px; text-align: center; color: #6c757d; border-top: 1px solid #dee2e6; }}
                .footer p {{ margin: 0; }}
                .company-info {{ font-weight: bold; color: #0056d2; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>🚨 TILTMETER ALERT NOTIFICATION</h1>
                    <p>Dulles Geotechnical Monitoring System</p>
                </div>
                
                <div class="content">
                    <p style="font-size: 16px; color: #495057; margin-bottom: 25px;">
                        This is an automated alert notification from the DGMTS monitoring system. 
                        The following tiltmeter thresholds have been exceeded in the latest readings:
                    </p>
        """
        
        # Add alerts for each node
        for node_id, alerts in actual_alerts.items():
            body += f"""
                    <div class="alert-section">
                        <h3>📊 Node {node_id} - Tiltmeter Alerts</h3>
            """
            
            for alert in alerts:
                # Determine alert type for styling
                alert_class = "alert-item"
                if "Shutdown" in alert:
                    alert_class += " shutdown"
                elif "Warning" in alert:
                    alert_class += " warning"
                elif "Alert" in alert:
                    alert_class += " alert"
                elif "Test Alert" in alert:
                    alert_class += " alert"  # Use alert styling for test alerts
                
                # Extract timestamp and message
                alert_parts = alert.split('<br>')
                timestamp = alert_parts[0].replace('<u><b>', '').replace('</b></u>', '')
                message = '<br>'.join(alert_parts[1:]) if len(alert_parts) > 1 else alert
                
                body += f"""
                        <div class="{alert_class}">
                            <div class="timestamp">{timestamp}</div>
                            <div class="alert-message">{message}</div>
                        </div>
                """
            
            body += """
                    </div>
            """
        
        body += f"""
                    <div style="background-color: #e7f3ff; border: 1px solid #b3d9ff; border-radius: 4px; padding: 15px; margin-top: 20px;">
                        <p style="margin: 0; color: #0056d2; font-weight: bold;">⚠️ Action Required:</p>
                        <p style="margin: 5px 0 0 0; color: #495057;">
                            Please review the tiltmeter data and take appropriate action if necessary.                    
                        </p>
                    </div>
                </div>
                
                <div class="footer">
                    <p><span class="company-info">Dulles Geotechnical</span> | Instrumentation Monitoring System</p>
                    <p style="font-size: 12px; margin-top: 5px;">
                        This is an automated message. Please do not reply to this email.
                    </p>
                </div>
            </div>
        </body>
        </html>
        """
        
        current_time = datetime.now(timezone.utc)
        est = pytz.timezone('US/Eastern')
        current_time_est = current_time.astimezone(est)
        formatted_current_time = current_time_est.strftime('%m-%d-%Y %I:%M %p EST')
        
        subject = f"🚨 Tiltmeter Alert Notification - {formatted_current_time}"
        
        # Send to test emails
        if send_email(test_emails, subject, body):
            return jsonify({
                "message": f"Tiltmeter alert email sent successfully to {', '.join(test_emails)}",
                "subject": subject,
                "note": "This shows actual threshold breaches from latest readings",
                "emails_sent_to": test_emails
            })
        else:
            return jsonify({"error": "Failed to send tiltmeter alert email"}), 500
            
    except Exception as e:
        return jsonify({"error": f"Failed to send tiltmeter alert: {str(e)}"}), 500

@email_bp.route('/trigger-tiltmeter-alerts', methods=['POST'])
def trigger_tiltmeter_alerts():
    """Manually trigger the actual tiltmeter alert system"""
    try:
        print("Manually triggering tiltmeter alert system...")
        check_and_send_tiltmeter_alerts()
        return jsonify({
            "message": "Tiltmeter alert system triggered successfully",
            "status": "success"
        })
    except Exception as e:
        print(f"Error triggering tiltmeter alerts: {e}")
        return jsonify({"error": f"Failed to trigger tiltmeter alerts: {str(e)}"}), 500

@email_bp.route('/test-tiltmeter-alerts-with-time-based-refs', methods=['POST'])
def test_tiltmeter_alerts_with_time_based_refs():
    """Test endpoint to trigger tiltmeter alerts and see time-based reference system in action"""
    try:
        # Get email addresses from request body for testing
        data = request.get_json() or {}
        test_emails = data.get('emails', [])
        
        # Ensure test_emails is a list
        if isinstance(test_emails, str):
            test_emails = [email.strip() for email in test_emails.split(',') if email.strip()]
        elif not isinstance(test_emails, list):
            test_emails = []
        
        print("🧪 Testing Tiltmeter Alerts with Time-Based References")
        
        if test_emails:
            print(f"📧 Test emails provided: {', '.join(test_emails)}")
        else:
            print("📧 No test emails provided - will use configured alert emails")
        
        # First show the time-based reference system test
        from services.alert_service import test_time_based_reference_system
        test_time_based_reference_system()
        
        print("🚨 Checking for threshold violations...")
        
        # Then trigger the actual alert system
        check_and_send_tiltmeter_alerts()
        
        return jsonify({
            "message": "Tiltmeter alert test completed successfully - check console logs for time-based reference details",
            "status": "success",
            "note": "Check your email and console logs to see the time-based reference system in action",
            "test_emails_used": test_emails if test_emails else "Using configured alert emails"
        })
    except Exception as e:
        print(f"Error testing tiltmeter alerts with time-based references: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Failed to test tiltmeter alerts: {str(e)}"}), 500

@email_bp.route('/test-time-based-references', methods=['POST'])
def test_time_based_references():
    """Test endpoint to verify the time-based reference system"""
    try:
        from services.alert_service import test_time_based_reference_system
        print("Testing time-based reference system...")
        test_time_based_reference_system()
        return jsonify({
            "message": "Time-based reference system test completed successfully",
            "status": "success"
        })
    except Exception as e:
        print(f"Error testing time-based references: {e}")
        return jsonify({"error": f"Failed to test time-based references: {str(e)}"}), 500

@email_bp.route('/test-tiltmeter-alert-simple', methods=['POST'])
def test_tiltmeter_alert_simple():
    """Test endpoint to send a sample tiltmeter alert email with time-based references"""
    try:
        # Get email addresses from request body
        data = request.get_json() or {}
        test_emails = data.get('emails', ['mahmerraza19@gmail.com'])
        
        # Ensure test_emails is a list
        if isinstance(test_emails, str):
            test_emails = [email.strip() for email in test_emails.split(',') if email.strip()]
        elif not isinstance(test_emails, list):
            test_emails = ['mahmerraza19@gmail.com']
        
        print(f"🧪 Testing Tiltmeter Alert with Time-Based References")
        print(f"📧 Sending to: {', '.join(test_emails)}")
        
        # First show the time-based reference system test
        from services.alert_service import test_time_based_reference_system
        test_time_based_reference_system()
        
        # Get latest sensor readings for both nodes
        node_ids = [142939, 143969]
        actual_alerts = {}
        
        for node_id in node_ids:
            instrument_id = Config.NODE_TO_INSTRUMENT_ID.get(node_id)
            if not instrument_id:
                continue
                
            # Get instrument settings
            instrument_resp = supabase.table('instruments').select('*').eq('instrument_id', instrument_id).execute()
            instrument = instrument_resp.data[0] if instrument_resp.data else None
            if not instrument:
                continue
            
            # Get time-based reference values first, then fallback to global
            from services.alert_service import get_time_based_reference_values
            time_based_ref = get_time_based_reference_values(instrument_id)
            
            if time_based_ref:
                reference_values = time_based_ref
                print(f"Using time-based reference values for {instrument_id}")
            else:
                # Fall back to global reference values
                reference_resp = supabase.table('reference_values').select('*').eq('instrument_id', instrument_id).execute()
                reference_values = reference_resp.data[0] if reference_resp.data else None
                if reference_values:
                    print(f"Using global reference values for {instrument_id}")
                else:
                    print(f"No reference values found for {instrument_id}")
            
            # Get latest sensor reading for this node
            latest_resp = supabase.table('sensor_readings') \
                .select('*') \
                .eq('node_id', node_id) \
                .order('timestamp', desc=True) \
                .limit(1) \
                .execute()
            latest_reading = latest_resp.data[0] if latest_resp.data else None
            
            if not latest_reading:
                print(f"No readings found for node {node_id}")
                continue
            
            # Get threshold values
            xyz_alert_values = instrument.get('x_y_z_alert_values')
            xyz_warning_values = instrument.get('x_y_z_warning_values')
            xyz_shutdown_values = instrument.get('x_y_z_shutdown_values')
            
            # Extract values
            x = latest_reading.get('x_value')
            y = latest_reading.get('y_value')
            z = latest_reading.get('z_value')
            timestamp = latest_reading.get('timestamp')
            
            # Format timestamp
            try:
                dt_utc = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                est = pytz.timezone('US/Eastern')
                dt_est = dt_utc.astimezone(est)
                formatted_time = dt_est.strftime('%m-%d-%Y %I:%M %p EST')
            except Exception as e:
                formatted_time = timestamp
            
            messages = []
            
            # Calculate calibrated values when reference values are enabled
            if reference_values and reference_values.get('enabled', False):
                ref_x = reference_values.get('x_reference_value') or 0
                ref_y = reference_values.get('y_reference_value') or 0
                ref_z = reference_values.get('z_reference_value') or 0
                
                # Calculate calibrated values (raw - reference)
                calibrated_x = x - ref_x if x is not None else None
                calibrated_y = y - ref_y if y is not None else None
                calibrated_z = z - ref_z if z is not None else None
                
                ref_type = "time-based" if reference_values.get('time_based', False) else "global"
                print(f"Reference values enabled for {instrument_id} ({ref_type}): X={ref_x}, Y={ref_y}, Z={ref_z}")
                if reference_values.get('time_based', False):
                    print(f"Time-based period: {reference_values.get('from_date')} to {reference_values.get('to_date')}")
                print(f"Raw values: X={x}, Y={y}, Z={z}")
                print(f"Calibrated values: X={calibrated_x}, Y={calibrated_y}, Z={calibrated_z}")
                
                # Check thresholds using calibrated values (X and Z only, no Y)
                for axis, calibrated_value, axis_key, axis_desc in [('X', calibrated_x, 'x', 'Longitudinal'), ('Z', calibrated_z, 'z', 'Transverse')]:
                    if calibrated_value is None:
                        continue
                    
                    # Check shutdown thresholds
                    axis_shutdown_value = xyz_shutdown_values.get(axis_key) if xyz_shutdown_values else None
                    if axis_shutdown_value and abs(calibrated_value) >= axis_shutdown_value:
                        messages.append(f"<b>Shutdown threshold reached on {axis}-axis ({axis_desc}) > {axis_shutdown_value:.3f}: value- {calibrated_value:.6f} at {formatted_time}</b>")
                    
                    # Check warning thresholds
                    axis_warning_value = xyz_warning_values.get(axis_key) if xyz_warning_values else None
                    if axis_warning_value and abs(calibrated_value) >= axis_warning_value:
                        messages.append(f"<b>Warning threshold reached on {axis}-axis ({axis_desc}) > {axis_warning_value:.3f}: value- {calibrated_value:.6f} at {formatted_time}</b>")
                    
                    # Check alert thresholds
                    axis_alert_value = xyz_alert_values.get(axis_key) if xyz_alert_values else None
                    if axis_alert_value and abs(calibrated_value) >= axis_alert_value:
                        messages.append(f"<b>Alert threshold reached on {axis}-axis ({axis_desc}) > {axis_alert_value:.3f}: value- {calibrated_value:.6f} at {formatted_time}</b>")
            else:
                # Use original logic when reference values are not enabled
                for axis, value, axis_key, axis_desc in [('X', x, 'x', 'Longitudinal'), ('Z', z, 'z', 'Transverse')]:
                    if value is None:
                        continue
                    
                    # Check shutdown thresholds
                    axis_shutdown_value = xyz_shutdown_values.get(axis_key) if xyz_shutdown_values else None
                    if axis_shutdown_value and abs(value) >= axis_shutdown_value:
                        messages.append(f"<b>Shutdown threshold reached on {axis}-axis ({axis_desc}) > {axis_shutdown_value:.3f}: value- {value:.6f} at {formatted_time}</b>")
                    
                    # Check warning thresholds
                    axis_warning_value = xyz_warning_values.get(axis_key) if xyz_warning_values else None
                    if axis_warning_value and abs(value) >= axis_warning_value:
                        messages.append(f"<b>Warning threshold reached on {axis}-axis ({axis_desc}) > {axis_warning_value:.3f}: value- {value:.6f} at {formatted_time}</b>")
                    
                    # Check alert thresholds
                    axis_alert_value = xyz_alert_values.get(axis_key) if xyz_alert_values else None
                    if axis_alert_value and abs(value) >= axis_alert_value:
                        messages.append(f"<b>Alert threshold reached on {axis}-axis ({axis_desc}) > {axis_alert_value:.3f}: value- {value:.6f} at {formatted_time}</b>")
            
            if messages:
                actual_alerts[node_id] = [f"<u><b>Timestamp: {formatted_time}</b></u><br>" + "<br>".join(messages)]
        
        if actual_alerts:
            # Create email body
            body = f"""
            <html>
            <head>
                <style>
                    body {{ font-family: Arial, sans-serif; margin: 0; padding: 20px; background-color: #f5f5f5; }}
                    .container {{ max-width: 600px; margin: 0 auto; background-color: white; border-radius: 8px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); overflow: hidden; }}
                    .header {{ background: linear-gradient(135deg, #0056d2 0%, #007bff 100%); color: white; padding: 20px; text-align: center; }}
                    .header h1 {{ margin: 0; font-size: 24px; font-weight: bold; }}
                    .header p {{ margin: 5px 0 0 0; opacity: 0.9; }}
                    .content {{ padding: 30px; }}
                    .alert-section {{ margin-bottom: 25px; }}
                    .alert-section h3 {{ color: #0056d2; border-bottom: 2px solid #0056d2; padding-bottom: 10px; margin-bottom: 15px; }}
                    .alert-item {{ background-color: #f8f9fa; border-left: 4px solid #dc3545; padding: 15px; margin-bottom: 10px; border-radius: 4px; }}
                    .footer {{ background-color: #f8f9fa; padding: 20px; text-align: center; color: #6c757d; font-size: 14px; }}
                </style>
            </head>
            <body>
                <div class="container">
                    <div class="header">
                        <h1>🚨 Tiltmeter Alert</h1>
                        <p>Dulles Airport Monitoring System</p>
                    </div>
                    <div class="content">
                        <div class="alert-section">
                            <h3>Alert Details</h3>
            """
            
            for node_id, node_messages in actual_alerts.items():
                body += f"<h4>Node {node_id}</h4>"
                for message in node_messages:
                    body += f'<div class="alert-item">{message}</div>'
            
            body += """
                        </div>
                    </div>
                    <div class="footer">
                        <p>This is a test alert to verify the time-based reference system.</p>
                        <p>Dulles Geotechnical Monitoring & Testing Services</p>
                    </div>
                </div>
            </body>
            </html>
            """
            
            # Format current time for subject
            try:
                current_time = datetime.now(pytz.timezone('US/Eastern'))
                formatted_current_time = current_time.strftime('%m-%d-%Y %I:%M %p EST')
            except Exception as e:
                formatted_current_time = datetime.now(timezone.utc).strftime('%m-%d-%Y %H:%M UTC')
            
            subject = f"🚨 Tiltmeter Alert Notification - {formatted_current_time}"
            
            # Send email to all test emails
            for email in test_emails:
                if send_email(email, subject, body):
                    print(f"✅ Test alert email sent successfully to {email}")
                else:
                    print(f"❌ Failed to send test alert email to {email}")
            
            return jsonify({
                "message": "Test tiltmeter alert sent successfully",
                "status": "success",
                "emails_sent_to": test_emails,
                "alerts_found": len(actual_alerts),
                "note": "Check console logs for time-based reference system details"
            })
        else:
            return jsonify({
                "message": "No alerts found - thresholds not exceeded",
                "status": "success",
                "emails_sent_to": test_emails,
                "note": "Check console logs for time-based reference system details"
            })
            
    except Exception as e:
        print(f"Error in test tiltmeter alert: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Failed to send test tiltmeter alert: {str(e)}"}), 500

@email_bp.route('/test-seismograph-alert', methods=['POST'])
def test_seismograph_alert():
    """Test endpoint to send a sample seismograph alert email calling the actual alert service from services/alert_service.py"""
    try:
        # Get email addresses from request body
        data = request.get_json() or {}
        test_emails = data.get('emails', ['mahmerraza19@gmail.com'])
        seismograph_type = str(data.get('type', 'SMG-1'))
        
        # Ensure test_emails is a list
        if isinstance(test_emails, str):
            test_emails = [email.strip() for email in test_emails.split(',') if email.strip()]
        elif not isinstance(test_emails, list):
            test_emails = ['mahmerraza19@gmail.com']
        
        instrument_resp = supabase.table('instruments').select('*').eq('instrument_id', seismograph_type).execute()
        instrument = instrument_resp.data[0] if instrument_resp.data else None
        if not instrument:
            return jsonify({"error": f"No instrument found for {seismograph_type}"}), 404
        
        if seismograph_type == 'SMG-1':
            check_and_send_seismograph_alert(custom_emails=test_emails)
        elif seismograph_type == 'SMG-3':
            check_and_send_smg3_seismograph_alert()
        elif seismograph_type == '13453':
            instrument_resp = supabase.table('instruments').select('*').eq('instrument_id', '13453').execute()
            inst = instrument_resp.data[0] if instrument_resp.data else None
            if not inst:
                return jsonify({"error": "No instrument found for 13453"}), 404
            _check_single_syscom_background_instrument(inst, custom_emails=test_emails)
        else:
            return jsonify({"error": f"Unsupported seismograph type: {seismograph_type}. Use SMG-1, SMG-3, or 13453."}), 400
        
        return jsonify({
            "message": f"Test seismograph alert check run for {seismograph_type}",
            "emails_sent_to": test_emails,
            "instrument_id": seismograph_type
        }), 200
        
    except Exception as e:
        print(f"Error in test_seismograph_alert: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Failed to send test seismograph alert: {str(e)}"}), 500

@email_bp.route('/test-rock-seismograph-alert', methods=['POST'])
def test_rock_seismograph_alert():
    """Test endpoint to send a sample Rock Seismograph alert email"""
    try:
        # Get email addresses and instrument type from request body
        data = request.get_json() or {}
        test_emails = data.get('emails', ['mahmerraza19@gmail.com'])
        instrument_id = data.get('instrument_id', 'ROCKSMG-1')  # ROCKSMG-1 or ROCKSMG-2
        
        # Ensure test_emails is a list
        if isinstance(test_emails, str):
            test_emails = [email.strip() for email in test_emails.split(',') if email.strip()]
        elif not isinstance(test_emails, list):
            test_emails = ['mahmerraza19@gmail.com']
        
        # Validate instrument_id
        if instrument_id not in Config.ROCK_SEISMOGRAPH_INSTRUMENTS:
            return jsonify({"error": f"Invalid instrument_id. Must be one of: {list(Config.ROCK_SEISMOGRAPH_INSTRUMENTS.keys())}"}), 400
        
        # Get instrument settings
        instrument_resp = supabase.table('instruments').select('*').eq('instrument_id', instrument_id).execute()
        if not instrument_resp.data:
            return jsonify({"error": f"No instrument found for {instrument_id}"}), 404
        instrument = instrument_resp.data[0]
        display_id = get_display_instrument_id(instrument)
        
        # Create test alert data
        test_alerts = {
            'test_hour': {
                'messages': [
                    "<b>Test Alert threshold reached on X-axis:</b> 0.001234",
                    "<b>Test Warning threshold reached on Y-axis:</b> 0.002345",
                    "<b>Test Shutdown threshold reached on Z-axis:</b> 0.003456"
                ],
                'timestamp': datetime.now(pytz.timezone('US/Eastern')).strftime('%m-%d-%Y %I:%M %p EST'),
                'max_values': {'X': 0.001234, 'Y': 0.002345, 'Z': 0.003456}
            }
        }
        
        # Get instrument details from config
        seismograph_name = Config.ROCK_SEISMOGRAPH_INSTRUMENTS[instrument_id]['name']
        project_name = Config.ROCK_SEISMOGRAPH_INSTRUMENTS[instrument_id]['project_name']
        
        # Create email body
        body = f"""
        <html>
        <head>
            <style>
                body {{ font-family: Arial, sans-serif; margin: 0; padding: 20px; background-color: #f5f5f5; }}
                .container {{ max-width: 600px; margin: 0 auto; background-color: white; border-radius: 8px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); overflow: hidden; }}
                .header {{ background: linear-gradient(135deg, #0056d2 0%, #007bff 100%); color: white; padding: 20px; text-align: center; }}
                .header h1 {{ margin: 0; font-size: 24px; font-weight: bold; }}
                .header p {{ margin: 5px 0 0 0; opacity: 0.9; }}
                .content {{ padding: 30px; }}
                .alert-section {{ margin-bottom: 25px; }}
                .alert-section h3 {{ color: #0056d2; border-bottom: 2px solid #0056d2; padding-bottom: 10px; margin-bottom: 15px; }}
                .alert-item {{ background-color: #f8f9fa; border-left: 4px solid #dc3545; padding: 15px; margin-bottom: 10px; border-radius: 4px; }}
                .alert-item.warning {{ border-left-color: #ffc107; }}
                .alert-item.alert {{ border-left-color: #fd7e14; }}
                .alert-item.shutdown {{ border-left-color: #dc3545; }}
                .timestamp {{ font-weight: bold; color: #495057; margin-bottom: 10px; }}
                .alert-message {{ color: #212529; line-height: 1.5; }}
                .max-values {{ background-color: #e9ecef; padding: 10px; border-radius: 4px; margin-top: 10px; }}
                .max-values table {{ width: 100%; border-collapse: collapse; }}
                .max-values th, .max-values td {{ padding: 8px; text-align: center; border: 1px solid #dee2e6; }}
                .max-values th {{ background-color: #f8f9fa; font-weight: bold; }}
                .footer {{ background-color: #f8f9fa; padding: 20px; text-align: center; color: #6c757d; border-top: 1px solid #dee2e6; }}
                .footer p {{ margin: 0; }}
                .company-info {{ font-weight: bold; color: #0056d2; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>🌊 {seismograph_name.upper()} ALERT NOTIFICATION</h1>
                    <p>Dulles Geotechnical Monitoring System - {project_name}</p>
                </div>
                
                <div class="content">
                    <p style="font-size: 16px; color: #495057; margin-bottom: 25px;">
                        This is a <strong>TEST</strong> alert notification from the DGMTS monitoring system. 
                        The following {seismograph_name} ({display_id}) thresholds have been exceeded:
                    </p>
        """
        
        # Add alerts for each hour
        for hour_key, alert_data in test_alerts.items():
            body += f"""
                    <div class="alert-section">
                        <h3>📊 Hour: {hour_key.replace('_', ' ').title()} - {seismograph_name} Alerts ({display_id})</h3>
            """
            
            for message in alert_data['messages']:
                # Determine alert type for styling
                alert_class = "alert-item"
                if "Shutdown" in message:
                    alert_class += " shutdown"
                elif "Warning" in message:
                    alert_class += " warning"
                elif "Alert" in message:
                    alert_class += " alert"
                
                body += f"""
                        <div class="{alert_class}">
                            <div class="timestamp">{alert_data['timestamp']}</div>
                            <div class="alert-message">{message}</div>
                            <div class="max-values">
                                <table>
                                    <thead>
                                        <tr>
                                            <th>Axis</th>
                                            <th>Max Value (in/s)</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        <tr>
                                            <td>X (Longitudinal)</td>
                                            <td>{alert_data['max_values']['X']:.6f}</td>
                                        </tr>
                                        <tr>
                                            <td>Y (Vertical)</td>
                                            <td>{alert_data['max_values']['Y']:.6f}</td>
                                        </tr>
                                        <tr>
                                            <td>Z (Transverse)</td>
                                            <td>{alert_data['max_values']['Z']:.6f}</td>
                                        </tr>
                                    </tbody>
                                </table>
                            </div>
                        </div>
                """
            
            body += """
                    </div>
            """
        
        body += f"""
                    <div style="background-color: #e7f3ff; border: 1px solid #b3d9ff; border-radius: 4px; padding: 15px; margin-top: 20px;">
                        <p style="margin: 0; color: #0056d2; font-weight: bold;">⚠️ Action Required:</p>
                        <p style="margin: 5px 0 0 0; color: #495057;">
                            Please review the {seismograph_name} data and take appropriate action if necessary. 
                            This is a test email to verify the alert system is working correctly.
                            <br><br>
                            <strong>Project:</strong> {project_name}<br>
                            <strong>Instrument:</strong> {display_id}
                        </p>
                    </div>
                </div>
                
                <div class="footer">
                    <p><span class="company-info">Dulles Geotechnical</span> | Instrumentation Monitoring System</p>
                    <p style="font-size: 12px; margin-top: 5px;">
                        This is a test message. Please do not reply to this email.
                    </p>
                </div>
            </div>
        </body>
        </html>
        """
        
        current_time = datetime.now(timezone.utc)
        current_time_est = current_time.astimezone(pytz.timezone('US/Eastern'))
        formatted_time = current_time_est.strftime('%m-%d-%Y %I:%M %p EST')
        subject = f"🌊 {seismograph_name} Test Alert Notification - {formatted_time}"
        
        if send_email(test_emails, subject, body):
            return jsonify({
                "message": f"Test {seismograph_name} alert email sent successfully",
                "instrument_id": instrument_id,
                "project_name": project_name,
                "emails_sent_to": test_emails
            })
        else:
            return jsonify({"error": f"Failed to send test {seismograph_name} alert email"}), 500
            
    except Exception as e:
        print(f"Error in test_rock_seismograph_alert: {e}")
        return jsonify({"error": str(e)}), 500

@email_bp.route('/check-connection-lost', methods=['POST'])
def check_connection_lost():
    """Manual trigger to check for connection lost errors and send notifications"""
    try:
        # Call the connection monitor service
        check_and_send_connection_lost_alerts()
        
        return jsonify({
            "message": "Connection lost check completed successfully",
            "timestamp": datetime.now(timezone.utc).isoformat()
        }), 200
        
    except Exception as e:
        print(f"Error in check_connection_lost: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Failed to check connection lost alerts: {str(e)}"}), 500

@email_bp.route('/test-dullesgeotechnical-mail', methods=['POST'])
def test_dullesgeotechnical_mail():
    """
    Test email endpoint with custom SMTP credentials
    
    Request body (JSON):
    {
        "provider_email": "your-email@gmail.com",
        "app_password": "your-app-password",
        "recipient_email": "recipient@example.com",
        "from_name": "Dulles Geotechnical"
    }
    """
    try:
        import smtplib
        from email.mime.text import MIMEText
        from email.mime.multipart import MIMEMultipart
        
        # Get request data
        data = request.get_json()
        
        if not data:
            return jsonify({
                'error': 'No request body provided',
                'message': 'Please provide provider_email, app_password, recipient_email, and from_name'
            }), 400
        
        provider_email = data.get('provider_email')
        app_password = data.get('app_password')
        recipient_email = data.get('recipient_email')
        from_name = data.get('from_name', 'Dulles Geotechnical')
        
        # Validate required fields
        if not provider_email:
            return jsonify({'error': 'provider_email is required'}), 400
        if not app_password:
            return jsonify({'error': 'app_password is required'}), 400
        if not recipient_email:
            return jsonify({'error': 'recipient_email is required'}), 400
        
        # Create test email
        msg = MIMEMultipart()
        msg['From'] = f"{from_name} <{provider_email}>"
        msg['To'] = recipient_email
        msg['Subject'] = "Test Email - Dulles Geotechnical Monitoring System"
        
        # Email body
        body = f"""
        <html>
        <head>
            <style>
                body {{ font-family: Arial, sans-serif; margin: 0; padding: 20px; background-color: #f5f5f5; }}
                .container {{ max-width: 600px; margin: 0 auto; background-color: white; border-radius: 8px; box-shadow: 0 2px 10px rgba(0,0,0,0.1); overflow: hidden; }}
                .header {{ background: linear-gradient(135deg, #0056d2 0%, #007bff 100%); color: white; padding: 30px 20px; text-align: center; }}
                .header h1 {{ margin: 0; font-size: 28px; font-weight: bold; }}
                .header p {{ margin: 10px 0 0 0; opacity: 0.9; font-size: 14px; }}
                .content {{ padding: 30px; }}
                .content h2 {{ color: #0056d2; margin-top: 0; }}
                .content p {{ line-height: 1.6; color: #495057; }}
                .info-box {{ background-color: #e7f3ff; border: 1px solid #b3d9ff; border-radius: 4px; padding: 15px; margin: 20px 0; }}
                .info-box p {{ margin: 5px 0; color: #0056d2; }}
                .success-badge {{ display: inline-block; background-color: #28a745; color: white; padding: 5px 15px; border-radius: 20px; font-size: 14px; font-weight: bold; }}
                .footer {{ background-color: #f8f9fa; padding: 20px; text-align: center; color: #6c757d; border-top: 1px solid #dee2e6; }}
                .footer p {{ margin: 5px 0; font-size: 12px; }}
                .company-info {{ font-weight: bold; color: #0056d2; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>✅ Test Email Successful!</h1>
                    <p>Dulles Geotechnical Monitoring System</p>
                </div>
                
                <div class="content">
                    <p><span class="success-badge">✓ SUCCESS</span></p>
                    
                    <h2>Email Configuration Test</h2>
                    <p>Congratulations! Your email configuration is working correctly.</p>
                    <p>This test email was sent successfully from the Dulles Geotechnical Monitoring System.</p>
                    
                    <div class="info-box">
                        <p><strong>Test Details:</strong></p>
                        <p>📧 <strong>From:</strong> {from_name}</p>
                        <p>📬 <strong>Sender Email:</strong> {provider_email}</p>
                        <p>📨 <strong>Recipient:</strong> {recipient_email}</p>
                        <p>🕒 <strong>Sent At:</strong> {datetime.now(pytz.timezone('US/Eastern')).strftime('%m-%d-%Y %I:%M:%S %p EST')}</p>
                    </div>
                    
                    <p>If you received this email, your SMTP configuration is set up correctly and ready to send alert notifications.</p>
                    
                    <p style="color: #28a745; font-weight: bold;">✓ Email system is operational</p>
                </div>
                
                <div class="footer">
                    <p><span class="company-info">Dulles Geotechnical</span> | Instrumentation Monitoring System</p>
                    <p>This is a test message to verify email functionality.</p>
                    <p>Please do not reply to this email.</p>
                </div>
            </div>
        </body>
        </html>
        """
        
        msg.attach(MIMEText(body, 'html'))
        
        print(f"Attempting to send test email...")
        print(f"From: {provider_email}")
        print(f"To: {recipient_email}")
        print(f"From Name: {from_name}")
        
        # Connect to Gmail SMTP server
        smtp_server = "smtp.gmail.com"
        smtp_port = 465
        
        server = smtplib.SMTP_SSL(smtp_server, smtp_port)
        print("SMTP SSL connection established")
        
        # Login with provided credentials
        server.login(provider_email, app_password)
        print("Login successful")
        
        # Send email
        server.sendmail(provider_email, recipient_email, msg.as_string())
        print("Email sent successfully")
        
        server.quit()
        
        return jsonify({
            'success': True,
            'message': 'Test email sent successfully!',
            'details': {
                'from': f"{from_name} <{provider_email}>",
                'to': recipient_email,
                'subject': 'Test Email - Dulles Geotechnical Monitoring System',
                'timestamp': datetime.now(timezone.utc).isoformat()
            }
        }), 200
        
    except smtplib.SMTPAuthenticationError as e:
        print(f'SMTP Authentication Error: {e}')
        return jsonify({
            'success': False,
            'error': 'SMTP Authentication Error',
            'message': 'Failed to authenticate with the email server. Please check your email and app password.',
            'details': str(e)
        }), 401
        
    except smtplib.SMTPException as e:
        print(f'SMTP Error: {e}')
        return jsonify({
            'success': False,
            'error': 'SMTP Error',
            'message': 'An error occurred while sending the email.',
            'details': str(e)
        }), 500
        
    except Exception as e:
        print(f'Failed to send test email: {e}')
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'error': 'Failed to send test email',
            'message': str(e)
        }), 500

@email_bp.route('/dgmts-static/payment-emails/status', methods=['POST', 'OPTIONS'])
def payment_emails_status():
    """
    Batch mail-delivery status for admin payments dashboard.

    Body: { "payment_ids": [40, 39, ...] }
    Returns: { "statuses": { "40": { overall, label, can_resend, emails, ... }, ... } }
    """
    if request.method == 'OPTIONS':
        return '', 200, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'content-type, authorization',
            'Access-Control-Allow-Methods': 'POST, OPTIONS'
        }
    try:
        data = request.get_json(silent=True) or {}
        payment_ids = data.get('payment_ids') or data.get('paymentIds') or []
        statuses = email_outbox_service.get_payment_email_status(payment_ids)
        # JSON keys as strings for frontend convenience
        return jsonify({
            'statuses': {str(k): v for k, v in statuses.items()},
            'error': None
        }), 200, {'Access-Control-Allow-Origin': '*'}
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'statuses': {}, 'error': str(e)}), 500, {
            'Access-Control-Allow-Origin': '*'
        }


@email_bp.route('/dgmts-static/payment-emails/resend', methods=['POST', 'OPTIONS'])
def payment_emails_resend():
    """
    Rebuild and resend payment emails for a payments.id row (admin dashboard).

    Body: { "payment_id": 40 }
    Always creates fresh outbox rows linked to that payment_id, then attempts
    inline send (scheduler retries on failure).
    """
    if request.method == 'OPTIONS':
        return '', 200, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'content-type, authorization',
            'Access-Control-Allow-Methods': 'POST, OPTIONS'
        }
    try:
        from flask import current_app

        data = request.get_json(silent=True) or {}
        payment_id = data.get('payment_id') or data.get('paymentId')
        try:
            payment_id = int(payment_id)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'payment_id is required'}), 400, {
                'Access-Control-Allow-Origin': '*'
            }

        payment = static_db.query_one(
            'SELECT * FROM payments WHERE id = %s', (payment_id,))
        if not payment:
            return jsonify({'success': False, 'error': f'Payment {payment_id} not found'}), 404, {
                'Access-Control-Allow-Origin': '*'
            }

        payment_data = email_outbox_service.payment_row_to_payment_data(payment)
        customer_email = payment_data.get('customerEmail')
        if not customer_email:
            return jsonify({
                'success': False,
                'error': 'Payment has no customer_email; cannot resend'
            }), 400, {'Access-Control-Allow-Origin': '*'}

        mail_request = {
            'type': 'payment',
            'email': customer_email,
            'paymentData': payment_data,
            'paymentId': payment_id,
        }

        with current_app.test_client() as client:
            response = client.post(
                '/api/dgmts-static/send-mail',
                json=mail_request,
                content_type='application/json'
            )
            body = response.get_json(silent=True) or {}

        statuses = email_outbox_service.get_payment_email_status([payment_id])
        status = statuses.get(payment_id)

        if response.status_code == 200 and body.get('success', True):
            return jsonify({
                'success': True,
                'message': body.get('message') or 'Payment emails resent',
                'details': body.get('details'),
                'status': status,
            }), 200, {'Access-Control-Allow-Origin': '*'}

        return jsonify({
            'success': False,
            'error': body.get('error') or body.get('message') or 'Resend failed',
            'details': body,
            'status': status,
        }), response.status_code if response.status_code >= 400 else 500, {
            'Access-Control-Allow-Origin': '*'
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500, {
            'Access-Control-Allow-Origin': '*'
        }


@email_bp.route('/test-payment-email', methods=['POST'])
def test_payment_email():
    """
    Test endpoint to send sample payment confirmation emails
    
    Request body (JSON):
    {
        "customerEmail": "test@example.com",
        "customerName": "John Doe",
        "invoiceNo": "INV-2024-001",
        "amount": 1500.00,
        "invoiceAmount": 1400.00,
        "serviceCharge": 100.00,
        "transactionId": "TXN-123456789",
        "paymentMethod": "Credit Card",
        "paymentNote": "Payment for geotechnical services"
    }
    """
    try:
        from flask import current_app
        
        # Get test data from request or use defaults
        data = request.get_json() or {}
        
        # Default test payment data
        test_payment_data = {
            'customerEmail': data.get('customerEmail', 'mahmerraza19@gmail.com'),
            'customerName': data.get('customerName', 'Test Customer'),
            'customerAddress': data.get('customerAddress', '123 Test Street, Test City, VA 20166'),
            'invoiceNo': data.get('invoiceNo', 'INV-TEST-001'),
            'amount': float(data.get('amount', 1500.00)),
            'invoiceAmount': float(data.get('invoiceAmount', 1400.00)),
            'serviceCharge': float(data.get('serviceCharge', 100.00)),
            'transactionId': data.get('transactionId', f'TXN-TEST-{datetime.now().strftime("%Y%m%d%H%M%S")}'),
            'paymentMethod': data.get('paymentMethod', 'Credit Card'),
            'paymentNote': data.get('paymentNote', 'Test payment for geotechnical monitoring services')
        }
        
        # SAFE BY DEFAULT: test emails go ONLY to the customer email.
        # The accounting team is included only with an explicit "sendToTeam": true.
        send_to_team = bool(data.get('sendToTeam', False))

        # Create the request payload for the send-mail endpoint
        mail_request = {
            'type': 'payment',
            'email': test_payment_data['customerEmail'],
            'paymentData': test_payment_data
        }
        if not send_to_team:
            mail_request['testRecipient'] = test_payment_data['customerEmail']
        
        print(f"Sending test payment email to: {test_payment_data['customerEmail']}")
        print(f"Payment amount: ${test_payment_data['amount']:.2f}")
        print(f"Invoice number: {test_payment_data['invoiceNo']}")
        
        # Make internal request to the send-mail endpoint using current_app
        with current_app.test_client() as client:
            response = client.post(
                '/api/dgmts-static/send-mail',
                json=mail_request,
                content_type='application/json'
            )
            
            if response.status_code == 200:
                if send_to_team:
                    recipients_info = {
                        'email1_PaymentProcessed': {
                            'to': ['thamid@dullesgeotechnical.com', 'accounting@dullesgeotechnical.com'],
                            'bcc': ['iaziz@dullesgeotechnical.com', 'qhaider@dullesgeotechnical.com', 'mhussaini@dullesgeotechnical.com']
                        },
                        'email2_PaymentConfirmation': {
                            'to': test_payment_data['customerEmail'],
                            'bcc': ["accounting@dullesgeotechnical.com", "iaziz@dullesgeotechnical.com", "qhaider@dullesgeotechnical.com", "thamid@dullesgeotechnical.com", "mhussaini@dullesgeotechnical.com"]
                        }
                    }
                else:
                    recipients_info = {
                        'testMode': True,
                        'allRecipientsOverriddenTo': test_payment_data['customerEmail'],
                        'note': 'No team/bcc recipients contacted. Pass "sendToTeam": true to include them.'
                    }
                return jsonify({
                    'success': True,
                    'message': 'Test payment emails sent successfully! (2 emails sent)',
                    'details': {
                        **recipients_info,
                        'invoiceNo': test_payment_data['invoiceNo'],
                        'amount': f"${test_payment_data['amount']:.2f}",
                        'transactionId': test_payment_data['transactionId']
                    }
                }), 200
            else:
                error_data = response.get_json() if response.get_json() else {'error': 'Unknown error'}
                return jsonify({
                    'success': False,
                    'error': 'Failed to send test payment email',
                    'details': error_data
                }), response.status_code
                
    except Exception as e:
        print(f"Failed to send test payment email: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'error': 'Failed to send test payment email',
            'message': str(e)
        }), 500