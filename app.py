import os
from datetime import datetime
from pathlib import Path

from flask import Flask, render_template, request, redirect, url_for, flash
from werkzeug.utils import secure_filename

# Import your working function
# Make sure coi_check.py is in the same folder and has: evaluate_pdf(path) -> dict
from coi_check import evaluate_pdf

ALLOWED_EXTENSIONS = {"pdf"}

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-key-change-me")
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25MB
app.config["UPLOAD_FOLDER"] = str(UPLOAD_DIR)

def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

@app.route("/", methods=["GET"])
def home():
    return render_template("upload.html")

@app.route("/extract", methods=["POST"])
def extract():
    if "file" not in request.files:
        flash("No file part in the form.")
        return redirect(url_for("home"))

    f = request.files["file"]
    if f.filename == "":
        flash("No file selected.")
        return redirect(url_for("home"))

    if not allowed_file(f.filename):
        flash("Please upload a .pdf file.")
        return redirect(url_for("home"))

    # Save with a unique name
    safe_name = secure_filename(f.filename)
    ts = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
    out_name = f"{ts}-{safe_name}"
    dst_path = UPLOAD_DIR / out_name
    f.save(str(dst_path))

    try:
        result = evaluate_pdf(str(dst_path))
    except Exception as e:
        # Bubble the error up to the UI instead of crashing
        flash(f"Sorry, failed to parse that PDF: {e}")
        return redirect(url_for("home"))

    # Render the parsed result
    return render_template("result.html", data=result)

@app.route("/healthz")
def healthz():
    return {"ok": True}

if __name__ == "__main__":
    # Optional: make it easy to run with `python app.py`
    app.run(host="0.0.0.0", port=5000, debug=True)
