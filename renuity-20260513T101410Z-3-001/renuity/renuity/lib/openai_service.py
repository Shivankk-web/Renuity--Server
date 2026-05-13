"""
OpenAI Realtime API Service
Handles WebSocket connection to OpenAI's Realtime Voice API
"""

import asyncio
import json
import logging
import base64
from typing import Optional, Callable, Dict
import websockets
from collections import defaultdict
import time


class OpenAIService:
    """OpenAI Realtime API client"""

    def __init__(self, api_key: str, logger: logging.Logger, to_number: Optional[str] = None):
        self.api_key = api_key
        self.logger = logger
        self.to_number = to_number
        self.ws = None
        self.is_connected = False
        self.is_responding = False
        self.event_handlers = defaultdict(list)
        self.user_speech_start_time = None
        self.user_speech_end_time = None
        self.last_user_transcript = ""
        self.call_ending_in_progress = False  # ⬅️ NEW: Track if call is ending

        # OpenAI Realtime API endpoint
        self.url = "wss://api.openai.com/v1/realtime?model=gpt-realtime"

    def on(self, event: str):
        """Decorator to register event handlers"""
        def decorator(func: Callable):
            self.event_handlers[event].append(func)
            return func
        return decorator

    async def emit(self, event: str, *args, **kwargs):
        """Emit event to all registered handlers"""
        for handler in self.event_handlers[event]:
            if asyncio.iscoroutinefunction(handler):
                await handler(*args, **kwargs)
            else:
                handler(*args, **kwargs)

    async def connect(self):
        """Connect to OpenAI Realtime API"""
        try:
            self.logger.info("🔌 Connecting to OpenAI Realtime API...")

            # Connect with API key in headers
            self.ws = await websockets.connect(
                self.url,
                extra_headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "OpenAI-Beta": "realtime=v1"
                }
            )

            self.is_connected = True
            self.logger.info("✅ Connected to OpenAI Realtime API")

            # Start listening for messages
            asyncio.create_task(self._listen())

            # Send session configuration
            await self._configure_session()

        except Exception as e:
            self.logger.error(f"❌ OpenAI connection error: {e}")
            raise

    async def _configure_session(self):
        """Configure the OpenAI session"""
        try:
            config = {
                "type": "session.update",
                "session": {
                    "modalities": ["text", "audio"],
                    "instructions": "You are a helpful AI assistant on a phone call.",
                    "voice": "sage",
                    "input_audio_format": "g711_ulaw",
                    "output_audio_format": "g711_ulaw",
                    "input_audio_transcription": {
                        "model": "whisper-1"
                    },
                    "turn_detection": {
                        "type": "semantic_vad",
                        "eagerness": "auto",
                        "create_response": True,
                        "interrupt_response": True
                    },
                    # "turn_detection": {
                    #     "type": "server_vad",
                    #     "threshold": 0.8,
                    #     "prefix_padding_ms": 300,
                    #     "silence_duration_ms": 200
                    # },
                    "temperature": 0.8,
                    "max_response_output_tokens": 4096
                }
            }

            await self.ws.send(json.dumps(config))
            self.logger.info("⚙️ Session configured")

        except Exception as e:
            self.logger.error(f"❌ Session config error: {e}")

    async def _listen(self):
        """Listen for messages from OpenAI"""
        try:
            async for message in self.ws:
                try:
                    data = json.loads(message)
                    await self._handle_message(data)

                except json.JSONDecodeError as e:
                    self.logger.error(f"❌ JSON decode error: {e}")
                except Exception as e:
                    self.logger.error(f"❌ Message handling error: {e}")

        except websockets.exceptions.ConnectionClosed:
            self.logger.warning("⚠️ OpenAI connection closed")
            self.is_connected = False
        except Exception as e:
            self.logger.error(f"❌ Listen error: {e}")
            self.is_connected = False

    async def _handle_message(self, data: Dict):
        """Handle incoming messages from OpenAI"""

        msg_type = data.get('type')

        # ─────────────────────────────────────────────────
        # AUDIO OUTPUT - AI speaking
        # ─────────────────────────────────────────────────
        if msg_type == 'response.audio.delta':
            self.is_responding = True
            audio_data = data.get('delta')
            if audio_data:
                await self.emit('audio', audio_data)

        elif msg_type == 'response.audio.done':
            self.is_responding = False

        # ─────────────────────────────────────────────────
        # TRANSCRIPTS - User and assistant
        # ─────────────────────────────────────────────────
        elif msg_type == 'conversation.item.input_audio_transcription.completed':
            transcript = data.get('transcript', '')
            self.last_user_transcript = transcript.strip().lower()

            # CRITICAL: NEVER ignore interruption signals like "wait", "hold on"
            # Only ignore true filler words that don't indicate user wants to speak
            IGNORED_WORDS = {
                "uh", "um", "hmm", "huh", "oh",
                "uhm", "umm", "uh-huh", "mm-hmm"
            }

            # ✅ Ignore very short transcripts (likely noise)
            if len(transcript.strip()) <= 2:
                self.logger.info(f"🤫 Ignored very short transcript: '{transcript}'")
                return

            # ✅ NEVER ignore during call ending - user might want to change their mind
            if self.call_ending_in_progress:
                self.logger.info(f"⚠️ USER SPOKE DURING CALL ENDING: '{self.last_user_transcript}' - CANCELLING AUTO-HANGUP")
                await self.emit('call_ending_interrupted', transcript)
                return

            # ✅ NEVER ignore "wait", "hold on", "sorry", "okay" - these can signal intent to speak
            if self.is_responding and self.last_user_transcript in IGNORED_WORDS:
                self.logger.info(f"🤫 Ignored trivial utterance: '{self.last_user_transcript}'")
                return

            self.logger.info(f"🗣️ User said: {self.last_user_transcript}")
            await self.emit('transcript', transcript, True)

        elif msg_type == 'conversation.item.input_audio_transcription.delta':
            transcript = data.get('delta', '')
            await self.emit('transcript', transcript, False)

        elif msg_type == 'response.audio_transcript.done':
            transcript = data.get('transcript', '')
            await self.emit('output_transcript', transcript)

        # ─────────────────────────────────────────────────
        # SPEECH DETECTION
        # ─────────────────────────────────────────────────
        elif msg_type == 'input_audio_buffer.speech_started':
            self.user_speech_start_time = time.time()
            await self.emit('speech_started')

        elif msg_type == 'input_audio_buffer.speech_stopped':
            self.user_speech_end_time = time.time()
            utterance_duration = self.user_speech_end_time - (self.user_speech_start_time or self.user_speech_end_time)

            # ✅ ENHANCED: More aggressive threshold when AI is speaking
            min_duration = 1.2 if self.is_responding else 0.5

            if utterance_duration < min_duration:
                self.logger.info(f"⚠️ Ignoring very short utterance ({utterance_duration:.2f}s < {min_duration}s)")
                return

            self.logger.info(f"🎙️ User utterance duration: {utterance_duration:.2f}s")
            await self.emit('speech_stopped')

        # ─────────────────────────────────────────────────
        # RESPONSE COMPLETION
        # ─────────────────────────────────────────────────
        elif msg_type == 'response.done':
            self.is_responding = False
            await self.emit('response_done')

        # ─────────────────────────────────────────────────
        # ERRORS
        # ─────────────────────────────────────────────────
        elif msg_type == 'error':
            error = data.get('error', {})
            self.logger.error(f"❌ OpenAI error: {error}")

        else:
            self.logger.debug(f"Unhandled message type: {msg_type}")

    async def send_audio(self, audio_base64: str):
        """
        Send audio to OpenAI (from customer)

        Args:
            audio_base64: Base64 encoded μ-law audio from Twilio
        """
        try:
            if not self.is_connected or not self.ws:
                self.logger.warning("⚠️ Not connected to OpenAI")
                return

            message = {
                "type": "input_audio_buffer.append",
                "audio": audio_base64
            }

            await self.ws.send(json.dumps(message))

        except Exception as e:
            self.logger.error(f"❌ Send audio error: {e}")

    async def send_system_message(self, text: str):
        """
        Send system message to OpenAI

        Args:
            text: System instruction text
        """
        try:
            if not self.is_connected or not self.ws:
                self.logger.warning("⚠️ Not connected to OpenAI")
                return

            message = {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "system",
                    "content": [
                        {
                            "type": "input_text",
                            "text": text
                        }
                    ]
                }
            }

            await self.ws.send(json.dumps(message))
            self.logger.info(f"📤 System message sent: {text[:50]}...")

        except Exception as e:
            self.logger.error(f"❌ Send system message error: {e}")

    async def interrupt(self):
        """Interrupt current AI response"""
        try:
            if not self.is_connected or not self.ws:
                return

            # Safety check - don't interrupt if not responding
            if not self.is_responding:
                self.logger.debug("🔇 No active response to interrupt")
                return

            message = {"type": "response.cancel"}
            await self.ws.send(json.dumps(message))

            self.is_responding = False
            self.logger.info("🛑 AI response interrupted")

        except Exception as e:
            # Ignore harmless error
            if "response_cancel_not_active" not in str(e):
                self.logger.error(f"❌ Interrupt error: {e}")

    async def disconnect(self):
        """Disconnect from OpenAI"""
        try:
            self.is_connected = False

            if self.ws:
                await self.ws.close()
                self.logger.info("🔌 Disconnected from OpenAI")

        except Exception as e:
            self.logger.error(f"❌ Disconnect error: {e}")