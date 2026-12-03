"""Intelligent Autonomous DevOps Deployment Platform - Sample Flask Application.

This module provides a production-grade Flask REST API with observability,
Kubernetes health/liveness/readiness probes, autoscaling CPU load simulation,
CORS support, structured logging, and Prometheus metrics exposition.
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import socket
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from flask import Flask, Response, g, jsonify, render_template, request
from flask_cors import CORS
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)
from prometheus_client.parser import text_string_to_metric_families
from werkzeug.exceptions import HTTPException

# Configure standard structured logging
LOG_FORMAT = "[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
logger = logging.getLogger("devops-platform")

# Application and Team Metadata
APP_NAME = "devops-platform-demo"
APP_VERSION = "1.0.0"
TEAM_MEMBERS: list[dict[str, str]] = [
    {"name": "Hari Charan V", "usn": "1RV25MC037"},
    {"name": "M Srikanth", "usn": "1RV25MC053"},
    {"name": "Anurag R Swamy", "usn": "1RV25MC016"},
]


def _get_or_create_metric(
    collector_cls: type[Any],
    name: str,
    documentation: str,
    registry: Any = REGISTRY,
    **kwargs: Any,
) -> Any:
    """Safely get an existing Prometheus collector or register a new one idempotently.

    Args:
        collector_cls: Prometheus collector class (Counter, Histogram, Gauge).
        name: Name of the metric.
        documentation: Metric documentation string.
        registry: Collector registry (defaults to default REGISTRY).
        **kwargs: Additional kwargs passed to the collector constructor.

    Returns:
        The registered or retrieved collector instance.
    """
    if name in registry._names_to_collectors:
        return registry._names_to_collectors[name]
    return collector_cls(name, documentation, registry=registry, **kwargs)


# Prometheus Metrics Definitions
# Request counter partitioned by method, endpoint, and HTTP status code
REQUEST_COUNT = _get_or_create_metric(
    Counter,
    "http_requests_total",
    "Total HTTP requests handled by the application",
    labelnames=["method", "endpoint", "status"],
)

# Latency histogram partitioned by method and endpoint
REQUEST_LATENCY = _get_or_create_metric(
    Histogram,
    "http_request_duration_seconds",
    "Histogram of HTTP request processing latency in seconds",
    labelnames=["method", "endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 10.0),
)

# Gauge indicating whether the application is operational (1 = healthy/up, 0 = down)
APP_UP = _get_or_create_metric(
    Gauge,
    "app_up",
    "Operational state of the application (1 = up, 0 = down)",
    multiprocess_mode="livemax",
)
APP_UP.set(1)

# Gauge tracking active in-flight HTTP requests across endpoints
ACTIVE_CONNECTIONS = _get_or_create_metric(
    Gauge,
    "http_active_connections",
    "Current number of active in-flight HTTP requests",
    multiprocess_mode="livesum",
)


def _is_truthy(val: Any) -> bool:
    """Convert env/config values into a boolean."""
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _read_chaos_error_rate(state_path: Path) -> float:
    """Read shared fault-injection probability from the state file."""
    try:
        if state_path.is_file():
            data = json.loads(state_path.read_text(encoding="utf-8"))
            rate = float(data.get("error_rate", 0.0))
            return max(0.0, min(1.0, rate))
    except (OSError, ValueError, TypeError):
        pass
    return 0.0


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Persist JSON atomically via temp file replacement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="devops_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            json.dump(payload, tmp_file)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _write_chaos_error_rate(state_path: Path, error_rate: float) -> None:
    """Persist shared fault-injection probability atomically for all workers."""
    _atomic_write_json(state_path, {"error_rate": error_rate})


def _read_engine_events(events_path: Path) -> list[dict[str, Any]]:
    """Read recent AI Decision Engine events from the shared event log file."""
    try:
        if events_path.is_file():
            data = json.loads(events_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
    except (OSError, ValueError, TypeError):
        pass
    return []


def _append_engine_event(events_path: Path, event: dict[str, Any], limit: int = 50) -> list[dict[str, Any]]:
    """Append an AI Decision Engine event atomically and retain the newest entries."""
    events = _read_engine_events(events_path)
    events.insert(0, event)
    trimmed = events[:limit]
    _atomic_write_json(events_path, trimmed)
    return trimmed


def _collect_metrics_text() -> str:
    """Render Prometheus metrics text across single-process or Gunicorn multiprocess mode."""
    multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if multiproc_dir and os.path.isdir(multiproc_dir):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry).decode("utf-8")
    return generate_latest().decode("utf-8")


def _summarize_metrics(metrics_text: str) -> dict[str, Any]:
    """Summarize request counts, error rates, active connections, and p95 latency."""
    total_reqs = 0.0
    reqs_2xx = 0.0
    reqs_4xx = 0.0
    reqs_5xx = 0.0
    active_conns = 0.0
    dur_sum = 0.0
    dur_count = 0.0
    bucket_totals: dict[str, float] = {}

    for family in text_string_to_metric_families(metrics_text):
        for sample in family.samples:
            if sample.name == "http_requests_total":
                val = float(sample.value)
                total_reqs += val
                status = str(sample.labels.get("status", ""))
                if status.startswith("2"):
                    reqs_2xx += val
                elif status.startswith("4"):
                    reqs_4xx += val
                elif status.startswith("5"):
                    reqs_5xx += val
            elif sample.name == "http_active_connections":
                active_conns = float(sample.value)
            elif sample.name == "http_request_duration_seconds_sum":
                dur_sum += float(sample.value)
            elif sample.name == "http_request_duration_seconds_count":
                dur_count += float(sample.value)
            elif sample.name == "http_request_duration_seconds_bucket":
                le = str(sample.labels.get("le", "+Inf"))
                bucket_totals[le] = bucket_totals.get(le, 0.0) + float(sample.value)

    error_rate_pct = round((reqs_5xx / total_reqs) * 100.0, 2) if total_reqs > 0 else 0.0
    avg_latency_ms = round((dur_sum / dur_count) * 1000.0, 2) if dur_count > 0 else 0.0

    # Estimate p95 latency from cumulative histogram buckets
    p95_ms = 0.0
    total_obs = bucket_totals.get("+Inf", dur_count)
    if total_obs > 0:
        target = 0.95 * total_obs
        numeric_buckets = sorted(
            ((float(k), v) for k, v in bucket_totals.items() if k != "+Inf"),
            key=lambda item: item[0],
        )
        prev_bound = 0.0
        prev_count = 0.0
        for bound, cum_count in numeric_buckets:
            if cum_count >= target:
                span = cum_count - prev_count
                frac = (target - prev_count) / span if span > 0 else 0.0
                p95_sec = prev_bound + (bound - prev_bound) * max(0.0, min(1.0, frac))
                p95_ms = round(p95_sec * 1000.0, 2)
                break
            prev_bound = bound
            prev_count = cum_count
        else:
            if numeric_buckets:
                p95_ms = round(numeric_buckets[-1][0] * 1000.0, 2)

    return {
        "requests_total": int(total_reqs),
        "requests_2xx": int(reqs_2xx),
        "requests_4xx": int(reqs_4xx),
        "requests_5xx": int(reqs_5xx),
        "error_rate_pct": error_rate_pct,
        "avg_latency_ms": avg_latency_ms,
        "p95_latency_ms": p95_ms,
        "active_connections": int(round(active_conns)),
    }


def create_app(test_config: Mapping[str, Any] | None = None) -> Flask:
    """Application factory for the DevOps Platform Flask application.

    Args:
        test_config: Optional mapping containing custom configuration overrides.

    Returns:
        Configured Flask application instance ready for WSGI or test runner.
    """
    app = Flask(__name__)

    # Default configuration
    chaos_default_path = str(Path(tempfile.gettempdir()) / "devops_chaos_state.json")
    events_default_path = str(Path(tempfile.gettempdir()) / "devops_engine_events.json")
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "devops-platform-secret-key-default"),
        JSON_SORT_KEYS=False,
        ENABLE_CHAOS=_is_truthy(os.environ.get("ENABLE_CHAOS", "false")),
        CHAOS_STATE_FILE=os.environ.get("CHAOS_STATE_FILE", chaos_default_path),
        EVENTS_FILE=os.environ.get("EVENTS_FILE", events_default_path),
    )

    if test_config is not None:
        app.config.update(test_config)

    # Enable Cross-Origin Resource Sharing (CORS) across all endpoints
    CORS(app, resources={r"/*": {"origins": "*"}})

    # Request Lifecycle Hooks for Metrics and Logging
    @app.before_request
    def before_request_hook() -> tuple[Response, int] | None:
        """Record start time, increment active connections, and apply optional chaos."""
        g.start_time = time.perf_counter()
        ACTIVE_CONNECTIONS.inc()
        g._active_conn_counted = True

        # Only inject faults on workload endpoints when chaos mode is explicitly enabled
        if (
            _is_truthy(app.config.get("ENABLE_CHAOS", False))
            and request.endpoint in ("index", "info", "load")
        ):
            state_path = Path(str(app.config.get("CHAOS_STATE_FILE", chaos_default_path)))
            rate = _read_chaos_error_rate(state_path)
            if rate > 0.0 and random.random() < rate:
                return jsonify({
                    "error": "Internal Server Error",
                    "message": "Simulated fault injected via chaos configuration",
                    "status_code": 500,
                }), 500
        return None

    @app.after_request
    def after_request_hook(response: Response) -> Response:
        """Record metrics and log information after handling a request."""
        if hasattr(g, "start_time"):
            duration = time.perf_counter() - g.start_time
            endpoint = request.endpoint or "unknown"
            method = request.method
            status = str(response.status_code)

            REQUEST_COUNT.labels(method=method, endpoint=endpoint, status=status).inc()
            REQUEST_LATENCY.labels(method=method, endpoint=endpoint).observe(duration)

            logger.info(
                "%s %s %s %.4fs client=%s",
                method,
                request.path,
                status,
                duration,
                request.remote_addr,
            )
        return response

    @app.teardown_request
    def teardown_request_hook(exc: BaseException | None) -> None:
        """Decrement active connection gauge once the request completes."""
        if getattr(g, "_active_conn_counted", False):
            ACTIVE_CONNECTIONS.dec()
            g._active_conn_counted = False

    # -------------------------------------------------------------------------
    # REST Endpoints
    # -------------------------------------------------------------------------

    @app.route("/", methods=["GET"])
    def index() -> Response:
        """Root welcome page and service index."""
        return jsonify({
            "message": "Welcome to the Intelligent Autonomous DevOps Deployment Platform API",
            "app": APP_NAME,
            "version": APP_VERSION,
            "status": "online",
            "endpoints": {
                "root": "/",
                "dashboard": "/dashboard",
                "health": "/health",
                "info": "/info",
                "metrics": "/metrics",
                "telemetry": "/api/telemetry",
                "events": "/api/events",
                "load": "/load",
                "chaos": "/chaos",
                "ready": "/ready",
                "live": "/live",
            },
        }), 200

    @app.route("/health", methods=["GET"])
    def health() -> Response:
        """Health check endpoint.

        Returns:
            JSON object with current operational status and ISO-8601 UTC timestamp.
        """
        return jsonify({
            "status": "healthy",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }), 200

    @app.route("/info", methods=["GET"])
    def info() -> Response:
        """Application metadata and team info endpoint.

        Returns:
            JSON object containing application name, version, and team members.
        """
        return jsonify({
            "app": APP_NAME,
            "version": APP_VERSION,
            "team": TEAM_MEMBERS,
        }), 200

    @app.route("/metrics", methods=["GET"])
    def metrics() -> Response:
        """Prometheus-compatible metrics exposition endpoint.

        Aggregates across all Gunicorn workers when PROMETHEUS_MULTIPROC_DIR is set.
        """
        return Response(_collect_metrics_text(), mimetype=CONTENT_TYPE_LATEST)

    @app.route("/dashboard", methods=["GET"])
    def dashboard() -> str:
        """Render the interactive live Autonomous DevOps Control Center UI."""
        return render_template(
            "dashboard.html",
            app_name=APP_NAME,
            app_version=APP_VERSION,
            team=TEAM_MEMBERS,
        )

    @app.route("/api/telemetry", methods=["GET"])
    def api_telemetry() -> tuple[Response, int]:
        """Return parsed Prometheus metrics and platform status as JSON."""
        summary = _summarize_metrics(_collect_metrics_text())
        chaos_enabled = _is_truthy(app.config.get("ENABLE_CHAOS", False))
        state_path = Path(str(app.config.get("CHAOS_STATE_FILE", chaos_default_path)))
        events_path = Path(str(app.config.get("EVENTS_FILE", events_default_path)))
        events = _read_engine_events(events_path)

        return jsonify({
            "app": APP_NAME,
            "version": APP_VERSION,
            "pod": os.environ.get("POD_NAME") or os.environ.get("HOSTNAME") or socket.gethostname(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "chaos_enabled": chaos_enabled,
            "chaos_error_rate": _read_chaos_error_rate(state_path) if chaos_enabled else 0.0,
            "events_count": len(events),
            "latest_event": events[0] if events else None,
            **summary,
        }), 200

    @app.route("/api/events", methods=["GET", "POST"])
    def api_events() -> tuple[Response, int]:
        """List or ingest AI Decision Engine actions for live dashboard visibility."""
        events_path = Path(str(app.config.get("EVENTS_FILE", events_default_path)))

        if request.method == "GET":
            return jsonify({"events": _read_engine_events(events_path)}), 200

        if not request.is_json:
            return jsonify({
                "error": "Bad Request",
                "message": "Content-Type must be application/json",
                "status_code": 400,
            }), 400

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({
                "error": "Bad Request",
                "message": "JSON request body must be an object",
                "status_code": 400,
            }), 400

        event = {
            "timestamp": str(payload.get("timestamp") or datetime.now(timezone.utc).isoformat()),
            "action": str(payload.get("action", "none")),
            "priority": str(payload.get("priority", "info")),
            "reason": str(payload.get("reason", "")),
            "success": bool(payload.get("success", True)),
            "output": str(payload.get("output", "")),
            "metrics": payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {},
        }
        updated = _append_engine_event(events_path, event)
        return jsonify({"status": "recorded", "event": event, "total": len(updated)}), 201

    @app.route("/ready", methods=["GET"])
    def ready() -> Response:
        """Kubernetes readiness probe endpoint.

        Returns:
            HTTP 200 with readiness status.
        """
        return jsonify({"status": "ready"}), 200

    @app.route("/live", methods=["GET"])
    def live() -> Response:
        """Kubernetes liveness probe endpoint.

        Returns:
            HTTP 200 with liveness status.
        """
        return jsonify({"status": "alive"}), 200

    @app.route("/load", methods=["POST"])
    def load() -> tuple[Response, int]:
        """CPU stress simulation endpoint for autoscaling verification.

        Accepts JSON payload:
            duration (float | int): Stress loop duration in seconds (default: 1.0, max: 60.0).
            intensity (float | int): CPU workload multiplier per tick (default: 100, max: 10000).

        Returns:
            HTTP 200 with load generation status and duration, or HTTP 400 on validation failure.
        """
        # Validate Content-Type if payload is present
        if not request.is_json and request.content_length and request.content_length > 0:
            return jsonify({
                "error": "Bad Request",
                "message": "Content-Type must be application/json",
                "status_code": 400,
            }), 400

        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({
                "error": "Bad Request",
                "message": "JSON request body must be an object",
                "status_code": 400,
            }), 400

        duration_val = payload.get("duration", 1.0)
        intensity_val = payload.get("intensity", 100)

        # Validate duration
        if isinstance(duration_val, bool) or not isinstance(duration_val, (int, float)):
            return jsonify({
                "error": "Bad Request",
                "message": "'duration' must be a numeric value in seconds",
                "status_code": 400,
            }), 400

        if duration_val < 0:
            return jsonify({
                "error": "Bad Request",
                "message": "'duration' must be greater than or equal to 0",
                "status_code": 400,
            }), 400

        if duration_val > 60:
            return jsonify({
                "error": "Bad Request",
                "message": "'duration' exceeds maximum allowable limit of 60 seconds",
                "status_code": 400,
            }), 400

        # Validate intensity
        if isinstance(intensity_val, bool) or not isinstance(intensity_val, (int, float)):
            return jsonify({
                "error": "Bad Request",
                "message": "'intensity' must be a numeric value",
                "status_code": 400,
            }), 400

        if intensity_val <= 0:
            return jsonify({
                "error": "Bad Request",
                "message": "'intensity' must be greater than 0",
                "status_code": 400,
            }), 400

        if intensity_val > 10000:
            return jsonify({
                "error": "Bad Request",
                "message": "'intensity' exceeds maximum allowable limit of 10000",
                "status_code": 400,
            }), 400

        # Execute CPU stress loop
        target_duration = float(duration_val)
        step_ops = int(intensity_val) * 100
        start_time = time.perf_counter()
        iterations = 0

        if target_duration > 0:
            while (time.perf_counter() - start_time) < target_duration:
                # Math operations to load the CPU
                for _ in range(min(step_ops, 50000)):
                    _ = math.sqrt(12345.6789) * math.tan(0.54321)
                iterations += 1

        actual_elapsed = round(time.perf_counter() - start_time, 4)

        return jsonify({
            "status": "load_generated",
            "duration": duration_val,
            "intensity": intensity_val,
            "actual_duration_seconds": actual_elapsed,
            "iterations": iterations,
        }), 200

    @app.route("/chaos", methods=["GET", "POST"])
    def chaos_control() -> tuple[Response, int]:
        """Controlled fault-injection endpoint for verifying error-rate rollbacks.

        Disabled by default unless ENABLE_CHAOS=true is configured.
        """
        chaos_enabled = _is_truthy(app.config.get("ENABLE_CHAOS", False))
        state_path = Path(str(app.config.get("CHAOS_STATE_FILE", chaos_default_path)))

        if request.method == "GET":
            return jsonify({
                "enabled": chaos_enabled,
                "error_rate": _read_chaos_error_rate(state_path) if chaos_enabled else 0.0,
            }), 200

        if not chaos_enabled:
            return jsonify({
                "error": "Forbidden",
                "message": "Chaos endpoint is disabled; set ENABLE_CHAOS=true to enable fault injection",
                "status_code": 403,
            }), 403

        if not request.is_json:
            return jsonify({
                "error": "Bad Request",
                "message": "Content-Type must be application/json",
                "status_code": 400,
            }), 400

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "error_rate" not in payload:
            return jsonify({
                "error": "Bad Request",
                "message": "JSON body must contain 'error_rate' between 0.0 and 1.0",
                "status_code": 400,
            }), 400

        raw_rate = payload["error_rate"]
        if isinstance(raw_rate, bool) or not isinstance(raw_rate, (int, float)) or not (0.0 <= float(raw_rate) <= 1.0):
            return jsonify({
                "error": "Bad Request",
                "message": "'error_rate' must be a number between 0.0 and 1.0",
                "status_code": 400,
            }), 400

        rate = float(raw_rate)
        _write_chaos_error_rate(state_path, rate)
        logger.warning("Chaos error injection rate updated to %.2f", rate)
        return jsonify({
            "enabled": True,
            "error_rate": rate,
            "status": "chaos_updated",
        }), 200

    # Test route for verifying 500 internal server error handler in test environments
    if app.config.get("TESTING"):
        @app.route("/_test/error", methods=["GET"])
        def test_error_trigger() -> None:
            """Internal route to simulate an unexpected server exception."""
            raise RuntimeError("Deliberate test server exception")

    # -------------------------------------------------------------------------
    # Error Handlers
    # -------------------------------------------------------------------------

    @app.errorhandler(400)
    def bad_request_handler(error: Any) -> tuple[Response, int]:
        """Handle 400 Bad Request errors."""
        message = getattr(error, "description", str(error))
        return jsonify({
            "error": "Bad Request",
            "message": message,
            "status_code": 400,
        }), 400

    @app.errorhandler(404)
    def not_found_handler(error: Any) -> tuple[Response, int]:
        """Handle 404 Not Found errors."""
        message = getattr(error, "description", "The requested resource was not found on the server.")
        return jsonify({
            "error": "Not Found",
            "message": message,
            "status_code": 404,
        }), 404

    @app.errorhandler(405)
    def method_not_allowed_handler(error: Any) -> tuple[Response, int]:
        """Handle 405 Method Not Allowed errors."""
        message = getattr(error, "description", "The method is not allowed for the requested URL.")
        return jsonify({
            "error": "Method Not Allowed",
            "message": message,
            "status_code": 405,
        }), 405

    @app.errorhandler(500)
    def internal_server_error_handler(error: Any) -> tuple[Response, int]:
        """Handle 500 Internal Server errors."""
        logger.error("Internal server error: %s", error, exc_info=True)
        return jsonify({
            "error": "Internal Server Error",
            "message": "An unexpected error occurred on the server.",
            "status_code": 500,
        }), 500

    @app.errorhandler(Exception)
    def unhandled_exception_handler(error: Exception) -> tuple[Response, int]:
        """Fallback exception handler for unhandled exceptions."""
        if isinstance(error, HTTPException):
            return jsonify({
                "error": error.name,
                "message": error.description,
                "status_code": error.code,
            }), error.code or 500

        logger.error("Unhandled exception: %s", error, exc_info=True)
        return jsonify({
            "error": "Internal Server Error",
            "message": "An unexpected error occurred on the server.",
            "status_code": 500,
        }), 500

    return app


# Default application instance for WSGI servers (Gunicorn, uWSGI)
app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
