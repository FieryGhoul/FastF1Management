"""Create the first PostgreSQL administrator using environment secrets."""
from .config import get_settings
from .database import db_session
from .postgres_security import create_admin


def main():
    settings = get_settings()
    with db_session() as db:
        create_admin(db, settings.admin_username, settings.admin_password)
    print("Administrator created.")


if __name__ == "__main__":
    main()
