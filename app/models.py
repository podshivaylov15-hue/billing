from sqlalchemy import (
    Column, Integer, BigInteger, String, Text, Boolean, DateTime, Date,
    Numeric, ForeignKey, UniqueConstraint, Index, func
)
from app.database import Base

BIGINT_PK = BigInteger().with_variant(Integer, "sqlite")

class AdminUser(Base):
    __tablename__ = "admin_users"
    id = Column(Integer, primary_key=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    full_name = Column(String(160), nullable=False, default="Administrator")
    role = Column(String(24), nullable=False, default="admin")
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_login_at = Column(DateTime(timezone=True))

class Subscriber(Base):
    __tablename__ = "subscribers"
    id = Column(Integer, primary_key=True)
    account_no = Column(String(32), unique=True, nullable=False, index=True)
    contract_no = Column(String(40), unique=True, index=True)
    full_name = Column(String(180), nullable=False, index=True)
    phone = Column(String(40), index=True)
    email = Column(String(160))
    address = Column(Text)
    status = Column(String(24), nullable=False, default="active", index=True)
    subscriber_type = Column(String(24), nullable=False, default="individual")
    comment = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class Tariff(Base):
    __tablename__ = "tariffs"
    id = Column(Integer, primary_key=True)
    name = Column(String(120), unique=True, nullable=False)
    monthly_price = Column(Numeric(14, 2), nullable=False, default=0)
    download_mbps = Column(Integer, nullable=False, default=10)
    upload_mbps = Column(Integer, nullable=False, default=10)
    description = Column(Text)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class Service(Base):
    __tablename__ = "services"
    id = Column(Integer, primary_key=True)
    subscriber_id = Column(Integer, ForeignKey("subscribers.id"), nullable=False, index=True)
    tariff_id = Column(Integer, ForeignKey("tariffs.id"), index=True)
    service_type = Column(String(24), nullable=False, default="pppoe")
    pppoe_username = Column(String(96), unique=True, index=True)
    pppoe_password_enc = Column(Text)
    ipv4_address = Column(String(45))
    mac_address = Column(String(32))
    status = Column(String(24), nullable=False, default="active", index=True)
    started_on = Column(Date)
    next_charge_on = Column(Date)
    router_id = Column(Integer, ForeignKey("routers.id"))
    billing_anchor_date = Column(Date)   # columns from sql/001
    billing_cycle_days = Column(Integer, nullable=False, default=30, server_default="30")
    last_billed_through = Column(Date)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    id = Column(BIGINT_PK, primary_key=True)
    subscriber_id = Column(Integer, ForeignKey("subscribers.id"), nullable=False, index=True)
    direction = Column(String(8), nullable=False)  # credit / debit
    amount = Column(Numeric(14, 2), nullable=False)
    description = Column(String(255), nullable=False)
    source_type = Column(String(32), nullable=False, default="manual")
    source_id = Column(String(96), index=True)
    created_by = Column(Integer, ForeignKey("admin_users.id"))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (Index("ix_ledger_subscriber_created", "subscriber_id", "created_at"), UniqueConstraint("source_type", "source_id", name="uq_ledger_source"))

class Payment(Base):
    __tablename__ = "payments"
    id = Column(BIGINT_PK, primary_key=True)
    receipt_no = Column(String(40), unique=True, nullable=False)
    subscriber_id = Column(Integer, ForeignKey("subscribers.id"), nullable=False, index=True)
    amount = Column(Numeric(14, 2), nullable=False)
    currency = Column(String(3), nullable=False, default="UZS")
    method = Column(String(20), nullable=False)  # cash, payme, paynet, bank
    status = Column(String(20), nullable=False, default="confirmed", index=True)
    external_id = Column(String(128), unique=True)
    description = Column(String(255))
    cashier_id = Column(Integer, ForeignKey("admin_users.id"))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class PaymentEvent(Base):
    __tablename__ = "payment_events"
    id = Column(BIGINT_PK, primary_key=True)
    provider = Column(String(20), nullable=False)
    external_id = Column(String(128), nullable=False)
    event_type = Column(String(40), nullable=False)
    state = Column(String(20), nullable=False, default="received")
    payload = Column(Text)
    error_text = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (UniqueConstraint("provider", "external_id", "event_type", name="uq_payment_event"),)

class Router(Base):
    __tablename__ = "routers"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False, unique=True)
    host = Column(String(255), nullable=False)
    api_port = Column(Integer, nullable=False, default=8728)
    nas_ip = Column(String(45), nullable=False)
    platform = Column(String(40), nullable=False, default="MikroTik RouterOS")
    enabled = Column(Boolean, nullable=False, default=True)
    api_username = Column(String(96))
    api_password_enc = Column(Text)
    api_use_ssl = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class IpPool(Base):
    __tablename__ = "ip_pools"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False, unique=True)
    network_cidr = Column(String(64), nullable=False)
    start_ip = Column(String(45))
    end_ip = Column(String(45))
    gateway = Column(String(45))
    dns1 = Column(String(45))
    dns2 = Column(String(45))
    enabled = Column(Boolean, nullable=False, default=True)

class RadiusSession(Base):
    __tablename__ = "radius_sessions"
    id = Column(BIGINT_PK, primary_key=True)
    session_id = Column(String(128), nullable=False, index=True)
    username = Column(String(96), nullable=False, index=True)
    nas_ip = Column(String(45))
    framed_ip = Column(String(45))
    started_at = Column(DateTime(timezone=True))
    stopped_at = Column(DateTime(timezone=True))
    input_octets = Column(BigInteger, nullable=False, default=0)
    output_octets = Column(BigInteger, nullable=False, default=0)

class AuditLog(Base):
    __tablename__ = "audit_log"
    id = Column(BIGINT_PK, primary_key=True)
    actor = Column(String(64), nullable=False)
    action = Column(String(80), nullable=False)
    object_type = Column(String(50), nullable=False)
    object_id = Column(String(80))
    details = Column(Text)
    remote_ip = Column(String(64))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
