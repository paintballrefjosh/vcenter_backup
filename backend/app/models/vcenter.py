from sqlalchemy import Column, Integer, String, Boolean, DateTime, Text
from sqlalchemy.sql import func
from app.database import Base


class VCenterServer(Base):
    __tablename__ = "vcenter_servers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(128), nullable=False)
    host = Column(String(255), nullable=False)
    port = Column(Integer, default=443, nullable=False)
    username = Column(String(128), nullable=False)
    password = Column(String(512), nullable=False)  # encrypted
    ssl_verify = Column(Boolean, default=True, nullable=False)
    ca_certificate = Column(Text, nullable=True)  # PEM, trusted besides the usual CAs
    is_active = Column(Boolean, default=True, nullable=False)
    last_connected = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
