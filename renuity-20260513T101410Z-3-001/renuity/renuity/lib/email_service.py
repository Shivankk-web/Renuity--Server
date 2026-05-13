"""
Email service for sending call summaries
"""
import smtplib
import os
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta
import pytz
from email.mime.base import MIMEBase
from email import encoders

logger = logging.getLogger(__name__)

# SMTP Configuration
SMTP_SERVER = os.getenv('SMTP_SERVER', 'email-smtp.us-east-1.amazonaws.com')
SMTP_PORT = int(os.getenv('SMTP_PORT', '587'))
SMTP_USERNAME = os.getenv('SMTP_USERNAME', '')
SMTP_PASSWORD = os.getenv('SMTP_PASSWORD', '')
EMAIL_FROM = os.getenv('EMAIL_FROM', 'anything@ca.lyzr.app')
EMAIL_TO = os.getenv('EMAIL_TO', '')  # Comma-separated list
EMAIL_CC = os.getenv('EMAIL_CC', '')  # Comma-separated list (optional)
ESCALATION_EMAIL_TO = os.getenv('ESCALATION_EMAIL_TO', 'pranav.dherange@lyzr.ai')

def parse_email_list(email_string: str) -> list:
    """
    Parse comma-separated email string into list of valid emails
    
    Args:
        email_string: Comma-separated email addresses (e.g., "email1@test.com, email2@test.com")
    
    Returns:
        list: List of valid email addresses
    
    Examples:
        >>> parse_email_list("email1@test.com, email2@test.com")
        ['email1@test.com', 'email2@test.com']
        
        >>> parse_email_list("email1@test.com,email2@test.com,email3@test.com")
        ['email1@test.com', 'email2@test.com', 'email3@test.com']
    """
    if not email_string:
        return []
    
    # Split by comma and clean up whitespace
    emails = [email.strip() for email in email_string.split(',')]
    
    # Filter out empty strings and validate basic email format
    valid_emails = []
    for email in emails:
        if email and '@' in email and '.' in email:
            valid_emails.append(email)
        elif email:
            logger.warning(f"⚠️ Invalid email format: {email}")
    
    return valid_emails

def generate_calendar_invite(
    customer_name: str,
    customer_email: str,
    customer_phone: str,
    date: str,
    time: str,
    address: str,
    service_type: str,
    duration_minutes: int = 60
) -> str:
    """
    Generate .ics calendar invite file content
    
    Args:
        customer_name: Customer's name
        customer_email: Customer's email
        customer_phone: Customer's phone number
        date: Appointment date (YYYY-MM-DD)
        time: Appointment time (HH:MM)
        address: Full address
        service_type: Type of service
        duration_minutes: Duration in minutes (default 60)
    
    Returns:
        str: .ics file content
    """
    try:
        # Parse date and time
        appointment_datetime = datetime.strptime(f"{date} {time}", "%Y-%m-%d %H:%M")
        
        # Set timezone (adjust to your timezone)
        timezone = pytz.timezone('America/New_York')  # Change to your timezone
        start_time = timezone.localize(appointment_datetime)
        end_time = start_time + timedelta(minutes=duration_minutes)
        
        # Format for .ics file (UTC)
        start_utc = start_time.astimezone(pytz.utc)
        end_utc = end_time.astimezone(pytz.utc)
        
        dtstart = start_utc.strftime("%Y%m%dT%H%M%SZ")
        dtend = end_utc.strftime("%Y%m%dT%H%M%SZ")
        dtstamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
        
        # Create unique ID
        uid = f"{dtstamp}-{customer_phone.replace('+', '')}@renuity.com"
        
        # Create description
        description = f"""
Appointment Details:
- Customer: {customer_name}
- Phone: {customer_phone}
- Service: {service_type}
- Address: {address}

This is a free, no-obligation consultation. Our advisor will:
- Take measurements
- Show product samples
- Discuss options and styles
- Provide exact pricing locked for one year

If you need to reschedule, please call us at +1-814-485-8388.
""".strip()
        
        ics_description = description.replace('\n', '\\n')


        # Generate .ics content
        ics_content = f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Renuity//Appointment Booking//EN
CALSCALE:GREGORIAN
METHOD:REQUEST
BEGIN:VEVENT
UID:{uid}
DTSTAMP:{dtstamp}
DTSTART:{dtstart}
DTEND:{dtend}
SUMMARY:{service_type} Consultation - {customer_name}
DESCRIPTION: {ics_description}
LOCATION:{address}
STATUS:CONFIRMED
SEQUENCE:0
ORGANIZER;CN=Renuity:mailto:appointments@renuity.com
ATTENDEE;CN={customer_name};RSVP=TRUE:mailto:{customer_email}
BEGIN:VALARM
TRIGGER:-PT24H
ACTION:DISPLAY
DESCRIPTION:Reminder: Appointment tomorrow with Renuity
END:VALARM
BEGIN:VALARM
TRIGGER:-PT2H
ACTION:DISPLAY
DESCRIPTION:Reminder: Appointment in 2 hours with Renuity
END:VALARM
END:VEVENT
END:VCALENDAR"""
        
        return ics_content
        
    except Exception as e:
        logger.error(f"Error generating calendar invite: {e}")
        return None


def send_call_summary_email(
    call_sid: str,
    customer_name: str,
    phone_number: str,
    duration: str,
    summary: str,
    key_points: list,
    outcome: str,
    conversation_history: list = None,
    appointment_details: dict = None  # ⬅️ ADD THIS
) -> bool:
    """
    Send call summary email after call completion with optional calendar invite
    """
    try:
        if not SMTP_USERNAME or not SMTP_PASSWORD:
            logger.warning("⚠️ SMTP credentials not configured, skipping email")
            return False
        
        # ⬇️⬇️⬇️ UPDATED: Parse TO and CC recipients ⬇️⬇️⬇️
        to_recipients = parse_email_list(EMAIL_TO)
        cc_recipients = parse_email_list(EMAIL_CC)
        
        if not to_recipients:
            logger.warning("⚠️ No valid TO recipients configured, skipping email")
            return False
        
        logger.info(f"📧 Sending email to {len(to_recipients)} recipient(s): {', '.join(to_recipients)}")
        if cc_recipients:
            logger.info(f"📧 CC: {len(cc_recipients)} recipient(s): {', '.join(cc_recipients)}")
        logger.info(f"📧 From: {EMAIL_FROM}")
        
        # Create message
        msg = MIMEMultipart('mixed')
        msg['From'] = EMAIL_FROM
        msg['To'] = ', '.join(to_recipients)  # ⬅️ Join multiple TO recipients
        # ⬇️ Add CC header if CC recipients exist
        if cc_recipients:
            msg['Cc'] = ', '.join(cc_recipients)
        msg['Subject'] = f'Call Summary - {customer_name or "Unknown Customer"} - {datetime.now().strftime("%Y-%m-%d %H:%M")}'
        
        # Format key points as bullet list
        key_points_html = "".join([f"<li>{point}</li>" for point in key_points])
        
        # ⬇️ ADD APPOINTMENT SECTION TO EMAIL
        appointment_html = ""
        has_appointment = appointment_details and appointment_details.get('date') and appointment_details.get('time')
        
        if has_appointment:
            appt_date = appointment_details.get('date')
            appt_time = appointment_details.get('time')
            appt_address = appointment_details.get('address', 'Address to be confirmed')
            appt_service = appointment_details.get('service_type', 'Consultation')
            
            # Format date nicely
            try:
                date_obj = datetime.strptime(appt_date, "%Y-%m-%d")
                formatted_date = date_obj.strftime("%B %d, %Y")
            except:
                formatted_date = appt_date
            
            # Format time nicely
            try:
                time_obj = datetime.strptime(appt_time, "%H:%M")
                formatted_time = time_obj.strftime("%I:%M %p")
            except:
                formatted_time = appt_time
            
            appointment_html = f"""
            <div style="background: #dcfce7; padding: 20px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #16a34a;">
                <h3 style="margin-top: 0; color: #15803d;">📅 Appointment Scheduled</h3>
                <p style="margin: 10px 0;"><strong>Date:</strong> {formatted_date}</p>
                <p style="margin: 10px 0;"><strong>Time:</strong> {formatted_time}</p>
                <p style="margin: 10px 0;"><strong>Service:</strong> {appt_service}</p>
                <p style="margin: 10px 0;"><strong>Location:</strong> {appt_address}</p>
                <p style="margin: 15px 0 0 0; font-size: 0.875rem; color: #15803d;">
                    ✅ Calendar invite attached to this email
                </p>
            </div>
            """
        
        # Format conversation history
        conversation_html = ""
        if conversation_history and len(conversation_history) > 0:
            conversation_html = "<h3>Full Conversation:</h3><div style='background: #f5f5f5; padding: 15px; border-radius: 5px;'>"
            for msg_item in conversation_history:
                role = msg_item.get('role', 'unknown').upper()
                message = msg_item.get('message', '')
                role_color = '#2563eb' if role == 'ASSISTANT' else '#059669'
                conversation_html += f"<p><strong style='color: {role_color};'>{role}:</strong> {message}</p>"
            conversation_html += "</div>"
        
        # HTML Email body
        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <style>
                body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
                .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
                .header {{ background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 30px; border-radius: 10px 10px 0 0; }}
                .content {{ background: white; padding: 30px; border: 1px solid #e5e7eb; border-top: none; }}
                .info-row {{ display: flex; justify-content: space-between; padding: 10px 0; border-bottom: 1px solid #f3f4f6; }}
                .info-label {{ font-weight: bold; color: #6b7280; }}
                .info-value {{ color: #111827; }}
                .summary-box {{ background: #f0f9ff; padding: 20px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #3b82f6; }}
                .key-points {{ background: #f0fdf4; padding: 20px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #10b981; }}
                .outcome-box {{ background: #fef3c7; padding: 15px; border-radius: 8px; margin: 20px 0; border-left: 4px solid #f59e0b; }}
                ul {{ margin: 10px 0; padding-left: 20px; }}
                li {{ margin: 8px 0; }}
                .footer {{ background: #f9fafb; padding: 20px; text-align: center; border-radius: 0 0 10px 10px; border: 1px solid #e5e7eb; border-top: none; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1 style="margin: 0;">📞 Call Summary Report</h1>
                    <p style="margin: 10px 0 0 0; opacity: 0.9;">Renuity - Home Improvement Services</p>
                </div>
                
                <div class="content">
                    <h2 style="color: #1f2937; margin-top: 0;">Call Details</h2>
                    
                    <div class="info-row">
                        <span class="info-label">Customer Name:</span>
                        <span class="info-value">{customer_name or 'Unknown'}</span>
                    </div>
                    
                    <div class="info-row">
                        <span class="info-label">Phone Number:</span>
                        <span class="info-value">{phone_number or 'N/A'}</span>
                    </div>
                    
                    <div class="info-row">
                        <span class="info-label">Call Duration:</span>
                        <span class="info-value">{duration or 'Unknown'}</span>
                    </div>
                    
                    <div class="info-row">
                        <span class="info-label">Call ID:</span>
                        <span class="info-value" style="font-size: 0.875rem;">{call_sid}</span>
                    </div>
                    
                    <div class="info-row">
                        <span class="info-label">Date & Time:</span>
                        <span class="info-value">{datetime.now().strftime("%B %d, %Y at %I:%M %p")}</span>
                    </div>
                    
                    {appointment_html}
                    
                    <div class="summary-box">
                        <h3 style="margin-top: 0; color: #1e40af;">📋 Summary</h3>
                        <p style="margin: 0;">{summary}</p>
                    </div>
                    
                    <div class="key-points">
                        <h3 style="margin-top: 0; color: #047857;">🔑 Key Points Discussed</h3>
                        <ul style="margin: 0;">
                            {key_points_html}
                        </ul>
                    </div>
                    
                    <div class="outcome-box">
                        <h3 style="margin-top: 0; color: #d97706;">✅ Call Outcome</h3>
                        <p style="margin: 0; font-weight: 600;">{outcome}</p>
                    </div>
                    
                    {conversation_html}
                </div>
                
                <div class="footer">
                    <p style="margin: 0; color: #6b7280; font-size: 0.875rem;">
                        This is an automated report from Renuity Voice AI System<br>
                        For questions, contact: <a href="mailto:support@renuity.com">support@renuity.com</a>
                    </p>
                </div>
            </div>
        </body>
        </html>
        """
        
        # Attach HTML body
        msg_alternative = MIMEMultipart('alternative')
        msg_alternative.attach(MIMEText(html_body, 'html'))
        msg.attach(msg_alternative)
        
        # ⬇️ ADD CALENDAR INVITE ATTACHMENT
        if has_appointment:
            try:
                # Generate customer email (you can improve this logic)
                customer_email = EMAIL_TO  # Or generate from customer name
                
                ics_content = generate_calendar_invite(
                    customer_name=customer_name or "Customer",
                    customer_email=customer_email,
                    customer_phone=phone_number,
                    date=appointment_details['date'],
                    time=appointment_details['time'],
                    address=appointment_details.get('address', 'Address TBD'),
                    service_type=appointment_details.get('service_type', 'Consultation'),
                    duration_minutes=appointment_details.get('duration_minutes', 60)
                )
                
                if ics_content:
                    # Attach .ics file
                    ics_attachment = MIMEBase('text', 'calendar', method='REQUEST')
                    ics_attachment.set_payload(ics_content.encode('utf-8'))
                    encoders.encode_base64(ics_attachment)
                    ics_attachment.add_header('Content-Disposition', 'attachment', filename='appointment.ics')
                    ics_attachment.add_header('Content-Type', 'text/calendar; charset=UTF-8; method=REQUEST')
                    msg.attach(ics_attachment)
                    
                    logger.info(f"📅 Calendar invite attached to email")
            except Exception as e:
                logger.error(f"⚠️ Error attaching calendar invite: {e}")
                # Continue sending email without calendar invite
        
        logger.info(f"📧 Connecting to SMTP server: {SMTP_SERVER}:{SMTP_PORT}")
        
        # ⬇️⬇️⬇️ UPDATED: Send to all TO and CC recipients ⬇️⬇️⬇️
        all_recipients = to_recipients + cc_recipients
        
        # Send email
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()
            logger.info(f"📧 Logging in as: {SMTP_USERNAME}")
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            
            logger.info(f"📧 Sending message to {len(all_recipients)} recipient(s)")
            server.sendmail(EMAIL_FROM, all_recipients, msg.as_string())
        
        logger.info(f"✅ Call summary email sent to {EMAIL_TO} for call {call_sid}")
        return True
        
    except smtplib.SMTPRecipientsRefused as e:
        logger.error(f"❌ Recipient refused: {EMAIL_TO}")
        logger.error(f"   SMTP Error: {e}")
        return False
    except smtplib.SMTPAuthenticationError as e:
        logger.error(f"❌ SMTP Authentication failed")
        logger.error(f"   Username: {SMTP_USERNAME}")
        logger.error(f"   Error: {e}")
        return False
    except Exception as e:
        logger.error(f"❌ Error sending summary email: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return False


