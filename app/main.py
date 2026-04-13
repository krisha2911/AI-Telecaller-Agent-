from fastapi import FastAPI, Request, UploadFile, File
from fastapi.responses import Response, JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dotenv import load_dotenv
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import pytz
from groq import Groq
import asyncio
import csv
import io
import os
import uuid
import time
import datetime
import requests as http_requests
import traceback
import edge_tts
from faster_whisper import WhisperModel
from twilio.rest import Client
from twilio.twiml.voice_response import VoiceResponse
from app.database import (
    init_db, save_call, save_message, end_call, save_follow_up,
    add_contact, get_pending_contacts, update_contact_status,
    fetch_all, fetch_one, execute
)

# =========================
# 🔹 LOAD CONFIG FROM .env
# =========================
load_dotenv()

ACCOUNT_SID  = os.getenv("TWILIO_ACCOUNT_SID")
AUTH_TOKEN   = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_NUMBER = os.getenv("TWILIO_NUMBER")
BASE_URL     = os.getenv("BASE_URL")

# =========================
# 🔹 APP SETUP
# =========================
app = FastAPI()

AUDIO_DIR  = os.path.join(os.path.dirname(__file__), "..", "audio_files")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(AUDIO_DIR, exist_ok=True)

app.mount("/audio",  StaticFiles(directory=AUDIO_DIR),  name="audio")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

IST = pytz.timezone("Asia/Kolkata")
scheduler = AsyncIOScheduler(timezone=IST)
scheduler.start()

init_db()

# =========================
# 🔹 WHISPER MODEL (local, free)
# =========================
print("Loading Whisper model...")
whisper_model = WhisperModel("tiny", device="cpu", compute_type="int8")
print("Whisper ready.")

WHISPER_PROMPT = (
    "Real estate sales call. Topics: property, apartment, villa, flat, plot, "
    "budget, lakh, crore, rupees, location, appointment, callback, schedule, "
    "interested, not interested, buy, sell, invest, visit, tour."
)

# =========================
# 🔹 GROQ CLIENT
# =========================
groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))

# =========================
# 🔹 TWILIO CLIENT
# =========================
client = Client(ACCOUNT_SID, AUTH_TOKEN)

# =========================
# 🔹 MEMORY STORE
# =========================
call_sessions = {}

# =========================
# 🔹 AUDIO FILE CLEANUP
# =========================
AUDIO_MAX_AGE_SECONDS = 300  # delete files older than 5 minutes

def cleanup_audio_files():
    now = time.time()
    for filename in os.listdir(AUDIO_DIR):
        filepath = os.path.join(AUDIO_DIR, filename)
        if os.path.isfile(filepath) and now - os.path.getmtime(filepath) > AUDIO_MAX_AGE_SECONDS:
            try:
                os.remove(filepath)
            except Exception:
                pass

# =========================
# 🔹 REQUEST MODEL
# =========================
class ChatRequest(BaseModel):
    user_id: str
    message: str


# =========================
# 🔹 AI LOGIC (WITH MEMORY)
# =========================
def chat_logic(user_id, message):
    if user_id not in call_sessions:
        call_sessions[user_id] = {
            "messages": [
                {
                    "role": "system",
                    "content": """
You are a real estate sales agent making a phone call.

Rules:
- Speak like a human
- Keep responses short (2-3 sentences)
- Be friendly and persuasive
- Ask engaging questions
- Guide the conversation toward selling
"""
                }
            ]
        }

    call_sessions[user_id]["messages"].append({"role": "user", "content": message})

    response = groq_client.chat.completions.create(
        model="llama-3.1-8b-instant",
        messages=call_sessions[user_id]["messages"]
    )

    ai_reply = response.choices[0].message.content

    call_sessions[user_id]["messages"].append({"role": "assistant", "content": ai_reply})

    return ai_reply


# =========================
# 🔹 CHAT API (OPTIONAL)
# =========================
@app.post("/chat")
def chat(req: ChatRequest):
    reply = chat_logic(req.user_id, req.message)
    return {"response": reply}


# =========================
# 🔹 VOICE ENTRY (TWILIO)
# =========================
@app.api_route("/voice", methods=["GET", "POST"])
async def voice(request: Request):
    form = await request.form()
    call_sid = form.get("CallSid", "unknown")
    phone_number = form.get("To", "unknown")

    save_call(call_sid, phone_number)

    greeting = "Hello! I'm calling regarding a real estate offer. Are you interested?"
    save_message(call_sid, "ai", greeting)

    audio_filename = f"greeting_{uuid.uuid4()}.mp3"
    audio_path = os.path.join(AUDIO_DIR, audio_filename)
    communicate = edge_tts.Communicate(greeting, voice="en-IN-NeerjaNeural")
    await communicate.save(audio_path)

    cleanup_audio_files()

    response = VoiceResponse()
    response.play(f"{BASE_URL}/audio/{audio_filename}")
    response.record(
        action=f"{BASE_URL}/handle-recording",
        method="POST",
        max_length=30,
        play_beep=False,
        transcribe=False
    )

    return Response(content=str(response), media_type="application/xml")


# =========================
# 🔹 END-OF-CALL DETECTION
# =========================
GOODBYE_PHRASES = [
    "bye", "goodbye", "good bye", "take care", "talk later", "talk to you later",
    "have a good day", "have a nice day", "see you", "gotta go", "got to go",
    "i have to go", "i need to go", "no thank you", "no thanks",
    "not interested", "don't call", "do not call", "remove my number",
    "stop calling", "not right now", "maybe later", "thank you bye"
]

def is_ending(text: str) -> bool:
    return any(phrase in text.lower() for phrase in GOODBYE_PHRASES)

def is_not_interested(text: str) -> bool:
    return any(phrase in text.lower() for phrase in [
        "not interested", "no thanks", "no thank you", "don't call",
        "do not call", "remove my number", "stop calling"
    ])

def detect_follow_up(text: str) -> dict | None:
    text_lower = text.lower()
    if any(p in text_lower for p in ["call me back", "call back", "call later", "call tomorrow", "call next"]):
        return {"type": "callback", "notes": text}
    if any(p in text_lower for p in ["appointment", "schedule", "meeting", "visit", "tour", "come over"]):
        return {"type": "appointment", "notes": text}
    return None


# =========================
# 🔹 HANDLE RECORDING
# =========================
@app.api_route("/handle-recording", methods=["GET", "POST"])
async def handle_recording(request: Request):
    should_hangup = False
    audio_filename = None
    call_sid = "unknown"
    phone_number = "unknown"
    clean_reply = "Sorry, I had a technical issue. Please try again."

    try:
        form = await request.form()
        recording_url = form.get("RecordingUrl", "")
        call_sid = form.get("CallSid", "unknown")
        phone_number = form.get("To", "unknown")

        print("Recording URL:", recording_url)

        # Download the recording from Twilio
        recording_response = http_requests.get(
            recording_url + ".mp3",
            auth=(ACCOUNT_SID, AUTH_TOKEN)
        )

        recording_path = os.path.join(AUDIO_DIR, f"rec_{uuid.uuid4()}.mp3")
        with open(recording_path, "wb") as f:
            f.write(recording_response.content)

        # Transcribe with Whisper
        segments, _ = whisper_model.transcribe(
            recording_path,
            language="en",
            initial_prompt=WHISPER_PROMPT,
            beam_size=5,
            vad_filter=True
        )
        user_input = " ".join([seg.text for seg in segments]).strip()
        print("Whisper heard:", user_input)

        os.remove(recording_path)

        if not user_input:
            user_input = "Hello"

        save_message(call_sid, "user", user_input)

        follow_up = detect_follow_up(user_input)
        if follow_up:
            save_follow_up(call_sid, phone_number, follow_up["type"], follow_up["notes"])
            print(f"Follow-up detected: {follow_up['type']}")

        if is_not_interested(user_input):
            clean_reply = "Okay, no problem at all. Have a great day! Goodbye."
            should_hangup = True
            end_call(call_sid, "not_interested")
            call_sessions.pop(call_sid, None)
            row = fetch_one("SELECT id FROM contacts WHERE call_sid = %s", (call_sid,))
            if row:
                update_contact_status(row["id"], "called", call_sid)
        elif is_ending(user_input):
            clean_reply = "Thank you for your time. Have a wonderful day! Goodbye."
            should_hangup = True
            end_call(call_sid, "completed")
            call_sessions.pop(call_sid, None)
            row = fetch_one("SELECT id FROM contacts WHERE call_sid = %s", (call_sid,))
            if row:
                update_contact_status(row["id"], "called", call_sid)
        else:
            ai_reply = await asyncio.to_thread(chat_logic, call_sid, user_input)
            print("AI reply:", ai_reply)
            clean_reply = ai_reply[:300]
            save_message(call_sid, "ai", clean_reply)

        print("Generating TTS audio...")
        audio_filename = f"reply_{uuid.uuid4()}.mp3"
        audio_path = os.path.join(AUDIO_DIR, audio_filename)
        communicate = edge_tts.Communicate(clean_reply, voice="en-IN-NeerjaNeural")
        await communicate.save(audio_path)
        print("TTS done:", audio_filename)

        cleanup_audio_files()

    except Exception as e:
        print("ERROR in handle_recording:", e)
        traceback.print_exc()
        audio_filename = None
        try:
            audio_filename = f"err_{uuid.uuid4()}.mp3"
            communicate = edge_tts.Communicate(clean_reply, voice="en-IN-NeerjaNeural")
            await communicate.save(os.path.join(AUDIO_DIR, audio_filename))
        except Exception as tts_err:
            print("TTS also failed:", tts_err)
            audio_filename = None

    response = VoiceResponse()

    if audio_filename:
        response.play(f"{BASE_URL}/audio/{audio_filename}")
    else:
        response.say(clean_reply)

    if should_hangup:
        response.hangup()
    else:
        response.record(
            action=f"{BASE_URL}/handle-recording",
            method="POST",
            max_length=30,
            play_beep=False,
            transcribe=False
        )

    return Response(content=str(response), media_type="application/xml")


# =========================
# 🔹 WEB UI
# =========================
@app.get("/", response_class=HTMLResponse)
def dashboard():
    with open(STATIC_DIR + "/index.html") as f:
        return f.read()


# =========================
# 🔹 MAKE CALL
# =========================
@app.post("/make-call")
def make_call(phone: str):
    call = client.calls.create(
        to=phone,
        from_=TWILIO_NUMBER,
        url=f"{BASE_URL}/voice"
    )
    return {"call_sid": call.sid}


# =========================
# 🔹 BUSINESS HOURS CHECK
# =========================
def is_business_hours() -> bool:
    now = datetime.datetime.now(IST)
    return now.weekday() < 6 and 9 <= now.hour < 18


# =========================
# 🔹 BULK CALLING LOGIC
# =========================
async def run_bulk_call():
    contacts = get_pending_contacts()
    if not contacts:
        print("Bulk call: no pending contacts.")
        return
    print(f"Bulk call: {len(contacts)} contacts to call.")
    for contact in contacts:
        if not is_business_hours():
            print("Outside business hours, stopping bulk call.")
            break
        try:
            call = client.calls.create(
                to=contact["phone_number"],
                from_=TWILIO_NUMBER,
                url=f"{BASE_URL}/voice"
            )
            update_contact_status(contact["id"], "calling", call.sid)
            print(f"Called {contact['phone_number']} → {call.sid}")
        except Exception as e:
            update_contact_status(contact["id"], "failed")
            print(f"Failed to call {contact['phone_number']}: {e}")
        await asyncio.sleep(10)  # 10-second gap between calls


# =========================
# 🔹 CONTACTS ENDPOINTS
# =========================
@app.get("/contacts")
def list_contacts():
    rows = fetch_all("SELECT * FROM contacts ORDER BY id DESC")
    return JSONResponse(rows)


@app.post("/contacts/upload")
async def upload_contacts(file: UploadFile = File(...)):
    content = await file.read()
    reader = csv.DictReader(io.StringIO(content.decode("utf-8")))
    added = 0
    for row in reader:
        name   = row.get("name", "").strip()
        phone  = row.get("phone_number", "").strip()
        if phone:
            add_contact(name, phone)
            added += 1
    return {"message": f"{added} contacts uploaded successfully."}


@app.post("/contacts/bulk-call")
async def bulk_call():
    if not is_business_hours():
        return JSONResponse(
            {"message": "Outside business hours (9am–6pm IST). Use Schedule tab to queue for later."},
            status_code=400
        )
    asyncio.create_task(run_bulk_call())
    return {"message": "Bulk call started. Contacts will be called with a 10-second gap."}


@app.post("/contacts/{contact_id}/call")
def call_contact(contact_id: int):
    contact = fetch_one("SELECT * FROM contacts WHERE id = %s", (contact_id,))
    if not contact:
        return JSONResponse({"error": "Contact not found"}, status_code=404)
    call = client.calls.create(
        to=contact["phone_number"],
        from_=TWILIO_NUMBER,
        url=f"{BASE_URL}/voice"
    )
    update_contact_status(contact_id, "calling", call.sid)
    return {"call_sid": call.sid}


# =========================
# 🔹 SCHEDULE ENDPOINTS
# =========================
class ScheduleRequest(BaseModel):
    scheduled_at: str  # ISO format: "2026-04-12T10:00"


@app.post("/contacts/schedule-call")
def schedule_bulk_call(req: ScheduleRequest):
    run_time = datetime.datetime.fromisoformat(req.scheduled_at)
    run_time = IST.localize(run_time)
    job = scheduler.add_job(
        run_bulk_call,
        trigger="date",
        run_date=run_time,
        id=f"bulk_{uuid.uuid4().hex[:8]}"
    )
    return {"message": f"Bulk call scheduled for {run_time.strftime('%d %b %Y %I:%M %p IST')}", "job_id": job.id}


@app.get("/scheduled-jobs")
def list_jobs():
    jobs = scheduler.get_jobs()
    return JSONResponse([
        {"id": j.id, "next_run": str(j.next_run_time)}
        for j in jobs
    ])


@app.delete("/scheduled-jobs/{job_id}")
def cancel_job(job_id: str):
    try:
        scheduler.remove_job(job_id)
        return {"message": "Job cancelled."}
    except Exception:
        return JSONResponse({"error": "Job not found"}, status_code=404)


# =========================
# 🔹 REVIEW ENDPOINTS
# =========================
@app.get("/calls")
def list_calls():
    rows = fetch_all("SELECT * FROM calls ORDER BY started_at DESC")
    return JSONResponse(rows)


@app.get("/calls/{call_sid}/messages")
def get_messages(call_sid: str):
    rows = fetch_all(
        "SELECT speaker, text, timestamp::text FROM messages WHERE call_sid = %s ORDER BY id",
        (call_sid,)
    )
    return JSONResponse(rows)


@app.get("/follow-ups")
def list_follow_ups():
    rows = fetch_all("SELECT * FROM follow_ups WHERE done = 0 ORDER BY created_at DESC")
    return JSONResponse(rows)


@app.post("/follow-ups/{follow_up_id}/done")
def mark_done(follow_up_id: int):
    execute("UPDATE follow_ups SET done = 1 WHERE id = %s", (follow_up_id,))
    return {"status": "marked as done"}
