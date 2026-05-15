"""
Run once to create the users table and seed the three accounts.
Re-running is safe — existing emails are skipped.
Prints the generated password for each new account.
"""

import os
import secrets
import sqlite3
from werkzeug.security import generate_password_hash

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "emails.db")

USERS = [
    {"email": "kvaswani@controlcase.com",  "name": "K. Vaswani"},
    {"email": "hakumar@controlcase.com",   "name": "H. Kumar"},
    {"email": "asedwards@controlcase.com", "name": "Austin Sanniota Edwards"},
]


def main():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            email         TEXT    UNIQUE NOT NULL,
            name          TEXT    NOT NULL,
            password_hash TEXT    NOT NULL,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()

    print(f"{'Email':<40}  {'Name':<30}  Password")
    print("-" * 90)
    for u in USERS:
        pwd = secrets.token_urlsafe(10)
        try:
            conn.execute(
                "INSERT INTO users (email, name, password_hash) VALUES (?, ?, ?)",
                (u["email"], u["name"], generate_password_hash(pwd)),
            )
            conn.commit()
            print(f"{u['email']:<40}  {u['name']:<30}  {pwd}")
        except sqlite3.IntegrityError:
            print(f"{u['email']:<40}  {u['name']:<30}  (already exists — skipped)")

    conn.close()
    print("\nDone. Save these passwords — they cannot be recovered.")


if __name__ == "__main__":
    main()
