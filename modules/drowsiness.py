import cv2
import mediapipe as mp
import numpy as np
from PIL import Image

mp_face_mesh = mp.solutions.face_mesh

# Facial landmark indices
LEFT_EYE = [33, 160, 158, 133, 153, 144]
RIGHT_EYE = [362, 385, 387, 263, 373, 380]

MOUTH = [78, 13, 308, 14]


def distance(p1, p2):
    return np.linalg.norm(np.array(p1) - np.array(p2))


def eye_aspect_ratio(points, indices):
    p = [points[i] for i in indices]

    vertical_1 = distance(p[1], p[5])
    vertical_2 = distance(p[2], p[4])
    horizontal = distance(p[0], p[3])

    if horizontal == 0:
        return 0

    return (vertical_1 + vertical_2) / (2 * horizontal)


def detect_driver(image):
    image = np.array(image.convert("RGB"))

    height, width, _ = image.shape

    with mp_face_mesh.FaceMesh(
        static_image_mode=True,
        max_num_faces=1,
        refine_landmarks=True,
        min_detection_confidence=0.5
    ) as face_mesh:

        results = face_mesh.process(image)

    if not results.multi_face_landmarks:
        return {
            "face_detected": False,
            "eye_closed": False,
            "yawning": False,
            "ear": 0,
            "mar": 0
        }

    landmarks = results.multi_face_landmarks[0].landmark

    points = [
        (int(lm.x * width), int(lm.y * height))
        for lm in landmarks
    ]

    left_ear = eye_aspect_ratio(points, LEFT_EYE)
    right_ear = eye_aspect_ratio(points, RIGHT_EYE)

    ear = (left_ear + right_ear) / 2

    # Mouth opening ratio
    mouth_vertical = distance(points[13], points[14])
    mouth_horizontal = distance(points[78], points[308])

    mar = mouth_vertical / mouth_horizontal if mouth_horizontal else 0

    # Initial prototype thresholds; tune with webcam testing
    eye_closed = ear < 0.20
    yawning = mar > 0.55

    return {
        "face_detected": True,
        "eye_closed": eye_closed,
        "yawning": yawning,
        "ear": round(ear, 3),
        "mar": round(mar, 3)
    }