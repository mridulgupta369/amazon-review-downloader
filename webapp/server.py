"""Local web UI for the Amazon review downloader.

Runs a small Flask server on 127.0.0.1 and opens a browser at it. The scrape
itself is synchronous and slow, so it runs on a worker thread and reports
progress through a queue that the page consumes as Server-Sent Events.

Nothing here is exposed to the network: the server binds to localhost only.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

from amazon_reviews.browser_scraper import BrowserScraper
from amazon_reviews.cli import find_marketplace
from amazon_reviews.models import BlockedError
from amazon_reviews.segments import STAR_TO_INT, build_plan, normalise_stars
from amazon_reviews.store import ReviewStore

BASE_DIR = Path(__file__).resolve().parent


def _bundled() -> bool:
    """True when running from a PyInstaller-built executable."""
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def resource_dir() -> Path:
    """Where the HTML/CSS/JS live.

    In a one-file build these are unpacked to a temporary folder that is
    deleted on exit, so they must be read from there - not from next to
    the executable.
    """
    return Path(sys._MEIPASS) / "webapp" if _bundled() else BASE_DIR


def app_dir() -> Path:
    """Where the user's files belong: beside the .exe, not inside the bundle.

    Writing results into the temp unpack folder would silently delete every
    download when the app closes.
    """
    return Path(sys.executable).resolve().parent if _bundled() else BASE_DIR.parent


OUTPUT_DIR = app_dir() / "output"

app = Flask(__name__, static_folder=str(resource_dir() / "static"))


# --------------------------------------------------------------------------
# Job state
# --------------------------------------------------------------------------

@dataclass
class Job:
    """The single in-flight scrape. One at a time keeps Amazon calm."""

    asin: str = ""
    domain: str = ""
    thread: threading.Thread | None = None
    events: queue.Queue = field(default_factory=queue.Queue)
    stop_flag: threading.Event = field(default_factory=threading.Event)
    running: bool = False
    started_at: float = 0.0
    reviews: int = 0
    reviews_total: int | None = None
    segment_index: int = 0
    segment_total: int = 0
    files: list[str] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    error: str = ""

    def emit(self, **payload) -> None:
        """Queue an event for the browser."""
        payload.setdefault("t", time.time())
        if self.started_at:
            payload["elapsed"] = int(time.time() - self.started_at)
        self.events.put(payload)


JOB = Job()


def _percent(job: Job) -> float:
    """Best available completion estimate.

    Reviews-collected against Amazon's own review count is by far the most
    meaningful measure, so prefer it. Segment position is the fallback for the
    stretch before that total is known.
    """
    if job.reviews_total:
        return min(100.0, round(100.0 * job.reviews / job.reviews_total, 1))
    if job.segment_total:
        return min(99.0, round(100.0 * job.segment_index / job.segment_total, 1))
    return 0.0


# --------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------

def _run_scrape(asin: str, domain: str, stars: list[int], coverage: str, formats: list[str]):
    job = JOB
    job.started_at = time.time()
    job.running = True
    job.error = ""
    job.files = []
    job.summary = {}
    job.reviews = 0
    job.reviews_total = None

    try:
        star_keys = normalise_stars(stars) if stars else None
        star_ints = {STAR_TO_INT[k] for k in star_keys} if stars else None

        store = ReviewStore(asin, OUTPUT_DIR, star_filter=star_ints)
        plan = build_plan(coverage, stars=star_keys)
        job.segment_total = len(plan)

        job.emit(
            stage="starting",
            message=f"Planned {len(plan)} filter combinations for {asin} on {domain}.",
            segment_total=len(plan),
        )

        def on_event(**kw):
            if "reviews" in kw:
                job.reviews = kw["reviews"]
            if kw.get("reviews_total"):
                job.reviews_total = kw["reviews_total"]
            if "segment_index" in kw:
                job.segment_index = kw["segment_index"]
            kw["percent"] = _percent(job)
            job.emit(**kw)

        def on_text(msg: str):
            # Surface the scraper's own narration as log lines.
            job.emit(stage="log", message=msg.rstrip())

        with BrowserScraper(
            asin, domain, store,
            profile_dir=OUTPUT_DIR / ".browser-profile",
            headless=False,          # must be visible: Amazon needs a sign-in
            progress=on_text,
            on_event=on_event,
            should_stop=job.stop_flag.is_set,
            channel="auto",
        ) as scraper:
            if not scraper.signed_in():
                job.emit(
                    stage="signin",
                    message=(
                        "Waiting for you to sign in to Amazon in the browser window "
                        "that just opened. The download starts by itself once you are "
                        "through - you only need to do this once."
                    ),
                )
            scraper.run(plan)

        job.reviews = len(store)
        job.reviews_total = store.total_reviews_reported
        job.emit(stage="exporting", message="Writing your files...", percent=_percent(job))

        written = store.export(formats)
        job.files = [p.name for p in written]
        job.summary = store.summary()
        store.clear_checkpoint()

        job.emit(
            stage="done",
            message=f"Finished - {len(store)} reviews saved.",
            files=job.files,
            summary=job.summary,
            percent=100.0,
        )

    except BlockedError as exc:
        job.error = str(exc)
        job.emit(stage="error", message=str(exc))
    except Exception as exc:  # surface the real reason rather than a blank UI
        job.error = f"{type(exc).__name__}: {exc}"
        job.emit(stage="error", message=job.error)
    finally:
        job.running = False
        job.stop_flag.clear()
        job.emit(stage="idle")


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------

@app.get("/")
def index():
    return send_from_directory(resource_dir() / "templates", "index.html")


@app.get("/api/detect")
def detect():
    """Find which marketplace an ASIN lives on. ASINs are region-specific."""
    asin = (request.args.get("asin") or "").strip().upper()
    if len(asin) != 10:
        return jsonify({"ok": False, "error": "That does not look like a 10-character ASIN."})
    domain = find_marketplace(asin)
    if domain:
        return jsonify({"ok": True, "domain": domain})
    return jsonify({"ok": False, "error": "Not found on any major Amazon marketplace."})


@app.post("/api/start")
def start():
    if JOB.running:
        return jsonify({"ok": False, "error": "A download is already running."}), 409

    data = request.get_json(force=True) or {}
    asin = (data.get("asin") or "").strip().upper()
    if len(asin) != 10:
        return jsonify({"ok": False, "error": "Enter a valid 10-character ASIN."}), 400

    domain = (data.get("domain") or "amazon.com").strip()
    stars = [int(s) for s in data.get("stars", []) if str(s).isdigit()]
    coverage = data.get("coverage") or "max"
    formats = data.get("formats") or ["csv", "json", "xlsx"]

    # Empty or complete selection both mean "everything"; the planner then
    # keeps the high-yield unfiltered passes in the plan.
    if len(stars) == 5:
        stars = []

    JOB.asin, JOB.domain = asin, domain
    JOB.events = queue.Queue()
    JOB.stop_flag.clear()
    JOB.thread = threading.Thread(
        target=_run_scrape, args=(asin, domain, stars, coverage, formats), daemon=True
    )
    JOB.thread.start()
    return jsonify({"ok": True})


@app.post("/api/stop")
def stop():
    JOB.stop_flag.set()
    return jsonify({"ok": True})


@app.get("/api/status")
def status():
    return jsonify({
        "running": JOB.running,
        "asin": JOB.asin,
        "reviews": JOB.reviews,
        "reviews_total": JOB.reviews_total,
        "percent": _percent(JOB),
        "files": JOB.files,
        "summary": JOB.summary,
        "error": JOB.error,
    })


@app.get("/api/events")
def events():
    """Server-Sent Events stream consumed by the page."""
    def stream():
        # Heartbeats keep the connection alive through idle stretches, which
        # can be minutes long while a segment paginates.
        while True:
            try:
                payload = JOB.events.get(timeout=15)
                yield f"data: {json.dumps(payload)}\n\n"
            except queue.Empty:
                yield ": keep-alive\n\n"

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/download/<path:name>")
def download(name: str):
    return send_from_directory(OUTPUT_DIR, name, as_attachment=True)


def main(port: int | None = None, open_browser: bool = True) -> int:
    from amazon_reviews import preflight

    print()
    if not preflight.report(preflight.run_all(OUTPUT_DIR)):
        print("  Cannot start until the items marked !! above are sorted out.\n")
        try:
            input("  Press Enter to close. ")
        except EOFError:
            pass
        return 1

    # Never crash on "Address already in use" - that message means nothing to
    # this audience, and port 5000 collides with plenty of other software.
    port = port or preflight.find_free_port(5000)
    url = f"http://127.0.0.1:{port}"

    print(f"\n  Ready. Opening {url} in your browser.\n")
    print("  >> KEEP THIS WINDOW OPEN while you use the app. <<")
    print("     Closing it stops the download.\n")

    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    try:
        # threaded=True so the SSE stream does not block the rest of the app.
        app.run(host="127.0.0.1", port=port, threaded=True, debug=False)
    except OSError as exc:
        print(f"\n  Could not start the app: {exc}")
        print("  Something else may be using that port. Restart your computer "
              "and try again.\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
