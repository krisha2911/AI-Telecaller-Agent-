import psycopg2
import psycopg2.extras
import os

DATABASE_URL = os.getenv("DATABASE_URL")

def get_conn():
    conn = psycopg2.connect(DATABASE_URL)
    return conn

def init_db():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS calls (
            id SERIAL PRIMARY KEY,
            call_sid TEXT UNIQUE,
            phone_number TEXT,
            started_at TIMESTAMP DEFAULT NOW(),
            ended_at TIMESTAMP,
            outcome TEXT DEFAULT 'in-progress'
        );

        CREATE TABLE IF NOT EXISTS messages (
            id SERIAL PRIMARY KEY,
            call_sid TEXT,
            speaker TEXT,
            text TEXT,
            timestamp TIMESTAMP DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS follow_ups (
            id SERIAL PRIMARY KEY,
            call_sid TEXT,
            phone_number TEXT,
            type TEXT,
            notes TEXT,
            scheduled_at TEXT,
            created_at TIMESTAMP DEFAULT NOW(),
            done INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS contacts (
            id SERIAL PRIMARY KEY,
            name TEXT,
            phone_number TEXT,
            status TEXT DEFAULT 'pending',
            call_sid TEXT,
            called_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT NOW()
        );
    """)
    conn.commit()
    cur.close()
    conn.close()

def save_call(call_sid: str, phone_number: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO calls (call_sid, phone_number) VALUES (%s, %s) ON CONFLICT (call_sid) DO NOTHING",
        (call_sid, phone_number)
    )
    conn.commit()
    cur.close()
    conn.close()

def save_message(call_sid: str, speaker: str, text: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO messages (call_sid, speaker, text) VALUES (%s, %s, %s)",
        (call_sid, speaker, text)
    )
    conn.commit()
    cur.close()
    conn.close()

def end_call(call_sid: str, outcome: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE calls SET ended_at = NOW(), outcome = %s WHERE call_sid = %s",
        (outcome, call_sid)
    )
    conn.commit()
    cur.close()
    conn.close()

def save_follow_up(call_sid: str, phone_number: str, follow_type: str, notes: str, scheduled_at: str = None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO follow_ups (call_sid, phone_number, type, notes, scheduled_at) VALUES (%s, %s, %s, %s, %s)",
        (call_sid, phone_number, follow_type, notes, scheduled_at)
    )
    conn.commit()
    cur.close()
    conn.close()

def add_contact(name: str, phone_number: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO contacts (name, phone_number) VALUES (%s, %s)",
        (name, phone_number)
    )
    conn.commit()
    cur.close()
    conn.close()

def get_pending_contacts():
    conn = get_conn()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM contacts WHERE status = 'pending' ORDER BY id")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [dict(r) for r in rows]

def update_contact_status(contact_id: int, status: str, call_sid: str = None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE contacts SET status = %s, call_sid = %s, called_at = NOW() WHERE id = %s",
        (status, call_sid, contact_id)
    )
    conn.commit()
    cur.close()
    conn.close()

def fetch_all(query: str, params=None):
    conn = get_conn()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(query, params or ())
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return [dict(r) for r in rows]

def fetch_one(query: str, params=None):
    conn = get_conn()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(query, params or ())
    row = cur.fetchone()
    cur.close()
    conn.close()
    return dict(row) if row else None

def execute(query: str, params=None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(query, params or ())
    conn.commit()
    cur.close()
    conn.close()
