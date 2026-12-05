#!/opt/isp-billing/venv/bin/python
import getpass
import sys
import os
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
from app.database import Base, engine, SessionLocal
from app.models import AdminUser
from app.security import hash_password

Base.metadata.create_all(bind=engine)
username = os.getenv("ISP_ADMIN_USER", "admin").strip() or "admin"
if len(username) < 3:
    print("Логин должен содержать не менее 3 символов")
    sys.exit(1)
p1 = getpass.getpass("Пароль (не менее 12 символов): ")
p2 = getpass.getpass("Повторите пароль: ")
if p1 != p2:
    print("Пароли не совпадают")
    sys.exit(1)
try:
    encoded = hash_password(p1)
except ValueError as exc:
    print(str(exc))
    sys.exit(1)
db = SessionLocal()
try:
    existing = db.query(AdminUser).filter(AdminUser.username == username).first()
    if existing:
        existing.password_hash = encoded
        existing.full_name = "Главный администратор"
        existing.role = "admin"
        existing.is_active = True
        print("Пароль и роль существующего администратора обновлены.")
    else:
        db.add(AdminUser(username=username, password_hash=encoded, full_name="Главный администратор", role="admin", is_active=True))
        print("Администратор создан.")
    db.commit()
finally:
    db.close()
