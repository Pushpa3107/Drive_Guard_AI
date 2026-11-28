from email import message

import streamlit as st
import sqlite3
import cv2
import av
import mediapipe as mp
import numpy as np
import pandas as pd
import time
import math
import requests
import re
from urllib.parse import quote
from datetime import datetime
from streamlit_webrtc import webrtc_streamer, WebRtcMode
import queue
from threading import Lock, Thread

try:
    import pyttsx3
except ImportError:
    pyttsx3 = None
try:
    import pythoncom
except ImportError:
    pythoncom = None

try:
    from streamlit_geolocation import streamlit_geolocation
except ImportError:
    streamlit_geolocation = None

# --------------------------------------------------
# PAGE CONFIGURATION
# --------------------------------------------------

st.set_page_config(
    page_title="Drive Guard AI",
    page_icon="🚗",
    layout="wide"
)

DB_NAME = "drive_guard.db"

# --------------------------------------------------
# DATABASE
# --------------------------------------------------

def init_db():
    conn = sqlite3.connect(DB_NAME)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT,
            risk TEXT,
            score INTEGER,
            timestamp TEXT
        )
    """)
    columns = [
        row[1] for row in conn.execute(
            "PRAGMA table_info(incidents)"
        ).fetchall()
    ]
    required_columns = {
        "event": "TEXT",
        "risk": "TEXT",
        "score": "INTEGER",
        "timestamp": "TEXT"
    }
    for column, data_type in required_columns.items():
        if column not in columns:
            conn.execute(
                f"ALTER TABLE incidents ADD COLUMN {column} {data_type}"
            )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT
        )
    """)
    conn.commit()
    conn.close()


def get_app_setting(key, default=""):
    conn = sqlite3.connect(DB_NAME)

    result = conn.execute(
        "SELECT setting_value FROM app_settings WHERE setting_key = ?",
        (key,)
    ).fetchone()

    conn.close()

    return result[0] if result else default


def save_app_setting(key, value):
    conn = sqlite3.connect(DB_NAME)

    conn.execute("""
        INSERT OR REPLACE INTO app_settings
        (setting_key, setting_value)
        VALUES (?, ?)
    """, (key, str(value)))

    conn.commit()
    conn.close()

def save_incident(event, risk, score):
    conn = sqlite3.connect(DB_NAME)
    conn.execute("""
        INSERT INTO incidents (event, risk, score, timestamp)
        VALUES (?, ?, ?, ?)
    """, (
        event,
        risk,
        int(score),
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ))
    conn.commit()
    conn.close()


def get_history():
    conn = sqlite3.connect(DB_NAME)
    df = pd.read_sql_query(
        "SELECT * FROM incidents ORDER BY id DESC",
        conn
    )
    conn.close()
    return df


init_db()

# --------------------------------------------------
# SESSION STATE / USER SETTINGS
# --------------------------------------------------

defaults = {
    "alcohol_level": 0,
    "last_risk": "Low",
    "last_score": 0,
    "sos_message": "",
    "sos_whatsapp_url": "",

    "driver_name": get_app_setting("driver_name", ""),
    "emergency_contact_name": get_app_setting(
        "emergency_contact_name", ""
    ),
    "emergency_contact_phone": get_app_setting(
        "emergency_contact_phone", ""
    ),

    "preferred_alerts": (
        get_app_setting("preferred_alerts", "True").lower() == "true"
    ),

    "voice_alerts": (
        get_app_setting("voice_alerts", "True").lower() == "true"
    ),

    "show_safety_tips": (
        get_app_setting("show_safety_tips", "True").lower() == "true"
    ),

    "drive_guard_gps": None
}

for key, value in defaults.items():
    if key not in st.session_state:
        st.session_state[key] = value

# --------------------------------------------------
# RISK CALCULATION
# --------------------------------------------------

def calculate_risk(
    eye_closed=False,
    yawning=False,
    head_drop=False,
    alcohol=0
):
    score = 0

    if eye_closed:
        score += 35
    if yawning:
        score += 20
    if head_drop:
        score += 20
    if alcohol >= 30:
        score += 25

    score = min(score, 100)

    if score >= 60:
        level = "High"
    elif score >= 30:
        level = "Medium"
    else:
        level = "Low"

    return score, level

# --------------------------------------------------
# FACIAL LANDMARK HELPERS
# --------------------------------------------------

LEFT_EYE = [362, 385, 387, 263, 373, 380]
RIGHT_EYE = [33, 160, 158, 133, 153, 144]

mp_face_mesh = mp.solutions.face_mesh


def distance(p1, p2):
    return math.dist(p1, p2)


def eye_aspect_ratio(points, indices):
    p = [points[i] for i in indices]
    vertical1 = distance(p[1], p[5])
    vertical2 = distance(p[2], p[4])
    horizontal = distance(p[0], p[3])

    if horizontal == 0:
        return 0

    return (vertical1 + vertical2) / (2.0 * horizontal)


def mouth_ratio(points):
    vertical = distance(points[13], points[14])
    horizontal = distance(points[78], points[308])

    if horizontal == 0:
        return 0

    return vertical / horizontal

# --------------------------------------------------
# REAL-TIME CAMERA PROCESSOR
# --------------------------------------------------
# --------------------------------------------------
# SMART VOICE ALERT WORKER
# --------------------------------------------------

class VoiceAlertWorker:

    def __init__(self):
        self.messages = queue.Queue(maxsize=5)
        self.thread = Thread(
            target=self._run,
            daemon=True
        )
        self.thread.start()

    def _run(self):
        com_initialized = False
        engine = None

        try:
            # Initialize Windows COM for this background thread
            if pythoncom is not None:
                pythoncom.CoInitialize()
                com_initialized = True

            engine = pyttsx3.init()
            engine.setProperty("rate", 170)
            engine.setProperty("volume", 1.0)

            print("VOICE ENGINE READY")

            while True:
                message = self.messages.get()

                if message is None:
                    break

                try:
                    print("SPEAKING:", message)
                    engine.say(message)
                    engine.runAndWait()
                except Exception as e:
                    print("VOICE PLAYBACK ERROR:", e)

        except Exception as e:
            print("VOICE WORKER ERROR:", e)

        finally:
            if engine is not None:
                try:
                    engine.stop()
                except Exception:
                    pass

            if com_initialized:
                pythoncom.CoUninitialize()

    def speak(self, message):
        print("VOICE ALERT TRIGGERED:", message)

        try:
            self.messages.put_nowait(message)
            return True
        except queue.Full:
            print("VOICE ALERT QUEUE FULL")
            return False

        
class RealTimeDriverMonitor:

    def __init__(self, voice_enabled=False):
        self.lock = Lock()

        self.voice_enabled = bool(
            voice_enabled and pyttsx3 is not None
        )

        self.voice_worker = (
            VoiceAlertWorker() if self.voice_enabled else None
        )

        self.last_voice_alert = 0.0

        self.face_mesh = mp_face_mesh.FaceMesh(
            max_num_faces=1,
            refine_landmarks=True,
            min_detection_confidence=0.55,
            min_tracking_confidence=0.55
        )

        self.eye_closed_start = None
        self.yawn_start = None
        self.head_drop_start = None

        self.eye_closed = False
        self.yawning = False
        self.head_drop = False

        self.ear = 0.0
        self.mar = 0.0
        self.face_detected = False
        self.status = "Waiting for face"

        self.normal_head_position = None
        self.calibration_values = []
        self.calibrated = False

    def recv(self, frame):
        image = frame.to_ndarray(format="bgr24")
        height, width = image.shape[:2]

        if width > 640:
            new_height = int(height * 640 / width)
            image = cv2.resize(
                image,
                (640, new_height),
                interpolation=cv2.INTER_AREA
            )

        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        results = self.face_mesh.process(rgb)
        now = time.time()

        with self.lock:
            self.face_detected = False
            self.eye_closed = False
            self.yawning = False
            self.head_drop = False

            if results.multi_face_landmarks:
                self.face_detected = True
                face = results.multi_face_landmarks[0]
                h, w = image.shape[:2]

                points = {
                    i: (int(lm.x * w), int(lm.y * h))
                    for i, lm in enumerate(face.landmark)
                }

                for point in points.values():
                    cv2.circle(image, point, 1, (0, 255, 255), -1)

                # Eye closure
                left_ear = eye_aspect_ratio(points, LEFT_EYE)
                right_ear = eye_aspect_ratio(points, RIGHT_EYE)
                ear = (left_ear + right_ear) / 2
                self.ear = ear

                if ear < 0.20:
                    if self.eye_closed_start is None:
                        self.eye_closed_start = now
                    if now - self.eye_closed_start >= 1.0:
                        self.eye_closed = True
                else:
                    self.eye_closed_start = None

                # Yawning
                mar = mouth_ratio(points)
                self.mar = mar

                if mar > 0.55:
                    if self.yawn_start is None:
                        self.yawn_start = now
                    if now - self.yawn_start >= 1.0:
                        self.yawning = True
                else:
                    self.yawn_start = None

                # Approximate head-drop detection
                eye_center_y = (
                    points[33][1] + points[263][1]
                ) / 2
                nose_y = points[1][1]
                chin_y = points[152][1]
                face_height = max(chin_y - eye_center_y, 1)

                head_position = (
                    nose_y - eye_center_y
                ) / face_height

                if not self.calibrated:
                    self.calibration_values.append(head_position)

                    if len(self.calibration_values) >= 45:
                        self.normal_head_position = float(
                            np.median(self.calibration_values)
                        )
                        self.calibrated = True
                else:
                    difference = (
                        head_position - self.normal_head_position
                    )

                    if difference > 0.10:
                        if self.head_drop_start is None:
                            self.head_drop_start = now
                        if now - self.head_drop_start >= 0.7:
                            self.head_drop = True
                    else:
                        self.head_drop_start = None

                cv2.putText(
                    image, "FACE DETECTED", (15, 35),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                    (0, 220, 100), 2
                )
                cv2.putText(
                    image, f"EAR: {ear:.3f}", (15, 70),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                    (255, 255, 255), 2
                )
                cv2.putText(
                    image, f"MAR: {mar:.3f}", (15, 100),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                    (255, 255, 255), 2
                )

                if not self.calibrated:
                    message = "CALIBRATING - LOOK STRAIGHT"
                    color = (0, 200, 255)
                elif self.head_drop:
                    message = "HEAD DROP DETECTED"
                    color = (0, 0, 255)
                elif self.eye_closed:
                    message = "PROLONGED EYE CLOSURE"
                    color = (0, 0, 255)
                elif self.yawning:
                    message = "YAWNING DETECTED"
                    color = (0, 165, 255)
                else:
                    message = "NORMAL"
                    color = (0, 220, 100)

                self.status = message
                cv2.putText(
                    image, message, (15, 140),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                    color, 2
                )

                if self.head_drop:
                    cv2.putText(
                        image, "WARNING: HEAD POSITION", (15, 180),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (0, 0, 255), 2
                    )

                if self.eye_closed:
                    cv2.putText(
                        image, "WARNING: EYES CLOSED", (15, 210),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (0, 0, 255), 2
                    )

            else:
                self.status = "No face detected"
                self.eye_closed_start = None
                self.yawn_start = None
                self.head_drop_start = None

                cv2.putText(
                    image, "NO FACE DETECTED", (15, 40),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                    (0, 0, 255), 2
                )

        # SMART VOICE ALERTS
        if (
            self.voice_enabled
            and self.voice_worker
            and now - self.last_voice_alert >= 20
        ):
            voice_message = None

            if self.eye_closed:
                voice_message = (
                    "Warning! You seem sleepy. "
                    "Please stop and take rest."
                )
            elif self.head_drop:
                voice_message = (
                    "Warning! Your head is dropping. "
                    "Please stop somewhere safe."
                )
            elif self.yawning:
                voice_message = (
                    "You may be feeling tired. "
                    "Please consider taking a break."
                )

            if (
                voice_message
                and self.voice_worker.speak(voice_message)
            ):
                self.last_voice_alert = now

        return av.VideoFrame.from_ndarray(
            image,
            format="bgr24"
        )

# --------------------------------------------------
# WEBSITE DESIGN - HIGH CONTRAST
# --------------------------------------------------

st.markdown("""
<style>
.stApp {
    background: linear-gradient(135deg, #071426, #102B49);
    color: #FFFFFF !important;
}
.main .block-container {
    padding-top: 2rem;
    padding-bottom: 2rem;
}
h1, h2, h3, h4, h5, h6 {
    color: #FFFFFF !important;
    font-weight: 700 !important;
}
.stMarkdown p, .stMarkdown li {
    color: #EAF4FF !important;
}
section[data-testid="stSidebar"] {
    background: #102D50 !important;
}
section[data-testid="stSidebar"] * {
    color: #FFFFFF !important;
}
section[data-testid="stSidebar"] div[role="radiogroup"] label {
    background: #193F68 !important;
    border-radius: 8px;
    padding: 9px;
    margin-bottom: 5px;
}
section[data-testid="stSidebar"] div[role="radiogroup"] label:hover {
    background: #28649A !important;
}
div[data-testid="stMetric"] {
    background: #EAF4FF !important;
    border: 2px solid #65B5F5 !important;
    padding: 18px !important;
    border-radius: 14px !important;
    box-shadow: 0 4px 12px rgba(0,0,0,0.25);
}
div[data-testid="stMetricLabel"],
div[data-testid="stMetricLabel"] p {
    color: #173B60 !important;
    font-weight: 700 !important;
}
div[data-testid="stMetricValue"],
div[data-testid="stMetricValue"] div {
    color: #071F3B !important;
    font-weight: 800 !important;
}
div.stButton > button, .stDownloadButton > button,
.stLinkButton > a {
    background: #1687D9 !important;
    color: #FFFFFF !important;
    border: 1px solid #69C1FF !important;
    border-radius: 10px !important;
    font-weight: 700 !important;
    padding: 10px 18px !important;
}
div.stButton > button p, .stDownloadButton > button p,
.stLinkButton > a p {
    color: #FFFFFF !important;
}
div.stButton > button:hover, .stDownloadButton > button:hover,
.stLinkButton > a:hover {
    background: #0866AD !important;
    border-color: #FFFFFF !important;
}
.stTextInput input, .stTextArea textarea, .stNumberInput input {
    background: #FFFFFF !important;
    color: #102D50 !important;
    border: 2px solid #70BFFF !important;
    border-radius: 8px !important;
}
.stTextInput label, .stTextArea label, .stSelectbox label,
.stSlider label, .stCheckbox label, .stRadio label {
    color: #FFFFFF !important;
    font-weight: 600 !important;
}
input::placeholder, textarea::placeholder {
    color: #52677D !important;
    opacity: 1 !important;
}
.stSelectbox div[data-baseweb="select"] > div {
    background: #FFFFFF !important;
    color: #102D50 !important;
}
.stSelectbox div[data-baseweb="select"] * {
    color: #102D50 !important;
}
.stCheckbox p, .stRadio p {
    color: #FFFFFF !important;
    font-weight: 600 !important;
}
div[data-testid="stAlert"] {
    border-radius: 10px !important;
    padding: 12px !important;
}
div[data-testid="stAlert"] p {
    color: #FFFFFF !important;
    font-weight: 700 !important;
}
div[data-testid="stAlert"][kind="info"] {
    background: #174B78 !important;
    border: 1px solid #65BFFF !important;
}
div[data-testid="stAlert"][kind="success"] {
    background: #12633F !important;
    border: 1px solid #55E6A0 !important;
}
div[data-testid="stAlert"][kind="warning"] {
    background: #805000 !important;
    border: 1px solid #FFD166 !important;
}
div[data-testid="stAlert"][kind="error"] {
    background: #8B2635 !important;
    border: 1px solid #FF8795 !important;
}
div[data-testid="stDataFrame"] {
    background: #FFFFFF !important;
    border-radius: 10px !important;
    overflow: hidden;
}
.stCaption, small {
    color: #C4D9ED !important;
}
hr {
    border-color: #47749D !important;
}
a {
    color: #72C6FF !important;
    font-weight: 600;
}
footer {
    visibility: hidden;
}
</style>
""", unsafe_allow_html=True)

# --------------------------------------------------
# SIDEBAR
# --------------------------------------------------

st.sidebar.title("🚗 DRIVE GUARD AI")
st.sidebar.caption("Intelligent Driver Safety System")

page = st.sidebar.radio(
    "Navigation",
    [
        "Dashboard",
        "Live Monitoring",
        "Alcohol Simulation",
        "Risk Assessment",
        "Emergency Center",
        "Rest Stop Finder",
        "Safety History",
        "Settings"
    ]
)

st.sidebar.info("AI-Based Driver Safety Prototype")

# --------------------------------------------------
# DASHBOARD
# --------------------------------------------------

if page == "Dashboard":
    st.title("🚗 Drive Guard AI Dashboard")
    st.write(
        "An AI-based prototype for monitoring driver "
        "alertness and identifying possible driving risks."
    )

    history = get_history()
    col1, col2, col3 = st.columns(3)

    col1.metric("Total Safety Events", len(history))
    col2.metric("Current Risk", st.session_state.last_risk)
    col3.metric("Risk Score", f"{st.session_state.last_score}/100")

    st.subheader("System Features")
    c1, c2 = st.columns(2)

    with c1:
        st.info("👁️ Eye Closure Detection")
        st.info("🥱 Yawning Detection")
        st.info("🧠 Approximate Head Drop Detection")

    with c2:
        st.info("🍷 Alcohol Level Simulation")
        st.info("🚨 Emergency SOS Assistance")
        st.info("📊 Safety History and Reports")

    if st.session_state.show_safety_tips:
        st.subheader("🛡️ Safe Driving Tips")
        st.info(
            "Take regular breaks, never drive when sleepy, "
            "and never drive after consuming alcohol."
        )

# --------------------------------------------------
# LIVE MONITORING
# --------------------------------------------------

elif page == "Live Monitoring":
    st.title("📷 Live Driver Monitoring")
    st.write(
        "Start your webcam to continuously analyse facial landmarks."
    )
    st.info(
        "For calibration, sit straight and look at the camera "
        "for approximately 3 seconds."
    )

    # SMART VOICE ALERT SETTING
    voice_enabled = bool(
    st.session_state.get("voice_alerts", False)
    )

    st.write("Voice Alerts Enabled:", voice_enabled)
    st.write("pyttsx3 Available:", pyttsx3 is not None)

    ctx = webrtc_streamer(
        key="drive-guard-camera",
        mode=WebRtcMode.SENDRECV,
        video_processor_factory=lambda: RealTimeDriverMonitor(
            voice_enabled=voice_enabled
        ),
        media_stream_constraints={
            "video": {
                "width": {"ideal": 640},
                "height": {"ideal": 480},
                "frameRate": {"ideal": 15, "max": 20}
            },
            "audio": False
        },
        rtc_configuration={
            "iceServers": [
                {"urls": ["stun:stun.l.google.com:19302"]}
            ]
        },
        async_processing=False
    )

    if ctx.state.playing:
        st.success("Live camera monitoring is running.")

        if ctx.video_processor:
            processor = ctx.video_processor

            with processor.lock:
                face = processor.face_detected
                eye = processor.eye_closed
                yawn = processor.yawning
                head = processor.head_drop
                ear = processor.ear
                mar = processor.mar
                status = processor.status
                calibrated = processor.calibrated

            if face:
                a, b, c = st.columns(3)

                a.metric("Eye Aspect Ratio", f"{ear:.3f}")
                b.metric("Mouth Aspect Ratio", f"{mar:.3f}")

                c.metric(
                    "Calibration",
                    "Complete" if calibrated else "In progress"
                )

                st.write("**Detection Status:**", status)

                score, level = calculate_risk(
                    eye_closed=eye,
                    yawning=yawn,
                    head_drop=head,
                    alcohol=st.session_state.alcohol_level
                )

                st.session_state.last_score = score
                st.session_state.last_risk = level

                if level == "High":
                    st.error(f"HIGH RISK: {score}/100")

                elif level == "Medium":
                    st.warning(f"MEDIUM RISK: {score}/100")

                else:
                    st.success(f"LOW RISK: {score}/100")

            else:
                st.warning(
                    "No face detected. Position your face in the camera."
                )

    else:
        st.warning("Start the webcam to begin monitoring.")

    st.caption(
        "Prototype only: head-drop detection is approximate and "
        "requires calibration. This system is not a validated "
        "driver-safety device."
    )

# --------------------------------------------------
# ALCOHOL SIMULATION
# --------------------------------------------------

elif page == "Alcohol Simulation":
    st.title("🍷 Alcohol Detection Simulation")
    st.warning(
        "This is a software simulation. No physical alcohol sensor "
        "is connected."
    )

    alcohol = st.slider(
        "Simulated Alcohol Level",
        0,
        100,
        st.session_state.alcohol_level
    )
    st.session_state.alcohol_level = alcohol
    st.metric("Simulated Level", alcohol)

    if alcohol >= 30:
        st.error("ALCOHOL LIMIT EXCEEDED")
        st.error("Ignition Status: BLOCKED (Simulation)")

        if st.button("💾 Save Settings", use_container_width=True):

            # Update active session
            st.session_state.driver_name = driver_name.strip()
            st.session_state.emergency_contact_name = settings_contact.strip()
            st.session_state.emergency_contact_phone = settings_phone.strip()

            st.session_state.preferred_alerts = preferred_alerts
            st.session_state.voice_alerts = voice_alerts
            st.session_state.show_safety_tips = show_tips

            # Save settings in SQLite database
            save_app_setting("driver_name", driver_name.strip())

            save_app_setting(
                "emergency_contact_name",
                settings_contact.strip()
            )

            save_app_setting(
                "emergency_contact_phone",
                settings_phone.strip()
            )

            save_app_setting("preferred_alerts", preferred_alerts)
            save_app_setting("voice_alerts", voice_alerts)
            save_app_setting("show_safety_tips", show_tips)

            st.success("Settings saved successfully in the database!")
    else:
        st.success(
            "Alcohol level is below the simulated threshold."
        )
        st.info("Ignition Status: READY (Simulation)")

# --------------------------------------------------
# RISK ASSESSMENT
# --------------------------------------------------

elif page == "Risk Assessment":
    st.title("⚠️ Driver Risk Assessment")
    st.write("Select the observed driver conditions.")

    eye = st.checkbox("Prolonged Eye Closure")
    yawn = st.checkbox("Yawning Detected")
    head = st.checkbox("Head Drop Detected")
    alcohol = st.session_state.alcohol_level

    if st.button("Calculate Risk"):
        score, level = calculate_risk(
            eye_closed=eye,
            yawning=yawn,
            head_drop=head,
            alcohol=alcohol
        )

        st.session_state.last_score = score
        st.session_state.last_risk = level

        st.metric("Risk Score", f"{score}/100")

        if level == "High":
            st.error("HIGH RISK")
        elif level == "Medium":
            st.warning("MEDIUM RISK")
        else:
            st.success("LOW RISK")

        if score > 0:
            save_incident(
                "Manual risk assessment",
                level,
                score
            )

# --------------------------------------------------
# EMERGENCY CENTER - FORMATTED WHATSAPP SOS
# --------------------------------------------------

elif page == "Emergency Center":
    st.title("🚨 Emergency Center")
    st.warning(
        "Student prototype only. This opens WhatsApp with a prepared SOS "
        "message; you must still tap Send in WhatsApp. It does not call "
        "emergency services or send messages automatically."
    )

    contact = st.session_state.emergency_contact_name.strip()
    phone = st.session_state.emergency_contact_phone.strip()

    st.subheader("Saved Emergency Contact")

    if contact and phone:
        st.success(f"Emergency contact: {contact}")
        st.caption(f"WhatsApp number: {phone}")
    else:
        st.error(
            "Emergency contact is not configured. Open Settings, add the "
            "contact name and WhatsApp number with country code, then click "
            "Save Settings."
        )

    st.subheader("Emergency Information")

    issue = st.selectbox(
        "Emergency Type",
        [
            "Driver Drowsiness",
            "Possible Accident",
            "Alcohol Warning",
            "Other Emergency"
        ],
        key="emergency_issue"
    )

    location = st.text_input(
        "Driver Location (optional)",
        placeholder="Enter current area or location",
        key="emergency_location"
    )

    gps = st.session_state.get("drive_guard_gps")

    if gps and not location.strip():
        location_for_message = (
            f"GPS Coordinates: {gps['latitude']:.6f}, "
            f"{gps['longitude']:.6f}"
        )
    else:
        location_for_message = location.strip() or "Not provided"

    st.info(
        f"Current risk level: {st.session_state.last_risk} | "
        f"Risk score: {st.session_state.last_score}/100"
    )

    # Remove spaces, +, brackets and hyphens from the phone number.
    clean_phone = re.sub(r"\D", "", phone)

    if contact and phone and 10 <= len(clean_phone) <= 15:
        driver = st.session_state.driver_name.strip() or "Driver"

        # IMPORTANT: These are real newline characters, not literal \n text.
        message = (
            " DRIVE GUARD AI - EMERGENCY ALERT \n\n"
            f"Hello {contact},\n\n"
            f"This is an emergency alert from {driver}.\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "       EMERGENCY DETAILS\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            f"Emergency Type: {issue}\n"
            f"Risk Level: {st.session_state.last_risk}\n"
            f"Risk Score: {st.session_state.last_score}/100\n\n"
            f" Location: {location_for_message}\n\n"
            f" Time: {datetime.now().strftime('%d-%m-%Y %I:%M %p')}\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Please contact the driver and check their safety.\n\n"
            "Sent using Drive Guard AI."
        )

        whatsapp_url = (
            "https://wa.me/"
            + clean_phone
            + "?text="
            + quote(message)
        )

        st.link_button(
            "🚨 SEND EMERGENCY SOS VIA WHATSAPP",
            whatsapp_url,
            use_container_width=True
        )

        st.caption(
            "Tap the button to open the selected WhatsApp chat with the "
            "formatted SOS message ready. Check the message and tap Send. "
            "WhatsApp requires this final confirmation."
        )

    elif contact and phone:
        st.error(
            "The saved WhatsApp number looks invalid. Open Settings and "
            "enter the country code followed by the mobile number, without "
            "spaces. For India, use 91 followed by the 10-digit number."
        )

# --------------------------------------------------
# LIVE REST STOP FINDER - GPS + MANUAL LOCATION + DISTANCE
# --------------------------------------------------

elif page == "Rest Stop Finder":
    st.title("🛣️ Live Rest Stop Finder")
    st.write(
        "Find nearby petrol pumps, restaurants, cafes, "
        "parking areas, public toilets and rest areas."
    )
    st.info(
        "Choose your current GPS location or enter an area manually. "
        "Places are sorted from nearest to farthest."
    )

    location_mode = st.radio(
        "Choose how to enter your location",
        ["📍 Use my current location", "⌨️ Enter location manually"],
        horizontal=True,
        key="rest_location_mode"
    )

    origin_lat = None
    origin_lon = None
    search_location_label = ""

    if location_mode == "📍 Use my current location":
        if streamlit_geolocation is None:
            st.error(
                "The location feature package is not installed. "
                "In your activated (venv) terminal, run: "
                "pip install streamlit-geolocation"
            )
        else:
            st.caption(
                "Press the location button below and allow your browser "
                "to access your location."
            )
            gps_result = streamlit_geolocation()

            if (
                isinstance(gps_result, dict)
                and gps_result.get("latitude") is not None
                and gps_result.get("longitude") is not None
            ):
                st.session_state["drive_guard_gps"] = {
                    "latitude": float(gps_result["latitude"]),
                    "longitude": float(gps_result["longitude"]),
                    "accuracy": gps_result.get("accuracy")
                }

            saved_gps = st.session_state.get("drive_guard_gps")
            if saved_gps:
                origin_lat = saved_gps["latitude"]
                origin_lon = saved_gps["longitude"]
                accuracy = saved_gps.get("accuracy")
                st.success("Your current location has been received.")
                if accuracy is not None:
                    st.caption(
                        f"GPS accuracy reported by your device: "
                        f"approximately {float(accuracy):.0f} metres."
                    )
                search_location_label = (
                    f"GPS location ({origin_lat:.6f}, {origin_lon:.6f})"
                )
            else:
                st.warning(
                    "Your location has not been received yet. "
                    "Press the location button and allow location access."
                )
    else:
        manual_location = st.text_input(
            "Enter your location",
            value="BMSIT College, Yelahanka, Bengaluru, Karnataka, India",
            placeholder="Example: Shree Matha PG, Bengaluru",
            key="rest_manual_location"
        )
        search_location_label = manual_location.strip()

    radius = st.slider(
        "Search radius (km)",
        min_value=1,
        max_value=15,
        value=5,
        key="rest_search_radius"
    )

    def calculate_distance_km(lat1, lon1, lat2, lon2):
        earth_radius_km = 6371.0
        lat1_rad = math.radians(lat1)
        lon1_rad = math.radians(lon1)
        lat2_rad = math.radians(lat2)
        lon2_rad = math.radians(lon2)
        delta_lat = lat2_rad - lat1_rad
        delta_lon = lon2_rad - lon1_rad
        a = (
            math.sin(delta_lat / 2) ** 2
            + math.cos(lat1_rad)
            * math.cos(lat2_rad)
            * math.sin(delta_lon / 2) ** 2
        )
        a = min(1.0, max(0.0, a))
        return 2 * earth_radius_km * math.asin(math.sqrt(a))

    if st.button("🔍 Find Nearby Places"):
        if location_mode == "📍 Use my current location":
            saved_gps = st.session_state.get("drive_guard_gps")
            if not saved_gps:
                st.error(
                    "Please get your current location first and allow "
                    "location permission in your browser."
                )
            else:
                origin_lat = saved_gps["latitude"]
                origin_lon = saved_gps["longitude"]
                search_location_label = "your current GPS location"
        elif not search_location_label:
            st.error("Please enter a location.")

        should_search = (
            location_mode == "📍 Use my current location"
            and st.session_state.get("drive_guard_gps")
        ) or (
            location_mode == "⌨️ Enter location manually"
            and bool(search_location_label)
        )

        if should_search:
            try:
                with st.spinner("Finding nearby places..."):
                    headers = {
                        "User-Agent": "DriveGuardAI/1.0 (student project)",
                        "Accept": "application/json"
                    }

                    if location_mode == "⌨️ Enter location manually":
                        geo_response = requests.get(
                            "https://nominatim.openstreetmap.org/search",
                            params={
                                "q": search_location_label,
                                "format": "json",
                                "limit": 1
                            },
                            headers=headers,
                            timeout=25
                        )
                        geo_response.raise_for_status()
                        geo_data = geo_response.json()

                        if not geo_data:
                            st.error(
                                "Location not found. Try a nearby area or "
                                "a more complete location name."
                            )
                            st.stop()

                        origin_lat = float(geo_data[0]["lat"])
                        origin_lon = float(geo_data[0]["lon"])
                    else:
                        try:
                            reverse_response = requests.get(
                                "https://nominatim.openstreetmap.org/reverse",
                                params={
                                    "lat": origin_lat,
                                    "lon": origin_lon,
                                    "format": "json"
                                },
                                headers=headers,
                                timeout=12
                            )
                            reverse_response.raise_for_status()
                            reverse_data = reverse_response.json()
                            readable_address = reverse_data.get("display_name")
                            if readable_address:
                                search_location_label = readable_address
                        except requests.exceptions.RequestException:
                            pass

                    overpass_query = f"""
                    [out:json][timeout:40];
                    (
                      node["amenity"~"fuel|restaurant|cafe|fast_food|toilets|parking|rest_area"]
                        (around:{radius * 1000},{origin_lat},{origin_lon});
                      way["amenity"~"fuel|restaurant|cafe|fast_food|toilets|parking|rest_area"]
                        (around:{radius * 1000},{origin_lat},{origin_lon});
                    );
                    out center tags;
                    """

                    overpass_servers = [
                        "https://overpass.kumi.systems/api/interpreter",
                        "https://overpass-api.de/api/interpreter",
                        "https://overpass.nchc.org.tw/api/interpreter"
                    ]

                    elements = None
                    server_errors = []

                    for server in overpass_servers:
                        try:
                            response = requests.post(
                                server,
                                data={"data": overpass_query},
                                headers={
                                    **headers,
                                    "Content-Type":
                                        "application/x-www-form-urlencoded"
                                },
                                timeout=(10, 55)
                            )
                            if response.status_code in [
                                405, 429, 502, 503, 504
                            ]:
                                response = requests.get(
                                    server,
                                    params={"data": overpass_query},
                                    headers=headers,
                                    timeout=(10, 55)
                                )
                            response.raise_for_status()
                            result_json = response.json()
                            elements = result_json.get("elements", [])
                            break
                        except Exception as server_error:
                            server_errors.append(
                                f"{server}: {server_error}"
                            )

                    if elements is None:
                        st.error(
                            "The map servers are temporarily unavailable "
                            "or busy. Please try again later."
                        )
                        with st.expander("Technical details"):
                            st.code("\n".join(server_errors))
                    elif not elements:
                        st.warning(
                            "No mapped places were found in this area. "
                            "Try increasing the search radius."
                        )
                    else:
                        categories = {
                            "fuel": "Petrol Pump",
                            "restaurant": "Restaurant",
                            "cafe": "Cafe",
                            "fast_food": "Fast Food",
                            "toilets": "Public Toilet",
                            "parking": "Parking",
                            "rest_area": "Rest Area"
                        }
                        places = []

                        for item in elements:
                            tags = item.get("tags", {})
                            amenity = tags.get("amenity", "")
                            category = categories.get(amenity)
                            if not category:
                                continue

                            place_lat = item.get("lat")
                            place_lon = item.get("lon")
                            if item.get("center"):
                                place_lat = item["center"].get("lat")
                                place_lon = item["center"].get("lon")
                            if place_lat is None or place_lon is None:
                                continue

                            place_lat = float(place_lat)
                            place_lon = float(place_lon)
                            place_name = tags.get(
                                "name",
                                "Unnamed " + category
                            )
                            distance_km = calculate_distance_km(
                                origin_lat,
                                origin_lon,
                                place_lat,
                                place_lon
                            )
                            directions_url = (
                                "https://www.google.com/maps/dir/?api=1"
                                f"&origin={origin_lat},{origin_lon}"
                                f"&destination={place_lat},{place_lon}"
                                "&travelmode=driving"
                            )
                            places.append({
                                "Place": place_name,
                                "Category": category,
                                "Distance (km)": round(distance_km, 2),
                                "Latitude": place_lat,
                                "Longitude": place_lon,
                                "Google Maps Directions": directions_url
                            })

                        if places:
                            df = pd.DataFrame(places)
                            df = df.drop_duplicates(
                                subset=["Place", "Latitude", "Longitude"]
                            )
                            df = df.sort_values(
                                by="Distance (km)",
                                ascending=True
                            ).reset_index(drop=True)

                            st.success(
                                f"Found {len(df)} mapped places within "
                                f"{radius} km of {search_location_label}."
                            )
                            metric1, metric2, metric3 = st.columns(3)
                            metric1.metric("Places Found", len(df))
                            metric2.metric(
                                "Nearest Place",
                                f"{df.iloc[0]['Distance (km)']:.2f} km"
                            )
                            metric3.metric("Search Radius", f"{radius} km")

                            st.subheader("📍 Nearby Places")
                            st.caption(
                                "Sorted from nearest to farthest. "
                                "Distance is a straight-line estimate."
                            )
                            display_df = df[
                                [
                                    "Place",
                                    "Category",
                                    "Distance (km)",
                                    "Google Maps Directions"
                                ]
                            ].copy()
                            st.dataframe(
                                display_df,
                                use_container_width=True,
                                hide_index=True,
                                column_config={
                                    "Distance (km)": st.column_config.NumberColumn(
                                        "Distance (km)",
                                        format="%.2f km"
                                    ),
                                    "Google Maps Directions":
                                        st.column_config.LinkColumn(
                                            "Google Maps Directions",
                                            display_text="Get Directions"
                                        )
                                }
                            )

                            st.subheader("🗺️ Map")
                            map_df = df[
                                ["Latitude", "Longitude"]
                            ].rename(
                                columns={
                                    "Latitude": "lat",
                                    "Longitude": "lon"
                                }
                            ).copy()
                            origin_df = pd.DataFrame({
                                "lat": [origin_lat],
                                "lon": [origin_lon]
                            })
                            map_df = pd.concat(
                                [origin_df, map_df],
                                ignore_index=True
                            )
                            st.map(
                                map_df,
                                latitude="lat",
                                longitude="lon"
                            )
                            st.caption(
                                "The first map point is your searched or "
                                "current location. Other points are nearby places."
                            )
                        else:
                            st.warning(
                                "No supported mapped places were found. "
                                "Try increasing the search radius."
                            )

            except requests.exceptions.Timeout:
                st.error(
                    "The location service took too long to respond. "
                    "Please try again."
                )
            except requests.exceptions.RequestException as e:
                st.error(
                    f"Could not connect to the location service: {e}"
                )
            except (ValueError, KeyError) as e:
                st.error(
                    f"Could not process the map results: {e}"
                )
            except Exception as e:
                st.error(f"Something went wrong: {e}")

    st.caption(
        "Data source: OpenStreetMap. GPS access requires your permission "
        "and a secure browser context (localhost or HTTPS). Distances are "
        "straight-line estimates, not road distances. Use Google Maps "
        "Directions for driving routes. Results may be incomplete."
    )

# --------------------------------------------------
# SAFETY HISTORY
# --------------------------------------------------

elif page == "Safety History":
    st.title("📊 Safety History")
    history = get_history()

    if history.empty:
        st.info("No safety events recorded yet.")
    else:
        st.dataframe(
            history,
            use_container_width=True,
            hide_index=True
        )

        csv = history.to_csv(index=False)
        st.download_button(
            "Download Safety History CSV",
            csv,
            file_name="drive_guard_history.csv",
            mime="text/csv"
        )

        st.caption(
            "Safety history records events generated by this prototype. "
            "Older database entries may contain blank fields because "
            "the database schema was updated."
        )

# --------------------------------------------------
# SETTINGS - DRIVER PROFILE, CONTACTS AND PREFERENCES
# --------------------------------------------------

elif page == "Settings":
    st.title("⚙️ Settings")
    st.write(
        "Manage your driver profile, emergency contact details "
        "and application preferences."
    )

    st.subheader("👤 Driver Profile")
    driver_name = st.text_input(
        "Driver Name",
        value=st.session_state.driver_name,
        placeholder="Enter driver name",
        key="settings_driver_name"
    )

    st.subheader("🚨 Emergency Contact")
    settings_contact = st.text_input(
        "Emergency Contact Name",
        value=st.session_state.emergency_contact_name,
        placeholder="Enter trusted contact name",
        key="settings_emergency_name"
    )
    settings_phone = st.text_input(
        "Emergency Contact WhatsApp Number",
        value=st.session_state.emergency_contact_phone,
        placeholder="Example: 919876543210",
        help="Include country code. For India, start with 91.",
        key="settings_emergency_phone"
    )

    st.subheader("🔔 Alert Preferences")
    preferred_alerts = st.checkbox(
        "Show on-screen safety alerts",
        value=st.session_state.preferred_alerts,
        key="settings_alerts"
    )
    voice_alerts = st.checkbox(
    "Enable Smart Voice Alerts",
    value=st.session_state.voice_alerts,
    key="settings_voice"
    )
    show_tips = st.checkbox(
        "Show safe driving tips on Dashboard",
        value=st.session_state.show_safety_tips,
        key="settings_tips"
    )

    st.subheader("⚙️ Detection Parameters")
    st.info("Eye closure: EAR below 0.20 for at least 1 second.")
    st.info("Yawning: MAR above 0.55 for at least 1 second.")
    st.info("Alcohol simulation threshold: 30/100.")
    st.info(
        "Head-drop detection uses approximate relative facial landmark "
        "position after calibration."
    )

    if st.button("💾 Save Settings", use_container_width=True):
        st.session_state.driver_name = driver_name.strip()
        st.session_state.emergency_contact_name = settings_contact.strip()
        st.session_state.emergency_contact_phone = settings_phone.strip()
        st.session_state.preferred_alerts = preferred_alerts
        st.session_state.voice_alerts = voice_alerts
        st.session_state.show_safety_tips = show_tips
        st.success(
            "Settings saved for this active browser session."
        )

    st.caption(
    "Your driver profile, emergency contact and preferences "
    "are stored in the local SQLite database. Voice alerts "
    "play through your computer speakers during Live Monitoring. "
    "Stop and restart the webcam after changing voice-alert settings."
    )

    st.warning(
        "Drive Guard AI is a student prototype. Detection thresholds are "
        "experimental and must not be used as a replacement for validated "
        "driver monitoring, an alcohol sensor, emergency services or "
        "vehicle safety equipment."
    )

# --------------------------------------------------
# FOOTER
# --------------------------------------------------

st.sidebar.markdown("---")
st.sidebar.caption("Drive Guard AI | WIE CODE 2K26")
st.sidebar.caption("AI Driver Safety Prototype")