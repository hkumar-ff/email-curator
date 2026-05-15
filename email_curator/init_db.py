"""
Scans all .docx email files from the Email Playlist folder,
parses parameters from folder structure, extracts content,
and stores everything in SQLite.
"""

import os
import re
import sqlite3
from docx import Document

BASE_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "Email Playlist Approved March 30",
)
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "emails.db")


def create_tables(conn):
    conn.execute("DROP TABLE IF EXISTS emails")
    conn.execute("""
        CREATE TABLE emails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_category TEXT NOT NULL,
            compliance_standard TEXT NOT NULL,
            region TEXT NOT NULL,
            company_size TEXT NOT NULL,
            readiness TEXT NOT NULL,
            connection_status TEXT NOT NULL,
            email_number INTEGER NOT NULL,
            subject TEXT,
            body TEXT NOT NULL,
            filename TEXT NOT NULL,
            file_path TEXT NOT NULL
        )
    """)
    conn.commit()


def extract_subject_and_body(paragraphs):
    subject = ""
    body_lines = []
    for para in paragraphs:
        text = para.strip()
        if not text:
            continue
        if text.lower().startswith("subject:") and not subject:
            subject = text[len("subject:"):].strip()
        else:
            body_lines.append(text)
    return subject, "\n".join(body_lines)


def parse_email_number(filename):
    m = re.match(r"Email(\d+)", filename, re.IGNORECASE)
    return int(m.group(1)) if m else 0


def ingest(conn):
    inserted = 0
    for root, dirs, files in os.walk(BASE_DIR):
        dirs.sort()
        for fname in sorted(files):
            if not fname.lower().endswith(".docx"):
                continue

            full_path = os.path.join(root, fname)
            rel = os.path.relpath(full_path, BASE_DIR)
            parts = rel.replace("\\", "/").split("/")

            # parts[0] = lead_category folder name
            # parts[1] = compliance standard
            # parts[2] = region
            # parts[3] = company size
            # parts[4] = readiness
            # parts[5] = connection status
            # parts[6] = filename
            if len(parts) < 7:
                print(f"  SKIP (unexpected depth): {rel}")
                continue

            lead_category = parts[0]
            compliance_standard = parts[1]
            region = parts[2]
            company_size = parts[3]
            readiness = parts[4]
            connection_status = parts[5]
            filename = parts[6]
            email_number = parse_email_number(filename)

            try:
                doc = Document(full_path)
                paragraphs = [p.text for p in doc.paragraphs]
                subject, body = extract_subject_and_body(paragraphs)
            except Exception as e:
                print(f"  ERROR reading {rel}: {e}")
                continue

            conn.execute(
                """INSERT INTO emails
                   (lead_category, compliance_standard, region, company_size,
                    readiness, connection_status, email_number, subject, body,
                    filename, file_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    lead_category,
                    compliance_standard,
                    region,
                    company_size,
                    readiness,
                    connection_status,
                    email_number,
                    subject,
                    body,
                    filename,
                    full_path,
                ),
            )
            inserted += 1

    conn.commit()
    print(f"\nDone. Inserted {inserted} emails into {DB_PATH}")


if __name__ == "__main__":
    conn = sqlite3.connect(DB_PATH)
    print("Creating tables...")
    create_tables(conn)
    print(f"Scanning: {BASE_DIR}")
    ingest(conn)
    conn.close()
