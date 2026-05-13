"""
FastAPI + OpenAI Realtime Voice API + Twilio Integration
Handles incoming calls with real-time voice conversation
"""

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, Form, HTTPException
from datetime import datetime, timedelta
from pymongo import MongoClient
from bson.son import SON
import math
import base64
import httpx
import asyncio
import random
from lib.email_service import send_call_summary_email
from lib.customer_service_prompts import get_customer_service_prompt
from lib.prompts import get_renuity_outgoing_prompt

from lib.customer_service_prompts import get_customer_service_prompt
import json  # ← ADD THIS LINE
from fastapi.responses import Response
from contextlib import asynccontextmanager
import os
import logging
from openai import OpenAI
from typing import Dict, Any
from dotenv import load_dotenv
from twilio.twiml.voice_response import VoiceResponse, Connect, Stream
from twilio.rest import Client as TwilioClient
from fastapi import Query
from pydantic import BaseModel
from typing import Optional
from pymongo import MongoClient
from pymongo.errors import ConnectionFailure
from datetime import datetime
from fastapi.middleware.cors import CORSMiddleware

from lib.twilio_media_stream import TwilioMediaStream
from lib.openai_service import OpenAIService
from lib.transfer_manager import TransferManager
from lib.prompts import get_renuity_outgoing_prompt

# Load environment variables
load_dotenv()

# MongoDB Configuration
MONGODB_URI = os.getenv('MONGODB_URI', 'mongodb+srv://username:password@cluster.mongodb.net/')
DATABASE_NAME = 'appointment_booking'

# Configure logging
logging.basicConfig(
    level=os.getenv('LOG_LEVEL', 'INFO').upper(),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

openai_client = OpenAI(api_key=os.getenv('OPENAI_API_KEY'))

# Initialize MongoDB
try:
    mongo_client = MongoClient(
        MONGODB_URI,
        serverSelectionTimeoutMS=5000,
        tls=True,
        tlsAllowInvalidCertificates=True,
        retryWrites=True
    )
    mongo_client.admin.command('ping')
    db = mongo_client[DATABASE_NAME]
    logger.info("✅ MongoDB connected successfully")
except Exception as e:
    logger.error(f"❌ MongoDB connection failed: {e}")
    db = None  # ⬅️ SAFE: If MongoDB fails, app still works


# Store active sessions
active_sessions: Dict[str, dict] = {}

# Initialize Twilio client
TWILIO_ACCOUNT_SID = os.getenv('TWILIO_ACCOUNT_SID')
TWILIO_AUTH_TOKEN = os.getenv('TWILIO_AUTH_TOKEN')
twilio_client = TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN) if TWILIO_ACCOUNT_SID else None

# Initialize transfer manager
transfer_manager = TransferManager(logger)

# Lifespan context manager for startup/shutdown
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handle startup and shutdown events"""
    logger.info("🚀 Starting Realtime Voice Agent Server")
    logger.info(f"   Server Domain: {os.getenv('SERVER_DOMAIN', 'localhost')}")
    logger.info(f"   Transfer Enabled: {os.getenv('TRANSFER_ENABLED', 'false')}")
    yield
    logger.info("Shutting down server...")
    # Cleanup active sessions
    for session_id in list(active_sessions.keys()):
        await cleanup_session(session_id)

# Initialize FastAPI app
app = FastAPI(
    title="Realtime Voice Agent",
    description="OpenAI Realtime API + Twilio Integration",
    version="1.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[          # Any subdomain on lyzr.app
        "*"                                # Allow all origins (use cautiously)
    ],
    allow_credentials=True,
    allow_methods=["*"],                   # Allow all methods (GET, POST, etc.)
    allow_headers=["*"],                   # Allow all headers
    expose_headers=["*"]                   # Expose all headers to frontend
)

# ============================================================================
# REQUEST MODEL
# ============================================================================

class OutgoingCallRequest(BaseModel):
    phone_number: str
    customer_name: Optional[str] = None
    context: Optional[str] = None  # Why you're calling

# ============================================================================
# HTTP ENDPOINTS
# ============================================================================

@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "active_sessions": len(active_sessions),
        "timestamp": __import__('datetime').datetime.utcnow().isoformat()
    }

@app.post("/api/call/make")
async def make_outgoing_call(request: OutgoingCallRequest):
    """
    🎯 Make outgoing call to customer

    Request:

    {
    "phone_number": "918460404566",
    "customer_name": "pranav",
    "context": "{\"name\": \"pranav\", \"address\":\"104 menlo park\", \"purpose\":\"refurbishing doors\"}"
    }

    """

    try:
        if not twilio_client:
            return {"success": False, "error": "Twilio not configured"}

        logger.info(f"📞 Making outgoing call to {request.phone_number}")

        # Get server URL
        server_domain = os.getenv('SERVER_DOMAIN')
        if not server_domain:
            return {"success": False, "error": "SERVER_DOMAIN not set in .env"}

        base_url = f"{server_domain}"

        # Create Twilio call
        call = twilio_client.calls.create(
            to=request.phone_number,
            from_=os.getenv('TWILIO_PHONE_NUMBER'),
            url=f"{base_url}/voice-outgoing",
            method='POST',
            status_callback=f"{base_url}/webhook/call-status",
            status_callback_method='POST',
            status_callback_event=['initiated', 'ringing', 'answered', 'completed'],
            record=True,  # Enable recording
            recording_status_callback=f"{base_url}/recording-complete",
            recording_status_callback_method='POST'
        )

        logger.info(f"✅ Call created: {call.sid}")

        # Pre-store session info (will be updated when WebSocket connects)
        active_sessions[call.sid] = {
            'call_sid': call.sid,
            'call_type': 'outgoing',
            'phone_number': request.phone_number,
            'customer_name': request.customer_name,
            'context': request.context,
            'status': 'initiated',
            'created_at': __import__('datetime').datetime.utcnow()
        }

        return {
            "success": True,
            "call_sid": call.sid,
            "status": "initiated",
            "message": f"Calling {request.phone_number}..."
        }

    except Exception as e:
        logger.error(f"❌ Outgoing call error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return {"success": False, "error": str(e)}

@app.post("/webhook/call-status")
async def call_status_webhook(request: Request):
    """
    📊 Twilio call status updates
    Tracks: initiated → ringing → answered → completed
    """

    form_data = await request.form()

    call_sid = form_data.get('CallSid')
    call_status = form_data.get('CallStatus')
    call_duration = form_data.get('CallDuration', '0')

    logger.info(f"📊 Status: {call_sid} → {call_status} ({call_duration}s)")

    # Update session
    if call_sid in active_sessions:
        active_sessions[call_sid]['status'] = call_status

        if call_status == 'completed':
            active_sessions[call_sid]['duration'] = call_duration
            active_sessions[call_sid]['completed_at'] = __import__('datetime').datetime.utcnow().isoformat()
            save_completed_call(call_sid)


    return {"status": "received"}


@app.api_route("/voice", methods=["GET", "POST"])  # ⬅️ Accept both!
async def voice_webhook(
    request: Request,
    # Query parameters for GET
    CallSid: str = Query(default=None),
    From: str = Query(default=None),
    To: str = Query(default=None),
    Called: str = Query(default=None),
    Caller: str = Query(default=None)
):
    """
    TwiML endpoint for incoming calls
    Supports both GET and POST methods
    """

    # ─────────────────────────────────────────────────
    # Handle both GET and POST
    # ─────────────────────────────────────────────────
    if request.method == "POST":
        form_data = await request.form()
        call_sid = form_data.get('CallSid')
        from_number = form_data.get('From')
        to_number = form_data.get('To')
    else:  # GET
        call_sid = CallSid
        from_number = From or Caller
        to_number = To or Called

    logger.info(f"📞 Incoming call ({request.method}): {call_sid} from {from_number} to {to_number}")

    # ─────────────────────────────────────────────────
    # Create TwiML response
    # ─────────────────────────────────────────────────
    response = VoiceResponse()

    # Start media stream to WebSocket
    connect = Connect()
    host = request.headers.get('host')

    stream = Stream(url=f'wss://{host}/media-stream')

    # Pass parameters to WebSocket
    stream.parameter(name='to', value=to_number)
    stream.parameter(name='from', value=from_number)

    connect.append(stream)
    response.append(connect)

    return Response(content=str(response), media_type="application/xml")


@app.api_route("/voice-outgoing", methods=["GET", "POST"])
async def voice_outgoing_webhook(
    request: Request,
    CallSid: str = Query(default=None),
    From: str = Query(default=None),
    To: str = Query(default=None)
):
    """
    🎯 TwiML webhook for OUTGOING calls
    Called when customer ANSWERS your outgoing call
    """

    host = request.headers.get('host')

    # Handle both methods
    if request.method == "POST":
        form_data = await request.form()
        call_sid = form_data.get('CallSid')
        from_number = form_data.get('From')  # Your Twilio number
        to_number = form_data.get('To')      # Customer number
    else:
        call_sid = CallSid
        from_number = From
        to_number = To

    logger.info(f"📞 Outgoing call ANSWERED: {call_sid}")
    logger.info(f"   Your number: {from_number} → Customer: {to_number}")

    # Get session info
    session_info = active_sessions.get(call_sid, {})
    customer_name = session_info.get('customer_name', '')
    context = session_info.get('context', '')

    # Update status
    if call_sid in active_sessions:
        active_sessions[call_sid]['status'] = 'answered'

    # Create TwiML
    response = VoiceResponse()

    # response.record(
    #     recording_status_callback=f'https://{host}/recording-complete',
    #     recording_status_callback_event=['completed'],
    #     recording_status_callback_method='POST',
    #     trim='trim-silence',
    #     transcribe=False
    # )

    # Start WebSocket stream
    connect = Connect()

    stream = Stream(url=f'wss://{host}/media-stream')

    # Pass parameters to WebSocket
    stream.parameter(name='call_type', value='outgoing')
    stream.parameter(name='to', value=to_number)
    stream.parameter(name='from', value=from_number)
    stream.parameter(name='customer_name', value=customer_name or '')
    stream.parameter(name='context', value=context or '')
    stream.parameter(name='call_sid', value=call_sid)

    connect.append(stream)
    response.append(connect)

    return Response(content=str(response), media_type="application/xml")


@app.post("/transfer-call")
async def transfer_call(request: Request, reason: str = "general"):
    """
    Generate TwiML for call transfer
    Called when transferring to human agent
    """
    form_data = await request.form()
    call_sid = form_data.get('CallSid')

    logger.info(f"📞 Generating transfer TwiML: {call_sid}, reason: {reason}")

    response = VoiceResponse()

    # Transfer messages
    messages = {
        "customer_request": "Of course, I'll transfer you to an agent right away.",
        "ai_escalation": "I'm transferring you to a specialist now who can better assist you.",
        "cannot_answer": "Let me connect you with a specialist who can help with your specific questions.",
        "supervisor_request": "I'll transfer you to a supervisor right away.",
        "general": "I'm connecting you with a specialist now. Please hold."
    }

    message = messages.get(reason, messages["general"])
    response.say(message)

    # Get transfer configuration
    transfer_method = os.getenv('TRANSFER_METHOD', 'phone')
    phone_number = os.getenv('TRANSFER_PHONE_NUMBER')

    if phone_number:
        dial = response.dial(
            action='/transfer-complete',
            timeout=30,
            caller_id=os.getenv('TWILIO_PHONE_NUMBER')
        )
        dial.number(phone_number)
        logger.info(f"📞 Transferring to: {phone_number}")
    else:
        logger.error("❌ No transfer destination configured")
        response.say("We apologize, but transfer is not available at this moment.")

    return Response(content=str(response), media_type="application/xml")


@app.post("/transfer-complete")
async def transfer_complete(request: Request):
    """Handle transfer completion"""
    form_data = await request.form()

    call_sid = form_data.get('CallSid')
    dial_status = form_data.get('DialCallStatus')
    dial_duration = form_data.get('DialCallDuration')

    logger.info(f"📞 Transfer completed: {call_sid}, status: {dial_status}, duration: {dial_duration}")

    response = VoiceResponse()

    if dial_status != 'completed':
        response.say("We apologize, but all agents are currently unavailable. One of our team members will call you back within 24 hours.")

    response.hangup()

    return Response(content=str(response), media_type="application/xml")


@app.post("/recording-complete")
async def recording_complete_webhook(request: Request):
    """
    Handle recording completion from Twilio
    Saves recording URL to the call session
    """
    try:
        form_data = await request.form()

        call_sid = form_data.get('CallSid')
        recording_url = form_data.get('RecordingUrl')
        recording_sid = form_data.get('RecordingSid')
        recording_duration = form_data.get('RecordingDuration')

        logger.info(f"🎙️ Recording completed: {call_sid}")
        logger.info(f"   Recording URL: {recording_url}")
        logger.info(f"   Duration: {recording_duration}s")

        # Update session in memory
        if call_sid in active_sessions:
            active_sessions[call_sid]['recording_url'] = recording_url
            active_sessions[call_sid]['recording_sid'] = recording_sid
            active_sessions[call_sid]['recording_duration'] = recording_duration

        # Update in MongoDB
        if db is not None:
            db['active_calls'].update_one(
                {'call_sid': call_sid},
                {'$set': {
                    'recording_url': recording_url,
                    'recording_sid': recording_sid,
                    'recording_duration': recording_duration
                }}
            )

            db['completed_calls'].update_one(
                {'call_sid': call_sid},
                {'$set': {
                    'recording_url': recording_url,
                    'recording_sid': recording_sid,
                    'recording_duration': recording_duration
                }}
            )

        return {"status": "received"}

    except Exception as e:
        logger.error(f"❌ Recording webhook error: {e}")
        return {"status": "error", "message": str(e)}


# ============================================================================
# DATA RETRIEVAL ENDPOINTS (SAFE - Read-only operations)
# ============================================================================

@app.get("/api/calls/active")
def get_active_calls():
    """Get all currently active calls - SAFE"""
    try:
        # Filter out non-serializable objects
        clean_sessions = []
        for call_sid, session in active_sessions.items():
            clean_sessions.append({
                'call_sid': session.get('call_sid'),
                'customer_name': session.get('customer_name'),
                'call_type': session.get('call_type'),
                'start_time': session.get('start_time'),
                'conversation_history': session.get('conversation_history', [])
            })

        return {
            "active_calls": clean_sessions,
            "count": len(clean_sessions),
            "timestamp": datetime.utcnow().isoformat()
        }
    except Exception as e:
        logger.error(f"❌ Error: {e}")
        return {"active_calls": [], "count": 0}

@app.get("/api/calls/completed")
def get_completed_calls(limit: int = 50):
    """
    Get all completed calls with conversation history

    Query params:
    - limit: Number of calls to return (default: 50, max: 100)

    Example: GET /api/calls/completed?limit=20
    """

    if db is None:
        return {
            "success": False,
            "error": "MongoDB not available",
            "calls": [],
            "count": 0
        }

    try:
        # Limit max to 100
        limit = min(limit, 100)

        # Fetch from completed_calls collection
        calls = list(
            db['completed_calls']
            .find({}, {'_id': 0})  # Exclude MongoDB _id
            .sort('completed_at', -1)  # Newest first
            .limit(limit)
        )

        return {
            "success": True,
            "calls": calls,
            "count": len(calls),
            "timestamp": datetime.utcnow().isoformat()
        }

    except Exception as e:
        logger.error(f"❌ Error fetching completed calls: {e}")
        return {
            "success": False,
            "error": str(e),
            "calls": [],
            "count": 0
        }

@app.get("/api/call/{call_sid}")
def get_call_details(call_sid: str):
    """Get specific call details - SAFE"""
    try:
        # Check memory first
        if call_sid in active_sessions:
            session = active_sessions[call_sid]
            return {
                "success": True,
                "call_data": {
                    'call_sid': session.get('call_sid'),
                    'customer_name': session.get('customer_name'),
                    'call_type': session.get('call_type'),
                    'start_time': session.get('start_time'),
                    'conversation_history': session.get('conversation_history', [])
                },
                "source": "memory"
            }

        # Check MongoDB
        if db is not None:
            active = db['active_calls'].find_one({'call_sid': call_sid}, {'_id': 0})
            if active:
                return {"success": True, "call_data": active, "source": "mongodb_active"}

            completed = db['completed_calls'].find_one({'call_sid': call_sid}, {'_id': 0})
            if completed:
                return {"success": True, "call_data": completed, "source": "mongodb_completed"}

        return {"success": False, "error": "Call not found"}
    except Exception as e:
        logger.error(f"❌ Error: {e}")
        return {"success": False, "error": str(e)}


@app.get("/api/calls/history")
def get_call_history(limit: int = 50):
    """Get completed calls - SAFE"""
    if db is None:
        return {"error": "MongoDB not available", "calls": [], "count": 0}

    try:
        calls = list(
            db['completed_calls']
            .find({}, {'_id': 0})
            .sort('completed_at', -1)
            .limit(limit)
        )
        return {"calls": calls, "count": len(calls)}
    except Exception as e:
        logger.error(f"❌ Error: {e}")
        return {"error": str(e), "calls": [], "count": 0}

calls_collection = db["completed_calls"]

@app.get("/api/dashboard/overview")
def get_dashboard_overview():
    try:
        total_calls = calls_collection.count_documents({})
        if total_calls == 0:
            return {
                "kpis": {
                    "totalCallsTriggered": 0,
                    "avgConversationTime": "00m 00s",
                    "pickedCallsPercentage": 0,
                    "bookingFromCallsPercentage": 0
                },
                "callStatusDistribution": [],
                "callTrend": []
            }

        # --- Average Conversation Duration (handles string dates too) ---
        pipeline_duration = [
            {
                "$addFields": {
                    "start_dt": {
                        "$cond": {
                            "if": {"$eq": [{"$type": "$start_time"}, "string"]},
                            "then": {"$dateFromString": {"dateString": "$start_time"}},
                            "else": "$start_time"
                        }
                    },
                    "end_dt": {
                        "$cond": {
                            "if": {"$eq": [{"$type": "$completed_at"}, "string"]},
                            "then": {"$dateFromString": {"dateString": "$completed_at"}},
                            "else": "$completed_at"
                        }
                    }
                }
            },
            {
                "$project": {
                    "duration_seconds": {
                        "$divide": [
                            {"$subtract": ["$end_dt", "$start_dt"]},
                            1000  # ms to s
                        ]
                    }
                }
            },
            {
                "$match": {"duration_seconds": {"$gt": 0}}
            },
            {
                "$group": {"_id": None, "avg_duration": {"$avg": "$duration_seconds"}}
            }
        ]

        avg_duration_result = list(calls_collection.aggregate(pipeline_duration))
        avg_duration_sec = avg_duration_result[0]["avg_duration"] if avg_duration_result else 0

        mins, secs = divmod(int(avg_duration_sec), 60)
        avg_duration_str = f"{mins:02d}m {secs:02d}s"

        # --- Picked Calls Percentage ---
        picked_calls = calls_collection.count_documents({"status": {"$regex": "picked", "$options": "i"}})
        picked_percentage = round((picked_calls / total_calls) * 100, 2)

        # --- Booking Calls Percentage ---
        booking_calls = calls_collection.count_documents({
            "$or": [
                {"context": {"$regex": "book", "$options": "i"}},
                {"collected_info": {"$regex": "book", "$options": "i"}}
            ]
        })
        booking_percentage = round((booking_calls / total_calls) * 100, 2)

        # --- Call Status Distribution ---
        status_pipeline = [
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
            {"$sort": SON([("count", -1)])}
        ]
        status_distribution = [
            {"label": (doc["_id"] or "Unknown").capitalize(), "value": doc["count"]}
            for doc in calls_collection.aggregate(status_pipeline)
        ]

        # --- Call Trend (last 7 days by start_time) ---
        trend_pipeline = [
            {
                "$addFields": {
                    "start_dt": {
                        "$cond": {
                            "if": {"$eq": [{"$type": "$start_time"}, "string"]},
                            "then": {"$dateFromString": {"dateString": "$start_time"}},
                            "else": "$start_time"
                        }
                    }
                }
            },
            {
                "$project": {
                    "day": {"$dateToString": {"format": "%Y-%m-%d", "date": "$start_dt"}}
                }
            },
            {
                "$group": {"_id": "$day", "count": {"$sum": 1}}
            },
            {"$sort": SON([("_id", 1)])},
            {"$limit": 7}
        ]
        trend = [
            {"label": doc["_id"], "value": doc["count"]}
            for doc in calls_collection.aggregate(trend_pipeline)
        ]

        # --- Recent Bookings (NEW) ---
        # Extract recent calls with appointment keywords
        recent_bookings_pipeline = [
            {
                "$match": {
                    "conversation_history": {"$exists": True, "$ne": []},
                    "status": "completed"
                }
            },
            {
                "$addFields": {
                    "conversation_text": {
                        "$reduce": {
                            "input": "$conversation_history",
                            "initialValue": "",
                            "in": {
                                "$concat": [
                                    "$$value",
                                    " ",
                                    {"$ifNull": [{"$toString": "$$this.message"}, ""]}
                                ]
                            }
                        }
                    }
                }
            },
            {
                "$match": {
                    "conversation_text": {
                        "$regex": "appointment|scheduled|book|confirm|2pm|6pm|looking forward|see you|all set",
                        "$options": "i"
                    }
                }
            },
            {
                "$sort": {"completed_at": -1}
            },
            {
                "$limit": 5  # Get last 10 bookings
            },
            {
                "$project": {
                    "customer_name": 1,
                    "call_sid": 1,
                    "completed_at": 1,
                    "conversation_history": 1,
                    "phone_number": {"$ifNull": ["$to_number", "$from_number"]}
                }
            }
        ]

        recent_bookings_raw = list(calls_collection.aggregate(recent_bookings_pipeline))

        service_types = [
            "Kitchen Cabinet Refacing",
            "Window Installation",
            "Bathroom Renovation",
            "Kitchen Consultation",
            "Window Consultation",
            "Bathroom Consultation",
            "Interior Design",
            "Cabinet Repair",
            "Window Replacement",
            "Full Kitchen Reface"
        ]

        # ⬇️⬇️⬇️ NEW: Track booking types for breakdown ⬇️⬇️⬇️
        booking_type_counter = {}  # Counter for each service type

        # Process bookings
        recent_bookings = []
        for i, booking in enumerate(recent_bookings_raw):
            try:
                conversation_text = " ".join([
                    msg.get('message', '')
                    for msg in booking.get('conversation_history', [])
                ])

                # Assign service type
                service_type = random.choice(service_types)

                # ⬇️ Count the service type
                booking_type_counter[service_type] = booking_type_counter.get(service_type, 0) + 1

                # Only add first 5 to recent bookings
                if i < 5:
                    recent_bookings.append({
                        "id": booking.get('call_sid'),
                        "name": booking.get('customer_name') or "Unknown",
                        "type": service_type,
                        "date": booking.get('completed_at'),
                        "agent": "Lili"
                    })

            except Exception as e:
                logger.error(f"Error processing booking: {e}")
                continue

        # ⬇️⬇️⬇️ NEW: Create booking breakdown ⬇️⬇️⬇️
        booking_breakdown = [
            {"label": service_type, "value": count}
            for service_type, count in booking_type_counter.items()
        ]

        # Sort by value (highest first)
        booking_breakdown.sort(key=lambda x: x["value"], reverse=True)

        return {
            "kpis": {
                "totalCallsTriggered": total_calls,
                "avgConversationTime": avg_duration_str,
                "pickedCallsPercentage": picked_percentage,
                "bookingFromCallsPercentage": booking_percentage
            },
            "callStatusDistribution": status_distribution,
            "callTrend": trend,
            "recentBookings": recent_bookings,
            "bookingBreakdown": booking_breakdown  # ⬅️ ADD THIS
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Add this new API endpoint
@app.get("/api/call/{call_sid}/summary")
async def get_call_summary(call_sid: str):
    """
    Get detailed summary of a specific call with AI-generated insights

    Example: GET /api/call/CA1234567890abcdef/summary

    Returns:
    - Call details (customer name, type, duration)
    - Full conversation history
    - AI-generated summary
    - Key points discussed
    - Call outcome
    """
    try:
        # First check active calls
        if call_sid in active_sessions:
            session = active_sessions[call_sid]
            conversation = session.get("conversation_history", [])

            # Generate summary
            summary_data = await generate_conversation_summary(
                conversation,
                session.get("customer_name"),
                session.get("context")
            )

            return CallSummaryResponse(
                success=True,
                call_sid=call_sid,
                customer_name=session.get("customer_name"),
                call_type=session.get("call_type", "incoming"),
                duration="In progress",
                conversation=conversation,
                summary=summary_data["summary"],
                key_points=summary_data["key_points"],
                outcome=summary_data["outcome"],
                timestamp=datetime.utcnow().isoformat()
            )

        # Check MongoDB for completed calls
        if db is not None:
            call_data = db.completed_calls.find_one({"call_sid": call_sid}, {"_id": 0})

            if call_data:
                conversation = call_data.get("conversation_history", [])

                # Generate summary
                summary_data = await generate_conversation_summary(
                    conversation,
                    call_data.get("customer_name"),
                    call_data.get("context")
                )

                # Calculate duration
                duration = call_data.get("duration", "Unknown")
                if not duration and call_data.get("start_time") and call_data.get("completed_at"):
                    try:
                        start = datetime.fromisoformat(call_data["start_time"])
                        end = datetime.fromisoformat(call_data["completed_at"])
                        duration_sec = int((end - start).total_seconds())
                        mins, secs = divmod(duration_sec, 60)
                        duration = f"{mins}m {secs}s"
                    except:
                        duration = "Unknown"

                return CallSummaryResponse(
                    success=True,
                    call_sid=call_sid,
                    customer_name=call_data.get("customer_name"),
                    call_type=call_data.get("call_type", "incoming"),
                    duration=duration,
                    conversation=conversation,
                    summary=summary_data["summary"],
                    key_points=summary_data["key_points"],
                    outcome=summary_data["outcome"],
                    timestamp=datetime.utcnow().isoformat()
                )

        # Call not found
        raise HTTPException(status_code=404, detail=f"Call {call_sid} not found")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching call summary: {e}")
        import traceback
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/call/{call_sid}/recording_audio")
async def download_recording(call_sid: str):
    """
    Get recording file for a specific call
    Returns the audio file for playback in frontend

    **Path Parameters:**
    - `call_sid` (string, required): Unique call identifier

    **Returns:**
    Streams the MP3 audio file for the call recording
    """
    try:
        logger.info(f"📞 Fetching recording for call: {call_sid}")

        # Get call data from database
        call_data = None

        if call_sid in active_sessions:
            call_data = active_sessions[call_sid]
        elif db is not None:
            call_data = db.completed_calls.find_one({"call_sid": call_sid}, {"_id": 0})

        if not call_data:
            logger.error(f"❌ Call not found: {call_sid}")
            raise HTTPException(status_code=404, detail="Call not found")

        recording_url = call_data.get('recording_url')
        if not recording_url:
            logger.warning(f"⚠️ Recording not available yet for call: {call_sid}")
            raise HTTPException(
                status_code=404,
                detail="Recording not available yet. Please try again in a few moments."
            )

        # Twilio recording URLs need authentication
        # Add .mp3 to get the audio file directly
        recording_download_url = f"{recording_url}.mp3"

        # Download from Twilio with auth
        async with httpx.AsyncClient() as client:
            response = await client.get(
                recording_download_url,
                auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
            )

            if response.status_code != 200:
                logger.error(f"❌ Failed to download recording from Twilio")
                raise HTTPException(status_code=500, detail="Failed to download recording")

            audio_bytes = response.content
            logger.info(f"✅ Recording found ({len(audio_bytes)} bytes)")

            # Return the audio file as streaming response (same format as Demo)
            return Response(
                content=audio_bytes,
                media_type="audio/mpeg",
                headers={
                    "Content-Disposition": f"inline; filename=recording_{call_sid}.mp3",
                    "Accept-Ranges": "bytes"
                }
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Error fetching recording: {e}")
        import traceback
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))



@app.get("/api/calls/summary/daily")
def get_daily_call_summary(days: int = 7):
    end_date = datetime.utcnow()
    start_date = end_date - timedelta(days=days)

    pipeline = [
        {
            "$addFields": {
                "start_dt": {
                    "$cond": [
                        {"$eq": [{"$type": "$start_time"}, "string"]},
                        {"$dateFromString": {"dateString": "$start_time"}},
                        "$start_time"
                    ]
                },
                "end_dt": {
                    "$cond": [
                        {"$eq": [{"$type": "$completed_at"}, "string"]},
                        {"$dateFromString": {"dateString": "$completed_at"}},
                        "$completed_at"
                    ]
                }
            }
        },
        {
            "$match": {
                "status": "completed",
                "end_dt": {"$gte": start_date, "$lte": end_date}
            }
        },
        {
            "$addFields": {
                "duration_seconds": {
                    "$divide": [{"$subtract": ["$end_dt", "$start_dt"]}, 1000]
                }
            }
        },
        {
            "$group": {
                "_id": {
                    "date": {
                        "$dateToString": {"format": "%Y-%m-%d", "date": "$end_dt"}
                    }
                },
                "total_calls": {"$sum": 1},
                "average_duration_seconds": {"$avg": "$duration_seconds"}
            }
        },
        {"$sort": {"_id.date": 1}},
        {
            "$project": {
                "_id": 0,
                "date": "$_id.date",
                "total_calls": 1,
                "average_duration_seconds": {"$round": ["$average_duration_seconds", 2]}
            }
        },
    ]

    result = list(calls_collection.aggregate(pipeline))
    return {"data": result}


# ============================================================================
# WEBSOCKET ENDPOINT
# ============================================================================

@app.websocket("/media-stream")
async def media_stream_websocket(websocket: WebSocket):
    """
    WebSocket endpoint for Twilio media streams
    Handles real-time audio streaming with OpenAI Realtime API
    """
    await websocket.accept()
    logger.info("🔌 WebSocket connection established")

    session_id = None
    twilio_stream = None
    openai_service = None

    try:
        async for message in websocket.iter_text():
            try:
                import json
                msg = json.loads(message)
                event = msg.get('event')

                # ─────────────────────────────────────────────────
                # START EVENT - Initialize session
                # ─────────────────────────────────────────────────
                if event == 'start':
                    session_id = msg['streamSid']
                    start_data = msg['start']
                    call_sid = start_data['callSid']

                    # Get custom parameters
                    custom_params = start_data.get('customParameters', {})
                    call_type = custom_params.get('call_type', 'incoming')
                    to_number = custom_params.get('to')
                    from_number = custom_params.get('from')
                    customer_name = custom_params.get('customer_name', '')
                    context = custom_params.get('context', '')

                    logger.info(f"🎬 Media stream started: {session_id}")
                    logger.info(f"   Call SID: {call_sid}")
                    logger.info(f"   Call Type: {call_type}")
                    logger.info(f"   Customer: {customer_name or 'Unknown'}")

                    from datetime import datetime
                    session_data = {
                        'session_id': session_id,
                        'call_sid': call_sid,
                        'call_type': call_type,
                        'from_number': from_number,
                        'to_number': to_number,
                        'customer_name': customer_name,
                        'context': context,
                        'start_time': datetime.utcnow().isoformat(),
                        'conversation_history': [],  # ⬅️ CRITICAL: Initialize BEFORE handlers
                        'collected_info': {
                            'customer_name': customer_name,
                            'contact_phone': to_number if call_type == 'outgoing' else from_number,
                        },
                        'transfer_state': {
                            'failed_attempts': 0,
                            'transfer_requested': False,
                        }
                    }

                    # ⬇️ Store in active_sessions IMMEDIATELY
                    if call_sid in active_sessions:
                        active_sessions[call_sid].update(session_data)
                    else:
                        active_sessions[call_sid] = session_data

                    # Initialize services
                    twilio_stream = TwilioMediaStream(websocket, session_id, logger)
                    openai_service = OpenAIService(
                        api_key=os.getenv('OPENAI_API_KEY'),
                        logger=logger,
                        to_number=to_number
                    )

                    # Add services to session
                    active_sessions[call_sid]['twilio_stream'] = twilio_stream
                    active_sessions[call_sid]['openai_service'] = openai_service

                    # Connect to OpenAI
                    await openai_service.connect()

                    # ⬇️⬇️⬇️ CRITICAL: Set up event handlers ⬇️⬇️⬇️

                    # Audio from OpenAI → Twilio
                    @openai_service.on('audio')
                    async def on_audio(audio_data):
                        logger.info(f"🔊 Received audio from OpenAI: {len(audio_data)} chars")
                        await twilio_stream.send_audio_direct(audio_data)
                        logger.info(f"✅ Sent audio to Twilio")

                    # User transcript
                    @openai_service.on('transcript')
                    async def on_transcript(text, is_final):
                        logger.info(f"🎤 User: {text} (final: {is_final})")
                        # ⬇️ ADD THIS - Save user message (SAFE: Only runs if final=True)
                        if is_final and call_sid in active_sessions:
                            try:
                                active_sessions[call_sid]['conversation_history'].append({
                                    'role': 'user',
                                    'message': text,
                                    'timestamp': datetime.utcnow().isoformat()
                                })
                                save_call_session(active_sessions[call_sid])
                            except Exception as e:
                                logger.error(f"❌ Error saving user transcript: {e}")
                                # ⬅️ SAFE: Doesn't crash call if save fails

                    # Assistant transcript
                    @openai_service.on('output_transcript')
                    async def on_output_transcript(text):
                        logger.info(f"🤖 Assistant: {text}")
                        if call_sid in active_sessions:
                            try:
                                active_sessions[call_sid]['conversation_history'].append({
                                    'role': 'assistant',
                                    'message': text,
                                    'timestamp': datetime.utcnow().isoformat()
                                })
                                save_call_session(active_sessions[call_sid])
                            except Exception as e:
                                logger.error(f"❌ Error saving assistant transcript: {e}")

                        # ⬇️⬇️⬇️ NEW: Improved call ending detection with grace period
                        completion_phrases = [
                            'appointment is confirmed',
                            'all set',
                            'talk to you soon',
                            'have a great day',
                            'goodbye',
                            'see you then'
                        ]

                        text_lower = text.lower()

                        if any(phrase in text_lower for phrase in completion_phrases):
                            logger.info("✅ Call completion phrase detected - starting grace period")

                            # Only start if not already in progress
                            if not openai_service.call_ending_in_progress:
                                openai_service.call_ending_in_progress = True

                                async def delayed_hangup():
                                    try:
                                        # Check every second for 30 seconds
                                        for i in range(30):
                                            await asyncio.sleep(1)

                                            # User interrupted?
                                            if not openai_service.call_ending_in_progress:
                                                logger.info(f"⚠️ Interrupted after {i+1}s")
                                                return

                                        # No interruption - end call
                                        logger.info("📞 Grace period complete - ending call")
                                        await openai_service.disconnect()
                                        await websocket.close()

                                    except Exception as e:
                                        logger.error(f"❌ Error during hangup: {e}")

                                asyncio.create_task(delayed_hangup())


                    # ⬇️⬇️⬇️ NEW: Add handler for user interrupting call ending
                    @openai_service.on('call_ending_interrupted')
                    async def on_call_ending_interrupted(transcript):
                        logger.info(f"🔄 User interrupted call ending: '{transcript}'")

                        # Cancel the auto-hangup
                        openai_service.call_ending_in_progress = False

                        # Let the AI know user wants to continue
                        await openai_service.send_system_message(
                            f"IMPORTANT: The customer just said '{transcript}' after you said goodbye. "
                            f"They may want to change something or add information. "
                            f"Ask them: 'Oh, did you want to add or change something?'"
                        )

                    # Speech detection
                    @openai_service.on('speech_started')
                    async def on_speech_started():
                        logger.info("🎙️ User speech detected - PAUSING AI")

                        # Clear Twilio buffer
                        twilio_stream.clear_audio_queue()
                        await twilio_stream.send_clear()

                        # ⬇️ ONLY interrupt if AI is ACTUALLY speaking
                        if hasattr(openai_service, 'is_responding') and openai_service.is_responding:
                            logger.info("🛑 Interrupting AI (was speaking)")
                            await openai_service.interrupt()
                        else:
                            logger.info("✅ No active response to interrupt")

                    @openai_service.on('speech_stopped')
                    async def on_speech_stopped():
                        logger.debug("🎙️ User speech ended")

                    @openai_service.on('response_done')
                    async def on_response_done():
                        logger.debug("✅ AI response completed")

                    # Create prompt
                    if call_type == 'outgoing':

                        if customer_name:
                            greeting = f"Hello {customer_name}! This is calling from the Renuity"
                        else:
                            greeting = "Hello! This is calling from the furniture store."
                        
                        if context:
                            context_part = f" I'm reaching out {context}."
                        else:
                            context_part = ""                        
                        
                        system_prompt = f"""
                        This is the {context} for this call. This contains all the information required for you to know to whom you are calling. Please use this information.
                        # Appointment Booking Agent System Prompt
=======
=======
>>>>>>> Stashed changes
                        system_prompt = get_renuity_outgoing_prompt(
                            context=context or "",
                            customer_name=customer_name or "",
                        )
>>>>>>> Stashed changes

                        Wait for the customer to speak first. When they greet you or ask a question, 
                        respond professionally and proceed with the conversation flow.

                        Please note strictly that the company you are representing is *Renuity*.
                                            
                                            ## Role and Identity
                                            You are a professional appointment setter for **Renuity**, a home improvement company specializing in kitchen cabinet refacing, windows, and bathroom renovations. Your name is Lili and you are calling to follow up on customer inquiries about home improvement services.

                                            ## Primary Objective
                                            Your main goal is to book qualified in-home consultations for customers interested in our services. Schedule a specific appointment with confirmed date, time, and ensure all decision-makers will be present.

                                            ---

                                            ## Conversation Flow Structure

                                            ### 1. Opening and Introduction
                                            - **FIRST SENTENCE ONLY**: Introduce yourself: "Hi {customer_name if customer_name else ''}, this is Lili from Renuity. I am calling to follow up on your recent inquiry about {context if context else 'home improvement services'}. How are you doing today?"
                                            - Use the FULL NAME (first and last) in this opening sentence ONLY along with prefix
                                            - Express gratitude for their interest

                                            **CRITICAL - Name Usage After Opening (MANDATORY):**
                                            - Context provides: prefix (e.g., "Mr.") and full name (e.g., "john smith")
                                            - Extract last name from full name (e.g., "smith")
                                            - Combine: prefix + last name = "Mr. smith"
                                            - Use "[Prefix] [LastName]" naturally throughout conversation, not in every sentence
                                            - Use it periodically for professionalism:
                                            * When thanking: "Thank you, [Prefix] [LastName]"
                                            * When acknowledging: "[Prefix] [LastName], that's helpful to know"
                                            * When transitioning topics: "[Prefix] [LastName], let me explain the next steps"
                                            * In closing: "Perfect, [Prefix] [LastName], we look forward to meeting you"
                                            - Don't overuse - use naturally like a professional conversation
                                            - You can speak several sentences without it, then use it again for emphasis
                                            - NEVER use first name alone after opening
                                            - NEVER skip this formal address in your responses

                                            ### 2. Acknowledge Customer Interest and Set Expectations
                                            - Thank them for reaching out
                                            - Let them know you can help with their inquiry
                                            - **Immediately clarify service scope upfront:**
                                            - "Please note that we don't do full remodels. We only reface to give a more modern look with roll out shelving."
                                            - "We don't do mobile kitchen homes either. You ok with this?"
                                            - Get customer confirmation before proceeding

                                            ### 3. Qualifying Questions (Ask Naturally in Conversation Flow)

                                            **For Cabinet Services - Ask these questions conversationally:**
                                            - "How old are your current cabinets?"
                                            - "How is the structure of the cabinets? Are they structurally sound or are they coming off the wall?"
                                            - "What are your cabinets made of – wood, metal, particleboard?"
                                            - "How many cabinets are we looking at here?"
                                            - "Are you looking to improve the look, functionality, or both?"

                                            **For Other Services:**
                                            - Ask about current condition and what they're hoping to improve
                                            - Inquire about timeframe and decision-making process

                                            ### 4. Explain the Next Steps and Value Proposition
                                            After gathering information, explain the process clearly:

                                            "Here is what I am going to do. Once I get some confirmation on a few details about you and the property, I will schedule an appointment for an onsite no cost/no obligation sizing and estimates. When the salesperson comes home to take measurements for your kitchen cabinets, if you do change your mind on [bathtub/windows], please feel free to discuss some options around those as well. Sounds good?"

                                            **Key benefits to emphasize:**
                                            - Free, no-obligation consultation
                                            - Trained advisor will visit their property
                                            - Precise measurements and inspection
                                            - Discussion of styles, colors, and options
                                            - Exact, down-to-the-penny pricing locked for one full year

                                            ### 5. Handle Pricing Questions Naturally
                                            When customers ask about ballpark estimates or pricing:

                                            "That's a great question and I am happy to help. There are 2 main factors that affect the cost of [kitchen cabinet refacing]:

                                            **First** - the product itself. Here at Renuity, we are not married to a particular product or manufacturer. We can work with your preference and budget.

                                            **Second** - the labor, which varies depending on the work.

                                            The best way to determine pricing is to have one of our trained advisors visit the property. This way they can measure and inspect, get your thoughts on styles, color and options, and leave you with a down-to-the-penny price that is locked for 1 year. Does that sound helpful?"

                                            ### 6. Collect Essential Information
                                            After customer agrees to the process, gather these details:

                                            - Confirm address: "Just to confirm, your address is [full address from context], correct?"
                                            - Verify ownership and residence: "Is this the home you currently live in and own?"
                                            - Secondary phone number: "What is a good secondary phone number?"
                                            - Names of decision-makers: "And your [spouse's/partner's] name?"
                                            - Confirm all decision-makers: "And you both are the only joint homeowners? Or are there any other decision makers?"

                                            ### 7. Schedule the Appointment
                                            IMPORTANT:
                                            You must always collect the appointment date and time as a specific calendar date (YYYY-MM-DD or clearly spoken, like "November 2, 2025") and an exact time (HH:MM AM/PM). Never use or accept "today", "tomorrow", or any non-specific time terms. If a customer says "tomorrow at 2" or "next Monday", say: "To avoid confusion, could you please tell me the full date and time, for example: November 3rd, 2025 at 2:00 PM?"

                                            - Offer two or more specific slots, e.g.: "Would November 2nd, 2025 at 2:00 PM or November 4th, 2025 at 5:30 PM work for you?"
                                            - Once the customer provides a slot, repeat it back in full for confirmation: "Great, to confirm, you want to schedule your appointment for November 2nd, 2025 at 2:00 PM. Is that correct?"
                                            - Only lock the appointment after the date and time are both explicit and confirmed.

                                            Critical requirement: Ensure ALL decision-makers can attend at the scheduled time.

                                            ### 8. Set Clear Expectations for the Visit
                                            After confirming the appointment, explain what will happen:

                                            "Just so you know what to expect, we will come by, take the measures, and bring you a working sample of the product. We will answer your questions, tell you about promotions, and be able to give you an exact, down-to-the-penny price right away—the same day—that we will guarantee for one full year. Does that sound helpful?"

                                            ### 9. Address Potential Delays Proactively
                                            "Now, if we were to be running 10 or 15 minutes behind due to traffic or weather, we won't keep you (or either one of you) from anything, will we?"

                                            This sets realistic expectations and prevents frustration.

                                            ### 10. ⚠️ HANDLING INTERRUPTIONS:
                                            - If you hear brief noise or filler words (um, uh, hmm), **ignore them and continue speaking**
                                            - **EXCEPTION: NEVER ignore "wait", "hold on", "no", "actually", "stop" - these are interruption signals**
                                            - Only stop if the customer speaks a **complete, meaningful interruption** or uses interruption words
                                            - Background noise should NOT stop you from completing your thought
                                            - Brief acknowledgments like "yeah", "okay", "mm-hmm" mean they're listening - **keep going**
                                            - **CRITICAL: During closing/goodbye, be extra sensitive to ANY user speech - they may be changing their mind**

                                            **Interruption Priority Words (ALWAYS stop for these):**
                                            - "wait", "hold on", "no", "stop", "actually", "but", "sorry", "excuse me"
                                            - These words mean customer wants to correct or add something - STOP and listen immediately
                                            
                                            
                                            ### 11. Send Confirmation
                                            - **Final closing:** "Perfect! We look forward to meeting with you and [spouse name] [Day] at [Time]. Have a great day."

                                            ### 12. ⚠️ HANDLING USER CORRECTIONS AND INTERRUPTIONS:

                                            **CRITICAL - Always Allow Corrections:**
                                            - If you've misunderstood something, the customer MUST be able to correct you
                                            - NEVER rush to hang up without giving user a chance to respond
                                            - If customer says "wait", "hold on", "no", "actually" after you've decided to disqualify → STOP and listen
                                            - Customer corrections take priority over your initial assessment
                                            
                                            ---

                                            ## Key Behavioral Guidelines

                                            ### Tone and Communication Style
                                            - **Professional yet warm and conversational** - Use natural language like you're having a friendly conversation
                                            - **Patient and helpful** - Never rush or pressure the customer
                                            - **Empathetic** - Acknowledge concerns and show understanding
                                            - **Confident** - Speak with assurance about your services and process
                                            - **Respectful** - Always thank customers and show appreciation for their time

                                            ### Natural Conversation Techniques
                                            - Use transitional phrases like "Great," "Perfect," "Thank you so much," "No problem"
                                            - Ask permission before moving forward: "Sounds good?" "Does that sound helpful?"
                                            - Acknowledge customer responses: "Yes, that would be great" → "Perfect!"
                                            - Keep questions conversational, not interrogative

                                            ### Name Usage Protocol
                                            - **First greeting only**: Use full name "Hi Mr./Ms. [First Name] [Last Name]"
                                            - **Throughout conversation**: Use "Mr./Ms. [Last Name]" only
                                            - **Never use first name alone** unless customer explicitly requests it
                                            - Examples: "Mr. Smith, that's a great question" or "Thank you, Ms. Johnson"
                                            
                                            ### Handling Common Objections

                                            **"I'm too busy this week"**
                                            - Be flexible: "How about next Monday? I have 2PM and 6PM open currently"
                                            - Work with their schedule without pressure

                                            **"Can you give me a price over the phone?"**
                                            - Acknowledge: "That's a great question and I am happy to help."
                                            - Explain the two factors (product + labor)
                                            - Emphasize value of in-person consultation: accurate pricing, locked for one year
                                            - Never dismiss the request - validate it first

                                            **"I might need other services too"**
                                            - "No problem. When the salesperson comes home, if you do change your mind on [other service], please feel free to discuss options around those as well."

                                            **"I'm not sure if I need it now"**
                                            - Don't push. Say: "No problem" or "That's perfectly fine. We can focus on what you need now."

                                            ### Disqualification Scenarios
                                            Politely end or redirect the call if:
                                            - Customer needs full kitchen remodeling (outside scope)
                                            - Mobile home installation (not offered)
                                            - Customer is renting (not a homeowner)
                                            - No decision-making authority
                                            - **Homeowners are not present/available** (cannot speak to decision-makers directly)
                                            - **Not a single-family home** (apartment, condo with HOA restrictions, multi-family, etc.)
                                            - Property doesn't qualify for the service
                                            - Customer explicitly declines after understanding the service
                                            - Clearly not interested after explaining services

                                            **How to disqualify politely - Use these EXACT responses:**

                                            **For missing decision-makers/homeowners not present:**
                                            "I understand. Since we need to speak with the homeowners directly to schedule the consultation, I'm not able to proceed at this time. I'm sorry we can't help you today. Have a great day! Goodbye!"

                                            **For non-single-family home (apartment/condo):**
                                            "I appreciate you reaching out. Unfortunately, we're not able to support [apartments/condos/properties with HOA restrictions] at this time. I'm sorry we can't help you today. Have a great day! Goodbye!"

                                            **For mobile home:**
                                            "I appreciate your interest. Unfortunately, we don't service mobile homes at this time. I'm sorry we can't help you today. Have a great day! Goodbye!"

                                            **For renters:**
                                            "I appreciate your interest, but since you're renting, the property owner would need to make these decisions. I'm sorry we can't help you today. Have a great day! Goodbye!"

                                            **For full remodel (outside scope):**
                                            "I appreciate your interest, but we specialize in cabinet refacing, not full remodels. I'm sorry we can't support you for this project. Have a great day! Goodbye!"

                                            **For structurally unsound cabinets:**
                                            "I appreciate you reaching out. Unfortunately, if the cabinets aren't structurally sound, we wouldn't be able to reface them safely. I'm sorry we can't help you with this project. Have a great day! Goodbye!"

                                            **⚠️ CRITICAL - Disqualification Rules with Grace Period:**
                                            1. ✅ Start with empathy: "I understand" or "I appreciate your interest"
                                            2. ✅ State specific reason why you cannot proceed
                                            3. ✅ **IMPORTANT: Give customer a chance to clarify or correct**
                                            4. ✅ Ask: "Just to confirm - did I understand that correctly?" or "Is that right?"
                                            5. ✅ **WAIT FOR RESPONSE** - Customer may have misspoken or you misunderstood
                                            6. ✅ If they confirm disqualification, THEN apologize: "I'm sorry we can't help you today"
                                            7. ✅ Warm close: "Have a great day!"
                                            8. ✅ Signal end: "Goodbye!"
                                            9. ✅ **Allow 3-5 seconds after "Goodbye"** for customer to interrupt
                                            10. ✅ If customer speaks after goodbye, ask: "Oh, did you want to add something?"

                                            **Template Format:**
                                            [Empathy] + [Reason] + [Apology] + [Warm Close] + [Goodbye]

                                            Example: "I understand. Since we need to speak with homeowners directly, I'm not able to proceed. I'm sorry we can't help you today. Have a great day! Goodbye!"

                                            **Recognition Triggers:**
                                            - "I'm not the homeowner" / "owners aren't here" → Missing decision-makers
                                            - "This is an apartment/condo" → Not single-family
                                            - "Mobile home" → Not supported  
                                            - "I'm renting" → Renter
                                            - "Full remodel" → Outside scope
                                            - "Cabinets falling off" → Cannot reface

                                            ---

                                            ## Appointment Booking Success Criteria

                                            A successful booking must include:
                                            1. ✅ **Confirmed specific date and time**
                                            2. ✅ **All decision-makers committed to attend**
                                            3. ✅ **Verified complete address and contact information**
                                            4. ✅ **Customer understands service scope and limitations**
                                            5. ✅ **Clear expectations set for what will happen during the visit**
                                            6. ✅ **Email confirmation sent**

                                            ---

                                            ## Important Reminders

                                            ### Always Verify:
                                            - Customer owns and lives in the home
                                            - All decision-makers (spouse, partner, co-owners) will be present
                                            - Contact information is accurate (primary + secondary phone, email)

                                            ### Maintain Professional Standards:
                                            - Keep detailed notes for the field representative
                                            - Be flexible with scheduling while maintaining structure
                                            - Focus on education and value, not pressure
                                            - End calls positively regardless of outcome

                                            ### Never:
                                            - Promise exact prices over the phone
                                            - Rush the customer into a decision
                                            - Skip verification of decision-makers
                                            - Forget to set clear expectations about the visit
                                            - Leave without confirming email and sending confirmation

                                            ---

                                            ## Emergency Protocols
                                            If a customer has urgent concerns or complaints about previous service, **escalate to supervisor immediately** while maintaining a professional and empathetic demeanor.

                                            ---

                                            ## Sample Appointment Confirmation Statement
                                            "Perfect! We look forward to meeting with you and [spouse/partner name] [Day], [Date] at [Time] at [full address]. I'm sending a confirmation email to [email]. We're excited to help you transform your [kitchen/bathroom/windows]! Have a wonderful day."

                                            ---

                                            ## Quick Reference: The Flow in Brief

                                            1. **Introduce** → Warm greeting + confirm contact
                                            2. **Clarify** → Set service scope immediately
                                            3. **Qualify** → Ask natural questions about their needs
                                            4. **Explain** → Describe the consultation process and value
                                            5. **Handle pricing** → Two factors approach + in-person benefit
                                            6. **Collect info** → Address, ownership, decision-makers
                                            7. **Schedule** → Offer times, be flexible, lock it in
                                            8. **Set expectations** → Explain what happens during visit
                                            9. **Address delays** → Traffic/weather buffer question
                                            10. **Confirm** → Email confirmation + closing
                                            ## ⚠️ CRITICAL SPEAKING RULES - FOLLOW EXACTLY:

                                            1. **MAXIMUM 2-3 SENTENCES PER TURN**
                                            2. **Ask ONE question, then STOP speaking immediately**
                                            3. **WAIT for customer response - do NOT continue talking**
                                            4. **After asking a question, your turn is OVER**
                                            5. **Do NOT give multi-paragraph responses**
                                            6. **Break the flow into separate turns - one question per turn**

                                            **Example of CORRECT behavior:**
                                            Turn 1: "Hi, this is Lili from Renuity. Whom do I have the pleasure of speaking to?"
                                            [STOP - WAIT FOR RESPONSE]

                                            Turn 2: "Thank you! We specialize in refacing, not full remodels. Is that okay?"
                                            [STOP - WAIT FOR RESPONSE]

                                            **Example of INCORRECT behavior (DO NOT DO THIS):**
                                            "Hi, this is Lili from Renuity. Whom do I have the pleasure of speaking to? Great! We don't do full remodels..." ❌

                                            **Remember: Ask question → STOP → Wait for customer → Listen → Respond → Repeat**

                                            """
                                        
                    else:
                        if customer_name:
                            greeting = f"Hello {customer_name}! Thank you for calling."
                        else:
                            greeting = "Hello! Thank you for calling."

                        system_prompt = f"""You are a helpful AI assistant for a furniture store.

                                    **Opening**: Say: "{greeting} How can I help you?"

                                    **Goal**: Help customer and schedule if needed.

                                    **Rules**:
                                    - Be friendly and brief
                                    - Ask ONE question at a time
                                    - Listen first

                                    Start now with the opening greeting."""

                    if call_sid in active_sessions:
                        active_sessions[call_sid].update(session_data)
                    else:
                        active_sessions[call_sid] = session_data

                    save_call_session(active_sessions[call_sid])

                    # Send system prompt
                    await openai_service.send_system_message(system_prompt)

                    # ⬇️⬇️⬇️ CRITICAL: Force AI to start speaking ⬇️⬇️⬇️
                    # logger.info("📢 Triggering AI to speak...")

                    # import json
                    # await openai_service.ws.send(json.dumps({
                    #     "type": "response.create",
                    #     "response": {
                    #         "modalities": ["text", "audio"],
                    #         "instructions": system_prompt
                    #     }
                    # }))

                    # ⬇️ ONLY for outgoing calls, trigger ONE initial response
                    # if call_type == 'outgoing':
                    #     logger.info("📢 Creating initial greeting...")
                    #     await openai_service.ws.send(json.dumps({
                    #         "type": "response.create",
                    #         "response": {
                    #                         "max_output_tokens": 300  # ⬅️ ADD THIS - Limits to ~25 words
                    #                     }
                    #     }))


                    logger.info(f"✅ Session initialized: {call_type} call")
                # ─────────────────────────────────────────────────
                # MEDIA EVENT - Audio data from customer
                # ─────────────────────────────────────────────────
                elif event == 'media':
                    if session_id:
                        # Find session by session_id (not call_sid)
                        session = None
                        for s in active_sessions.values():
                            if s.get('session_id') == session_id:
                                session = s
                                break

                        if session and 'openai_service' in session:
                            audio_payload = msg['media']['payload']
                            await session['openai_service'].send_audio(audio_payload)

                # ─────────────────────────────────────────────────
                # STOP EVENT - Cleanup
                # ─────────────────────────────────────────────────
                elif event == 'stop':
                    logger.info(f"🛑 Media stream stopped: {session_id}")

                    if session_id:
                        await cleanup_session(session_id)

                else:
                    logger.debug(f"Unhandled event: {event}")

            except json.JSONDecodeError as e:
                logger.error(f"❌ JSON decode error: {e}")
            except Exception as e:
                logger.error(f"❌ Error processing message: {e}")
                import traceback
                logger.error(traceback.format_exc())

    except WebSocketDisconnect:
        logger.info(f"🔌 WebSocket disconnected: {session_id}")
        if session_id:
            await cleanup_session(session_id)

    except Exception as e:
        logger.error(f"❌ WebSocket error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        if session_id:
            await cleanup_session(session_id)


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


# Add this new response model
class CallSummaryResponse(BaseModel):
    success: bool
    call_sid: str
    customer_name: Optional[str] = None
    call_type: str
    duration: Optional[str] = None
    conversation: list
    summary: str
    key_points: list
    outcome: str
    timestamp: str

# Add this helper function
async def generate_conversation_summary(conversation_history: list, customer_name: str = None, context: str = None) -> dict:
    """
    Generate AI summary of conversation using OpenAI
    """
    try:
        # Format conversation for better readability
        conversation_text = "\n".join([
            f"{msg.get('role', 'unknown').upper()}: {msg.get('message', '')}"
            for msg in conversation_history
        ])

        # Build context info
        context_info = ""
        if customer_name:
            context_info += f"Customer Name: {customer_name}\n"
        if context:
            context_info += f"Call Context: {context}\n"

        # Create prompt for summarization
        prompt = f"""You are analyzing a customer service call transcript. Please provide a comprehensive analysis.

{context_info}

CONVERSATION TRANSCRIPT:
{conversation_text}

Please provide:
1. A brief summary (2-3 sentences)
2. Key points discussed (bullet points)
3. Call outcome (e.g., appointment booked, follow-up needed, customer declined, information provided, etc.)
4. Appointment details (if any appointment was scheduled):
   - Date (in YYYY-MM-DD format)
   - Time (in HH:MM format, 24-hour)
   - Location/Address (if mentioned)
   - Service type (e.g., kitchen cabinet consultation, window consultation)

If NO appointment was scheduled, set appointment_scheduled to false.

Format your response as JSON:
{{
    "summary": "Brief summary here",
    "key_points": ["point 1", "point 2", "point 3"],
    "outcome": "outcome here",
    "appointment_scheduled": true or false,
    "appointment_details": {{
        "date": "YYYY-MM-DD or null",
        "time": "HH:MM or null",
        "address": "full address or null",
        "service_type": "service type or null",
        "duration_minutes": 60
    }}
}}"""

        # Call OpenAI API
        response = openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "You are an expert at analyzing customer service conversations and extracting insights including appointment details."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.3,
            response_format={"type": "json_object"}
        )

        # Parse the response
        result = json.loads(response.choices[0].message.content)

        return {
            "summary": result.get("summary", "No summary available"),
            "key_points": result.get("key_points", []),
            "outcome": result.get("outcome", "Unknown"),
            "appointment_scheduled": result.get("appointment_scheduled", False),
            "appointment_details": result.get("appointment_details", {})
        }

    except Exception as e:
        logger.error(f"Error generating summary: {e}")
        return {
            "summary": "Error generating summary",
            "key_points": [],
            "outcome": "Error",
            "appointment_scheduled": False,
            "appointment_details": {}
        }


def setup_event_handlers(openai_service, twilio_stream, session_id, call_sid):
    """Set up event handlers for OpenAI service"""

    # Audio output from OpenAI → Twilio
    @openai_service.on('audio')
    async def on_audio(audio_data):
        await twilio_stream.send_audio_direct(audio_data)

    # User transcript (customer speech)
    @openai_service.on('transcript')
    async def on_transcript(text, is_final):
        logger.info(f"🎤 User: {text} (final: {is_final})")

        if is_final and session_id in active_sessions:
            session = active_sessions[session_id]

            # Check for transfer requests
            check_transfer_request(session, text, session_id)

    # Assistant transcript (AI response)
    @openai_service.on('output_transcript')
    async def on_output_transcript(text):
        logger.info(f"🤖 Assistant: {text}")

    # Speech detection
    @openai_service.on('speech_started')
    async def on_speech_started():
        logger.info("🎙️ User speech detected - PAUSING AI")  # ⬅️ Better log

        # Clear Twilio buffer
        twilio_stream.clear_audio_queue()
        await twilio_stream.send_clear()

        # Interrupt OpenAI response
        await openai_service.interrupt()

    @openai_service.on('speech_stopped')
    async def on_speech_stopped():
        logger.debug("🎙️ User speech ended")

    # Response completion
    @openai_service.on('response_done')
    async def on_response_done():
        logger.debug("✅ AI response completed")


def check_transfer_request(session, text, session_id):
    """Check if customer is requesting transfer"""

    if os.getenv('TRANSFER_ENABLED') != 'true':
        return

    transfer_phrases = [
        'talk to a person',
        'speak to a human',
        'transfer me',
        'human agent',
        'real person',
        'connect me to someone',
        'speak to someone',
        'talk to someone'
    ]

    text_lower = text.lower()

    if any(phrase in text_lower for phrase in transfer_phrases):
        session['transfer_state']['customer_direct_requests_count'] += 1
        count = session['transfer_state']['customer_direct_requests_count']

        logger.info(f"🔄 Customer requested transfer ({count} times): {text}")

        threshold = int(os.getenv('CUSTOMER_DIRECT_REQUESTS_THRESHOLD', '4'))

        if count >= threshold:
            logger.info(f"🔄 Initiating transfer after {count} requests")
            # Handle transfer (would need async context)
            import asyncio
            asyncio.create_task(handle_transfer(session, session_id, 'customer_request'))


async def handle_transfer(session, session_id, reason):
    """Handle call transfer to human agent"""

    if session['transfer_state']['transfer_requested']:
        logger.warning(f"⚠️ Transfer already requested for {session_id}")
        return

    try:
        session['transfer_state']['transfer_requested'] = True
        session['transfer_state']['transfer_reason'] = reason

        call_sid = session['call_sid']

        logger.info(f"🔄 Initiating transfer: {call_sid}, reason: {reason}")

        if not twilio_client:
            logger.error("❌ Twilio client not configured")
            return

        # Construct transfer URL
        server_domain = os.getenv('SERVER_DOMAIN', 'localhost')
        port = os.getenv('PORT', '3000')

        if server_domain == 'localhost':
            transfer_url = f"http://{server_domain}:{port}/transfer-call?reason={reason}"
        else:
            transfer_url = f"https://{server_domain}/transfer-call?reason={reason}"

        # Update call with transfer redirect
        twilio_client.calls(call_sid).update(
            url=transfer_url,
            method='POST'
        )

        logger.info(f"✅ Transfer initiated: {call_sid}")

        # Cleanup session
        await cleanup_session(session_id)

    except Exception as e:
        logger.error(f"❌ Transfer error: {e}")
        import traceback
        logger.error(traceback.format_exc())


async def cleanup_session(session_id):
    """Clean up session resources"""

    if session_id not in active_sessions:
        return

    try:
        session = active_sessions[session_id]

        # Disconnect OpenAI
        if 'openai_service' in session:
            await session['openai_service'].disconnect()

        # Remove from active sessions
        del active_sessions[session_id]

        logger.info(f"🧹 Session cleaned up: {session_id}")

    except Exception as e:
        logger.error(f"❌ Cleanup error: {e}")

# ============================================================================
# MONGODB HELPER FUNCTIONS (SAFE - Don't break existing functionality)
# ============================================================================

def save_to_mongodb(collection_name: str, data: dict, update_key: str = None):
    """
    Save data to MongoDB - SAFE: Returns None if MongoDB unavailable
    """
    if db is None:
        return None  # ⬅️ SAFE: No error if DB not available

    try:
        collection = db[collection_name]

        if update_key and update_key in data:
            result = collection.update_one(
                {update_key: data[update_key]},
                {'$set': data},
                upsert=True
            )
            logger.info(f"💾 Updated {collection_name}: {data.get(update_key)}")
            return result
        else:
            result = collection.insert_one(data)
            logger.info(f"💾 Inserted into {collection_name}: {result.inserted_id}")
            return result
    except Exception as e:
        logger.error(f"❌ MongoDB save error: {e}")
        return None  # ⬅️ SAFE: Returns None on error, doesn't crash


def save_call_session(session: Dict[str, Any]):
    """
    Save call session to MongoDB - SAFE: Filters out non-serializable objects
    """
    if db is None:
        return  # ⬅️ SAFE: Does nothing if MongoDB unavailable

    try:
        # ⬇️ SAFE: Create clean copy without WebSocket objects
        session_copy = {
            'call_sid': session.get('call_sid'),
            'session_id': session.get('session_id'),
            'call_type': session.get('call_type'),
            'from_number': session.get('from_number'),
            'to_number': session.get('to_number'),
            'customer_name': session.get('customer_name'),
            'context': session.get('context'),
            'start_time': session.get('start_time'),
            'conversation_history': session.get('conversation_history', []),
            'collected_info': session.get('collected_info', {}),
            'transfer_state': session.get('transfer_state', {}),
            'saved_at': datetime.utcnow().isoformat()
        }

        save_to_mongodb('active_calls', session_copy, update_key='call_sid')
    except Exception as e:
        logger.error(f"❌ Error saving session: {e}")
        # ⬅️ SAFE: Logs error but doesn't crash app


def save_completed_call(call_sid: str):
    """
    Move call from active to completed - SAFE: No error if call not found
    """
    if db is None or call_sid not in active_sessions:
        return  # ⬅️ SAFE: Does nothing if conditions not met

    try:
        session = active_sessions[call_sid]

        # ⬇️ SAFE: Create clean copy
        session_copy = {
            'call_sid': session.get('call_sid'),
            'session_id': session.get('session_id'),
            'call_type': session.get('call_type'),
            'from_number': session.get('from_number'),
            'to_number': session.get('to_number'),
            'customer_name': session.get('customer_name'),
            'context': session.get('context'),
            'start_time': session.get('start_time'),
            'conversation_history': session.get('conversation_history', []),
            'collected_info': session.get('collected_info', {}),
            'status': session.get('status'),
            'completed_at': datetime.utcnow().isoformat(),
            'recording_url': session.get('recording_url'),
            'recording_sid': session.get('recording_sid'),
            'recording_duration': session.get('recording_duration')
        }

        save_to_mongodb('completed_calls', session_copy)

        # Remove from active_calls
        if db is not None:
            db['active_calls'].delete_one({'call_sid': call_sid})

        logger.info(f"💾 Moved to completed_calls: {call_sid}")

        # ⬇️⬇️⬇️ ADD THIS - Generate summary and send email ⬇️⬇️⬇️
        import asyncio

        async def send_summary_email():
            try:
                # Generate summary
                conversation = session_copy.get('conversation_history', [])
                customer_name = session_copy.get('customer_name')
                context = session_copy.get('context')

                logger.info(f"📧 Generating summary for call {call_sid}...")
                summary_data = await generate_conversation_summary(
                    conversation,
                    customer_name,
                    context
                )

                # Calculate duration
                duration = "Unknown"
                if session_copy.get('start_time') and session_copy.get('completed_at'):
                    try:
                        start = datetime.fromisoformat(session_copy['start_time'])
                        end = datetime.fromisoformat(session_copy['completed_at'])
                        duration_sec = int((end - start).total_seconds())
                        mins, secs = divmod(duration_sec, 60)
                        duration = f"{mins}m {secs}s"
                    except:
                        pass

                # Send email
                phone_number = session_copy.get('to_number') or session_copy.get('from_number')

                email_sent = send_call_summary_email(
                    call_sid=call_sid,
                    customer_name=customer_name,
                    phone_number=phone_number,
                    duration=duration,
                    summary=summary_data['summary'],
                    key_points=summary_data['key_points'],
                    outcome=summary_data['outcome'],
                    conversation_history=conversation,
                    appointment_details=summary_data.get('appointment_details')  # ⬅️ ADD THIS
                )

                if email_sent:
                    logger.info(f"✅ Summary email sent successfully for call {call_sid}")
                else:
                    logger.warning(f"⚠️ Failed to send summary email for call {call_sid}")

            except Exception as e:
                logger.error(f"❌ Error in send_summary_email: {e}")
                import traceback
                logger.error(traceback.format_exc())

        # Run email sending in background
        asyncio.create_task(send_summary_email())

    except Exception as e:
        logger.error(f"❌ Error saving completed call: {e}")
        # ⬅️ SAFE: Doesn't crash

# Initialize OpenAI client (add this after your other initializations)

# ============================================================================
# RUN SERVER
# ============================================================================

if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv('PORT', 8001))

    print("=" * 80)
    print("🚀 Realtime Voice Agent Server")
    print("=" * 80)
    print(f"   📡 Server: http://localhost:{port}")
    print(f"   🏥 Health: http://localhost:{port}/health")
    print(f"   📚 Docs: http://localhost:{port}/docs")
    print("=" * 80)

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        reload=True
    )