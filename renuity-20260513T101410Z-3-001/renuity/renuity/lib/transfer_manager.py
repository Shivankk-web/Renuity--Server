"""
Call Transfer Manager
Handles transfer logic and detection
"""

import logging
from typing import Dict, Optional, List


class TransferManager:
    """Manage call transfers to human agents"""
    
    def __init__(self, logger: logging.Logger):
        self.logger = logger
    
    def track_failed_attempt(self, session: Dict):
        """Track a failed answer attempt"""
        session['transfer_state']['failed_attempts'] += 1
        self.logger.debug(f"Failed attempts: {session['transfer_state']['failed_attempts']}")
    
    def track_question(self, session: Dict, question: str):
        """Track customer questions for loop detection"""
        
        questions = session['transfer_state']['last_questions']
        questions.append(question.lower())
        
        # Keep only last 5 questions
        if len(questions) > 5:
            questions.pop(0)
        
        session['transfer_state']['last_questions'] = questions
    
    def detect_transfer_trigger(self, text: str, session: Dict) -> Optional[Dict]:
        """
        Detect if transfer should be triggered
        
        Returns:
            Dict with 'triggered' and 'reason' if transfer needed
        """
        
        # Check failed attempts threshold
        if session['transfer_state']['failed_attempts'] >= 3:
            return {
                'triggered': True,
                'reason': 'too_many_failed_attempts'
            }
        
        # Check for question loops
        questions = session['transfer_state']['last_questions']
        if len(questions) >= 3:
            # Check if customer is repeating similar questions
            if self._detect_question_loop(questions):
                return {
                    'triggered': True,
                    'reason': 'question_loop_detected'
                }
        
        return None
    
    def _detect_question_loop(self, questions: List[str]) -> bool:
        """Detect if customer is asking similar questions repeatedly"""
        
        if len(questions) < 3:
            return False
        
        # Simple similarity check (can be enhanced)
        last_three = questions[-3:]
        
        # Count similar words
        similarities = 0
        for i in range(len(last_three) - 1):
            words1 = set(last_three[i].split())
            words2 = set(last_three[i + 1].split())
            
            if len(words1 & words2) / len(words1 | words2) > 0.5:
                similarities += 1
        
        return similarities >= 2
    
    def get_transfer_twiml(self, session: Dict, reason: str) -> str:
        """
        Generate TwiML for transfer
        
        Args:
            session: Call session data
            reason: Transfer reason
        
        Returns:
            TwiML XML string
        """
        
        messages = {
            'customer_request': "Of course, I'll transfer you to an agent right away.",
            'too_many_failed_attempts': "Let me connect you with a specialist who can better assist you.",
            'question_loop_detected': "I understand you need more help. Let me transfer you to a specialist.",
            'ai_escalation': "I'm transferring you to a specialist now.",
            'general': "I'm connecting you with a specialist. Please hold."
        }
        
        message = messages.get(reason, messages['general'])
        
        return message