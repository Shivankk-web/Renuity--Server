"""
Audio utilities - Simplified for Realtime API
(No format conversion needed - OpenAI handles μ-law directly)
"""

import base64
import logging


class AudioHandler:
    """Simple audio utilities"""
    
    def __init__(self, logger: logging.Logger):
        self.logger = logger
    
    def validate_audio_format(self, audio_data: str) -> bool:
        """
        Validate base64 audio data
        
        Args:
            audio_data: Base64 encoded audio
        
        Returns:
            True if valid
        """
        try:
            base64.b64decode(audio_data)
            return True
        except Exception as e:
            self.logger.error(f"❌ Invalid audio format: {e}")
            return False