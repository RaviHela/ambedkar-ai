from datetime import datetime, timedelta
from jose import jwt
from app.config import Config  # importing Config also loads backend/.env

class JWTService:
    def __init__(self):
        self.secret_key = Config.JWT_SECRET_KEY
        if len(self.secret_key) < Config.JWT_MIN_SECRET_LENGTH:
            raise RuntimeError(
                f"JWT_SECRET_KEY must be set in backend/.env to a random value of at least "
                f"{Config.JWT_MIN_SECRET_LENGTH} characters. Generate one with: openssl rand -hex 32"
            )
        self.algorithm = Config.JWT_ALGORITHM
        self.expiry_minutes = Config.JWT_EXPIRY_MINUTES  # default 24 hours
    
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
