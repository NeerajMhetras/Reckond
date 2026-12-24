from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm

from app.models.user.user import User
from app.schemas.user.user import UserCreate,UserLogin
from app.core.security import (
    Principal, hash_password, verify_password, create_access_token, create_refresh_token,
    decode_refresh_token, get_current_user,
)
from app.models.recommendation_generation import RecommendationUserGeneration as Account


def create_user(db: Session, user: UserCreate):

    existing_email = (
        db.query(User)
        .filter(User.email == user.email)
        .first()
    )

    if existing_email:
        raise HTTPException(
            status_code=409,
            detail="Email already exists"
        )

    existing_username = (
        db.query(User)
        .filter(User.username == user.username)
        .first()
    )

    if existing_username:
        raise HTTPException(
            status_code=409,
            detail="Username already exists"
        )

    new_user = User(
        username=user.username,
        email=user.email,
        password_hash=hash_password(user.password)
    )
    try:

        db.add(new_user)
        db.commit()
        db.refresh(new_user)

        return new_user

    except IntegrityError:

        db.rollback()

        raise HTTPException(
            status_code=409,
            detail="User already exists"
        )

def get_all_users_service(db: Session):
    return db.query(User).all()

def get_user_by_id(db: Session, user_id: int):

    user = (
        db.query(User)
        .filter(User.id == user_id)
        .first()
    )

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    return user

def login_user(db: Session, form_data: OAuth2PasswordRequestForm):
    # The password hash and account incarnation must come from the same row snapshot.
    with db.begin():
        account = (db.query(User.id, User.password_hash, Account.account_revision)
                   .join(Account, Account.user_id == User.id)
                   .filter(User.email == form_data.username.strip().lower()).first())
    # Return the connection before password verification.
    if account is None or not verify_password(form_data.password, account.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    claims = Principal(account.id, account.account_revision).claims()
    return {
        "access_token": create_access_token(claims),
        "refresh_token": create_refresh_token(claims),
        "token_type": "bearer",
    }


def refresh_access_token(refresh_token: str, db: Session):
    principal = decode_refresh_token(refresh_token)
    get_current_user(principal, db)
    return {
        "access_token": create_access_token(principal.claims()),
        "refresh_token": refresh_token,
        "token_type": "bearer",
    }
