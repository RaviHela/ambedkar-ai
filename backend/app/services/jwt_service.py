import os
from datetime import datetime, timedelta
from jose import jwt

class JWTService:
    def __init__(self):
        self.secret_key = os.getenv('JWT_SECRET_KEY', 'ambedkar-ai-secret-key')
        self.algorithm = os.getenv('JWT_ALGORITHM', 'HS256')
        self.expiry_minutes = int(os.getenv('JWT_EXPIRY_MINUTES', '1440'))  # 24 hours
    
    def create_token(self, user_id: str, email: str) -> str:
        payload = {
            'sub': user_id,
            'email': email,
            'exp': datetime.utcnow() + timedelta(minutes=self.expiry_minutes),
            'iat': datetime.utcnow()
        }
        return jwt.encode(payload, self.secret_key, algorithm=self.algorithm)
    
    def verify_token(self, token: str) -> dict:
        try:
            return jwt.decode(token, self.secret_key, algorithms=[self.algorithm])
        except jwt.JWTError:
            return None
