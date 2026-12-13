"""Account help from the server's command line, for when nobody can sign in.

    docker exec -it housetuner python -m app.users_cli list
    docker exec -it housetuner python -m app.users_cli set-password admin   (asks for it twice)
    docker exec -it housetuner python -m app.users_cli make-owner admin

Setting a password signs that person out everywhere and turns their account back on."""
from __future__ import annotations

import getpass
import sys

from sqlalchemy import select

from .db import init_db, session_scope
from .models import User
from .users import audit, hash_password, password_problem


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "set-password", "make-owner") or (argv[0] != "list" and len(argv) != 2):
        print(__doc__)
        return 2
    init_db()
    with session_scope() as s:
        if argv[0] == "list":
            for u in s.scalars(select(User).order_by(User.username)):
                state = "owner" if u.owner else (u.permissions or "no permissions")
                print(f"{u.username:20} {state}{'' if u.active else '  (disabled)'}")
            return 0
        user = s.scalar(select(User).where(User.username == argv[1].lower()))
        if user is None:
            print(f"No account called {argv[1]}.")
            return 1
        if argv[0] == "make-owner":
            user.owner, user.active = True, True
            audit(s, None, f"Account {user.username}: made an owner from the server's command line")
            print(f"{user.username} is now an owner.")
            return 0
        password = getpass.getpass("New password: ")
        if (err := password_problem(password)) or password != getpass.getpass("Again: "):
            print(err or "They don't match.")
            return 1
        user.password_hash = hash_password(password)
        user.active = True
        user.session_version += 1
        audit(s, None, f"Account {user.username}: password set from the server's command line")
        print(f"Password set for {user.username}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
