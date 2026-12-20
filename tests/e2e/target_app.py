"""A tiny window for end-to-end tests: a pure-green text field and a pure-red
button. Every button press is appended to the log file as JSON."""

import json
import sys

from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton, QVBoxLayout, QWidget

log_path = sys.argv[1] if len(sys.argv) > 1 else "target.jsonl"
app = QApplication(sys.argv[:1])
w = QWidget()
w.setWindowTitle("Target")
w.setStyleSheet("background: #ffffff;")
lay = QVBoxLayout(w)
field = QLineEdit()
field.setStyleSheet("background: #00ff00; color: #000000; border: none; font-size: 20px; padding: 14px;")
button = QPushButton("Press me")
button.setStyleSheet("background: #ff0000; color: #ffffff; border: none; font-size: 20px; padding: 24px;")


def pressed():
    with open(log_path, "a") as f:
        f.write(json.dumps({"event": "pressed", "text": field.text()}) + "\n")


button.clicked.connect(pressed)
lay.addWidget(field)
lay.addSpacing(120)
lay.addWidget(button)
w.setGeometry(200, 250, 520, 330)
w.show()
sys.exit(app.exec())
