import uuid
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.utils.times.utc import UtcDatetime

# Letters, digits, dots, underscores and hyphens. Without an @, a username cannot
# pass for an email address at login, which accepts either.
Username = Annotated[
    str, Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
]


# A user's platform-wide role; their role in an organization is an OrganizationRole
class UserRole(Enum):
    OWNER = "owner"  # Operates the platform
    ADMIN = "admin"  # Manages organizations
    USER = "user"


class UserBase(BaseModel):
    id: int


class UserRegister(BaseModel):
    username: Username
    email: EmailStr
    full_name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=128)


class UserRegisterResponse(BaseModel):
    message: Literal[
        (
            "Signup request successfully completed! "
            "You will shortly recieve a verification request in your email address..."
        )
    ]


class UnconfirmedEmailChange(BaseModel):
    identifier: str  # The account's username or current email address
    password: str
    email: EmailStr


class UserUpdate(BaseModel):
    username: str | None = None
    email: EmailStr | None = None
    full_name: str | None = None
    password: str | None = None
    role: UserRole | None = None
    is_active: bool | None = None


class UserResponse(UserBase, UserRegister):
    created_at: UtcDatetime
    updated_at: UtcDatetime
    last_login: UtcDatetime
    is_active: bool


class SessionData(BaseModel):
    user_id: int
    username: str
    email: EmailStr
    role: UserRole
    created_at: UtcDatetime


class PasskeyRegistration(BaseModel):
    """The credential `navigator.credentials.create()` produced, plus the label
    the user gives it. The credential is passed through to the WebAuthn library,
    which owns its shape."""

    name: str = Field(min_length=1, max_length=255)
    credential: dict[str, Any]


class PasskeyAuthentication(BaseModel):
    credential: dict[str, Any]


class PasskeyResponse(BaseModel):
    id: uuid.UUID
    name: str
    created_at: UtcDatetime
    last_used_at: UtcDatetime | None

    model_config = ConfigDict(from_attributes=True)
