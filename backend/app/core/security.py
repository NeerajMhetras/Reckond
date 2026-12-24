from dataclasses import dataclass
from uuid import UUID
from passlib.context import CryptContext
from fastapi.security import OAuth2PasswordBearer
from fastapi import HTTPException,Depends,status
from datetime import datetime, timedelta, timezone
from jose import jwt, JWTError
from sqlalchemy.orm import Session


from app.database.dependencies import get_db
from app.models.user.user import User
from app.models.recommendation_generation import RecommendationUserGeneration as Account

from app.core.config import settings

SECRET_KEY = settings.SECRET_KEY
ALGORITHM = settings.ALGORITHM
ACCESS_TOKEN_EXPIRE_MINUTES = settings.ACCESS_TOKEN_EXPIRE_MINUTES
REFRESH_TOKEN_EXPIRE_DAYS = settings.REFRESH_TOKEN_EXPIRE_DAYS

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/login")

pwd_context = CryptContext(
    schemes=["bcrypt"],
    deprecated="auto"
)

def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)

def create_token(
    data: dict,
    expires_delta: timedelta
):

    to_encode = data.copy()

    expire = datetime.now(timezone.utc) + expires_delta

    to_encode.update({
        "exp": expire
    })

    return jwt.encode(
        to_encode,
        SECRET_KEY,
        algorithm=ALGORITHM
    )

def create_access_token(data: dict):

    return create_token(
        data={
            **data,
            "type": "access"
        },
        expires_delta=timedelta(
            minutes=ACCESS_TOKEN_EXPIRE_MINUTES
        )
    )


def create_refresh_token(data: dict):

    return create_token(
        data={
            **data,
            "type": "refresh"
        },
        expires_delta=timedelta(
            days=REFRESH_TOKEN_EXPIRE_DAYS
        )
    )

@dataclass(frozen=True)
class Principal:
    user_id: int
    account_revision: UUID

    def claims(self):
        return {"sub": str(self.user_id), "account_revision": str(self.account_revision)}


def unauthorized():
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials")


def _principal(token: str, expected: str) -> Principal:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("type") != expected:
            raise unauthorized()
        uid = int(payload["sub"])
        revision = UUID(payload["account_revision"])
        if not revision.int or not 0 < uid <= 2147483647:
            raise unauthorized()
        return Principal(uid, revision)
    except (JWTError, KeyError, ValueError, TypeError, AttributeError):
        raise unauthorized() from None


def get_principal(token: str = Depends(oauth2_scheme)) -> Principal:
    """Decode only. Every consumer must match the revision in its own DB snapshot."""
    return _principal(token, "access")


def decode_refresh_token(refresh_token: str) -> Principal:
    return _principal(refresh_token, "refresh")


def get_current_user(
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    user = (db.query(User).join(Account, Account.user_id == User.id)
            .filter(User.id == principal.user_id, Account.account_revision == principal.account_revision)
            .first())
    if user is None:
        raise unauthorized()
    return user
