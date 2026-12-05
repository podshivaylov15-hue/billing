from pydantic import BaseModel, Field, validator
from typing import Optional
from decimal import Decimal

class LoginIn(BaseModel):
    username: str
    password: str

class SubscriberIn(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=180)
    phone: Optional[str] = None
    email: Optional[str] = None
    address: Optional[str] = None
    subscriber_type: str = "individual"
    comment: Optional[str] = None
    tariff_id: Optional[int] = None
    pppoe_username: Optional[str] = None
    ipv4_address: Optional[str] = None
    pppoe_password: Optional[str] = Field(None, min_length=8, max_length=253)

class TariffIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    monthly_price: Decimal = Field(..., ge=0)
    download_mbps: int = Field(..., ge=1, le=100000)
    upload_mbps: int = Field(..., ge=1, le=100000)
    description: Optional[str] = None

class PaymentIn(BaseModel):
    subscriber_id: int
    amount: Decimal = Field(..., gt=0, le=1000000000)
    method: str = "cash"
    description: Optional[str] = None

    @validator("method")
    def method_allowed(cls, value):
        if value not in ("cash", "payme", "paynet", "bank"):
            raise ValueError("Unsupported payment method")
        return value

class LedgerAdjustIn(BaseModel):
    subscriber_id: int
    direction: str
    amount: Decimal = Field(..., gt=0, le=1000000000)
    description: str = Field(..., min_length=3, max_length=255)

    @validator("direction")
    def direction_allowed(cls, value):
        if value not in ("credit", "debit"):
            raise ValueError("direction must be credit or debit")
        return value

class RouterIn(BaseModel):
    name: str
    host: str
    api_port: int = 8728
    nas_ip: str

class IpPoolIn(BaseModel):
    name: str
    network_cidr: str
    start_ip: Optional[str] = None
    end_ip: Optional[str] = None
    gateway: Optional[str] = None
    dns1: Optional[str] = None
    dns2: Optional[str] = None
