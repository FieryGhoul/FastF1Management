"""Create the first PostgreSQL administrator using environment secrets."""
from .config import get_settings
from sqlalchemy import select

from .database import AdminUser, db_session
from .postgres_security import create_admin


def main():
    settings = get_settings()
    with db_session() as db:
        existing = db.scalar(select(AdminUser).where(AdminUser.username == settings.admin_username))
        if existing:
            print("Administrator already exists.")
            return
        create_admin(db, settings.admin_username, settings.admin_password)
    print("Administrator created.")


if __name__ == "__main__":
    main()
