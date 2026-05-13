"""
Twilio Media Stream Handler
Manages WebSocket communication with Twilio
"""

import asyncio
import json
import logging
from typing import Optional
from fastapi import WebSocket


class TwilioMediaStream:
    """Handle Twilio media streaming over WebSocket"""
    
    def __init__(self, websocket: WebSocket, stream_sid: str, logger: logging.Logger):
        self.websocket = websocket
        self.stream_sid = stream_sid
        self.logger = logger
        self.sequence_number = 0
        self.audio_queue = []
        self.is_processing = False
    
    async def send_audio_direct(self, base64_audio: str):
        """
        Send audio directly to Twilio (μ-law format from OpenAI)
        
        Args:
            base64_audio: Base64 encoded μ-law audio
        """
        try:
            # Queue the audio
            self.audio_queue.append(base64_audio)
            
            # Process queue if not already processing
            if not self.is_processing:
                asyncio.create_task(self.process_audio_queue())
        
        except Exception as e:
            self.logger.error(f"❌ Send audio error: {e}")
    
    async def process_audio_queue(self):
        """Process queued audio chunks"""
        
        self.is_processing = True
        
        try:
            while self.audio_queue:
                audio_data = self.audio_queue.pop(0)
                
                # Send audio chunk
                await self.send_media_message(audio_data)
                
                # Small delay to prevent overwhelming Twilio
                await asyncio.sleep(0.02)  # 20ms
        
        finally:
            self.is_processing = False
    
    async def send_media_message(self, audio_data: str):
        """
        Send media message to Twilio
        
        Args:
            audio_data: Base64 encoded audio
        """
        try:
            message = {
                'event': 'media',
                'streamSid': self.stream_sid,
                'media': {
                    'payload': audio_data
                }
            }
            
            await self.websocket.send_text(json.dumps(message))
            self.sequence_number += 1
        
        except Exception as e:
            self.logger.error(f"❌ Send media message error: {e}")
    
    async def send_mark(self, name: str):
        """
        Send mark message for synchronization
        
        Args:
            name: Mark identifier
        """
        try:
            message = {
                'event': 'mark',
                'streamSid': self.stream_sid,
                'mark': {
                    'name': name
                }
            }
            
            await self.websocket.send_text(json.dumps(message))
            self.logger.debug(f"📍 Mark sent: {name}")
        
        except Exception as e:
            self.logger.error(f"❌ Send mark error: {e}")
    
    async def send_clear(self):
        """Send clear message to stop playback"""
        
        try:
            message = {
                'event': 'clear',
                'streamSid': self.stream_sid
            }
            
            await self.websocket.send_text(json.dumps(message))
            self.logger.debug("🧹 Clear message sent")
        
        except Exception as e:
            self.logger.error(f"❌ Send clear error: {e}")
    
    def clear_audio_queue(self):
        """Clear any remaining audio in the queue"""
        
        self.audio_queue = []
        self.logger.debug("🧹 Audio queue cleared")