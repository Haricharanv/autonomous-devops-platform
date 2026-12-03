"""Unit tests for the AI Decision Engine, MetricsCollector, ActionExecutor, Notifier, and AnomalyDetector."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
import yaml

ENGINE_DIR = Path(__file__).resolve().parent.parent
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from action_executor import ActionExecutor  # noqa: E402
from anomaly_detector import AnomalyDetector  # noqa: E402
from decision_engine import Decision, DecisionEngine  # noqa: E402
from metrics_collector import MetricsCollector, MetricsCollectorError  # noqa: E402
from notifier import Notifier  # noqa: E402


def _write_config(tmp_path: Path, overrides: Dict[str, Any] | None = None) -> Path:
    cfg: Dict[str, Any] = {
        "prometheus": {"url": "http://localhost:9090", "query_interval": 30, "k8s_fallback": True},
        "thresholds": {
            "cpu_high": 80,
            "cpu_low": 20,
            "memory_high": 85,
            "error_rate_high": 10,
            "pod_restart_max": 3,
            "latency_p95_max": 1.0,
        },
        "scaling": {
            "min_replicas": 2,
            "max_replicas": 10,
            "scale_up_count": 2,
            "scale_down_count": 1,
            "cooldown_period": 300,
            "sync_hpa": True,
        },
        "actions": {
            "kubectl_path": "kubectl",
            "ansible_path": "ansible-playbook",
            "ansible_playbooks_dir": str(ENGINE_DIR.parent / "ansible" / "playbooks"),
            "namespace": "devops-platform",
            "deployment": "devops-demo-app",
        },
        "notifications": {
            "enabled": True,
            "slack_webhook": "",
            "log_file": str(tmp_path / "ai_actions.log"),
        },
        "ml": {
            "enabled": False,
            "anomaly_model_path": str(tmp_path / "anomaly.pkl"),
        },
    }
    if overrides:
        for section, vals in overrides.items():
            if isinstance(vals, dict) and isinstance(cfg.get(section), dict):
                cfg[section].update(vals)
            else:
                cfg[section] = vals

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg_path


def _base_metrics(**overrides: Any) -> Dict[str, Any]:
    snap: Dict[str, Any] = {
        "timestamp": time.time(),
        "cpu_usage": 40.0,
        "memory_usage": 50.0,
        "error_rate": 0.5,
        "request_rate": 15.0,
        "pod_restarts": {"devops-demo-app-1": 0},
        "max_pod_restarts": 0,
        "pod_count": 2,
        "latency_p95": 0.1,
        "source": "prometheus",
        "collected": True,
    }
    snap.update(overrides)
    return snap


# -----------------------------------------------------------------------------
# DecisionEngine Rules & Cooldown Tests
# -----------------------------------------------------------------------------

def test_decision_engine_rules_all_six_triggers(tmp_path: Path) -> None:
    """Verify scale_up, scale_down, rollback, and restart triggers plus priority sorting."""
    cfg_path = _write_config(tmp_path)
    engine = DecisionEngine(config_path=str(cfg_path), dry_run=True)

    # Healthy baseline -> no decisions
    assert engine.analyze(_base_metrics()) == []

    # Rule 1: High CPU triggers scale_up
    cpu_decisions = engine.analyze(_base_metrics(cpu_usage=90.0, pod_count=2))
    assert len(cpu_decisions) == 1
    assert cpu_decisions[0].action == "scale_up"

    # Rule 2: Low CPU triggers scale_down only when above min_replicas
    assert engine.analyze(_base_metrics(cpu_usage=10.0, pod_count=2)) == []
    down_decisions = engine.analyze(_base_metrics(cpu_usage=10.0, pod_count=4))
    assert len(down_decisions) == 1
    assert down_decisions[0].action == "scale_down"

    # Rule 3 + Rule 6: Memory and latency combine into a single scale_up
    combined = engine.analyze(_base_metrics(memory_usage=92.0, latency_p95=1.8, pod_count=3))
    assert len(combined) == 1
    assert combined[0].action == "scale_up"
    assert "High memory" in combined[0].reason and "High latency" in combined[0].reason

    # Rule 4 + Rule 5 + Rule 1: critical decisions sort before high priority
    multi = engine.analyze(
        _base_metrics(cpu_usage=95.0, error_rate=25.0, max_pod_restarts=5, pod_count=2)
    )
    actions = [d.action for d in multi]
    assert actions[:2] == ["rollback", "restart"]
    assert actions[2] == "scale_up"


def test_decision_engine_skips_scale_up_when_pod_count_zero(tmp_path: Path) -> None:
    """Ensure pod_count == 0 does not trigger bogus scale_up decisions."""
    cfg_path = _write_config(tmp_path)
    engine = DecisionEngine(config_path=str(cfg_path), dry_run=True)

    assert engine.analyze(_base_metrics(cpu_usage=95.0, pod_count=0)) == []


def test_run_once_skips_when_metrics_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify run_once aborts analysis when collected is False."""
    cfg_path = _write_config(tmp_path)
    engine = DecisionEngine(config_path=str(cfg_path), dry_run=True)

    monkeypatch.setattr(
        engine.metrics_collector,
        "get_all_metrics",
        lambda ns, dep: _base_metrics(cpu_usage=95.0, error_rate=50.0, collected=False, source="unavailable"),
    )
    assert engine.run_once() == []


def test_cooldown_enforced_only_after_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify cooldown applies on successful actions and does not block retries on failures."""
    cfg_path = _write_config(tmp_path, {"scaling": {"cooldown_period": 300}})
    engine = DecisionEngine(config_path=str(cfg_path), dry_run=False)

    monkeypatch.setattr(
        engine.metrics_collector,
        "get_all_metrics",
        lambda ns, dep: _base_metrics(error_rate=30.0),
    )

    # First execution fails -> rollback should NOT enter cooldown
    monkeypatch.setattr(engine.action_executor, "rollback", lambda revision=None: False)
    engine.run_once()
    assert "rollback" not in engine.last_action_time
    assert engine.check_cooldown("rollback") is True

    # Next execution succeeds -> rollback enters cooldown and blocks immediate repeat
    monkeypatch.setattr(engine.action_executor, "rollback", lambda revision=None: True)
    engine.run_once()
    assert "rollback" in engine.last_action_time
    assert engine.check_cooldown("rollback") is False


# -----------------------------------------------------------------------------
# ActionExecutor Tests
# -----------------------------------------------------------------------------

def test_action_executor_dry_run_and_ansible_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify dry-run simulation and app_namespace/app_name extra vars."""
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["_config_dir"] = str(tmp_path)

    executor = ActionExecutor(cfg, dry_run=True)
    res = executor.execute(Decision(action="scale_up", reason="High CPU", priority="high", details={"replicas_to_add": 2}))
    assert res.success is True
    assert "[DRY-RUN]" in res.output
    assert "replicas=4" in res.command
    assert "app_namespace=devops-platform" in res.command
    assert "app_name=devops-demo-app" in res.command


def test_action_executor_respects_bounds_and_hpa_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify scale_up/down clamp replicas and patch HPA minReplicas when present."""
    cfg_path = _write_config(tmp_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["_config_dir"] = str(tmp_path)

    executor = ActionExecutor(cfg, dry_run=False)
    monkeypatch.setattr(executor, "get_current_replicas", lambda: 2)

    commands_run: List[List[str]] = []

    def fake_run(cmd: List[str], timeout: int = 60):
        commands_run.append(cmd)
        if cmd[:3] == ["kubectl", "get", "hpa"]:
            return 0, json.dumps({"spec": {"minReplicas": 2, "maxReplicas": 10}}), ""
        return 0, "scaled", ""

    monkeypatch.setattr(executor, "_run_command", fake_run)
    monkeypatch.setattr(executor, "_has_ansible_playbook", lambda name: None)

    assert executor.scale_up(replicas_to_add=2) is True
    patch_cmds = [c for c in commands_run if "patch" in c]
    scale_cmds = [c for c in commands_run if "scale" in c]
    assert len(patch_cmds) == 1 and '"minReplicas": 4' in patch_cmds[0][-1]
    assert len(scale_cmds) == 1 and "--replicas=4" in scale_cmds[0]


# -----------------------------------------------------------------------------
# MetricsCollector & Fallback Tests
# -----------------------------------------------------------------------------

def test_metrics_collector_kubectl_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MetricsCollector falls back cleanly to kubectl pods + top when Prometheus is down."""
    collector = MetricsCollector(prometheus_url="http://127.0.0.1:59999", k8s_fallback=True)
    monkeypatch.setattr(collector, "is_prometheus_reachable", lambda: False)

    pods_payload = {
        "items": [
            {
                "metadata": {"name": "devops-demo-app-abc"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"restartCount": 1}],
                },
                "spec": {
                    "containers": [{"resources": {"limits": {"cpu": "500m", "memory": "256Mi"}}}]
                },
            },
            {
                "metadata": {"name": "devops-demo-app-def"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"restartCount": 2}],
                },
                "spec": {
                    "containers": [{"resources": {"limits": {"cpu": "500m", "memory": "256Mi"}}}]
                },
            },
        ]
    }

    def fake_kubectl(args: List[str], timeout: int = 10):
        if args[:2] == ["get", "pods"]:
            return 0, json.dumps(pods_payload), ""
        if args[:2] == ["top", "pods"]:
            return 0, "devops-demo-app-abc 250m 128Mi\ndevops-demo-app-def 250m 128Mi", ""
        return 1, "", "unsupported"

    monkeypatch.setattr(collector, "_run_kubectl", fake_kubectl)
    snap = collector.get_all_metrics("devops-platform", "devops-demo-app")

    assert snap["collected"] is True
    assert snap["source"] == "kubectl"
    assert snap["pod_count"] == 2
    assert snap["max_pod_restarts"] == 2
    assert snap["cpu_usage"] == 50.0
    assert snap["memory_usage"] == 50.0


def test_metrics_collector_unavailable_without_prom_or_kubectl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify unavailable snapshot marks collected=False when both sources fail."""
    collector = MetricsCollector(prometheus_url="http://127.0.0.1:59999", k8s_fallback=True)
    monkeypatch.setattr(collector, "is_prometheus_reachable", lambda: False)
    monkeypatch.setattr(collector, "_run_kubectl", lambda args, timeout=10: (1, "", "no cluster"))

    snap = collector.get_all_metrics("devops-platform", "devops-demo-app")
    assert snap["collected"] is False
    assert snap["source"] == "unavailable"


# -----------------------------------------------------------------------------
# AnomalyDetector & Notifier Tests
# -----------------------------------------------------------------------------

def test_anomaly_detector_train_detect_and_persistence(tmp_path: Path) -> None:
    """Verify IsolationForest training, inference, save, and reload."""
    model_file = tmp_path / "model.pkl"
    detector = AnomalyDetector(model_path=str(model_file), contamination=0.1, auto_load=False)

    normal_history = [
        _base_metrics(cpu_usage=30.0 + (i % 5), memory_usage=40.0 + (i % 3), request_rate=20.0, latency_p95=0.05)
        for i in range(15)
    ]
    assert detector.train(normal_history) is True
    assert detector.is_trained is True
    assert model_file.is_file()

    reloaded = AnomalyDetector(model_path=str(model_file), auto_load=True)
    assert reloaded.is_trained is True
    is_anom, score = reloaded.detect(
        _base_metrics(cpu_usage=99.0, memory_usage=98.0, error_rate=40.0, latency_p95=4.5),
        previous_metrics=normal_history[-1],
        window=normal_history[-5:],
    )
    assert isinstance(is_anom, bool)
    assert 0.0 <= score <= 1.0


def test_notifier_writes_structured_audit_log(tmp_path: Path) -> None:
    """Verify Notifier formats and appends JSON entries relative to config dir."""
    log_path = tmp_path / "logs" / "actions.log"
    notifier = Notifier({
        "_config_dir": str(tmp_path),
        "notifications": {
            "enabled": True,
            "slack_webhook": "",
            "log_file": "logs/actions.log",
        },
    })
    dec = Decision(action="scale_up", reason="High CPU", priority="high", metrics_snapshot=_base_metrics())
    res = MagicMock(success=True, action="scale_up", output="Scaled to 4", command="kubectl scale", error=None, timestamp="2026-01-01T00:00:00Z")

    notifier.notify(dec, res)
    assert log_path.is_file()
    entry = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert entry["action"] == "scale_up"
    assert entry["success"] is True


def test_notifier_streams_event_to_dashboard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Notifier posts decision JSON to dashboard_url/api/events."""
    notifier = Notifier({
        "_config_dir": str(tmp_path),
        "notifications": {
            "enabled": True,
            "slack_webhook": "",
            "dashboard_url": "http://127.0.0.1:5000",
            "log_file": "actions.log",
        },
    })
    sent: Dict[str, Any] = {}

    def fake_post(url: str, json: Dict[str, Any], headers: Dict[str, str], timeout: float):
        sent["url"] = url
        sent["payload"] = json
        return MagicMock(status_code=201)

    monkeypatch.setattr(notifier.session, "post", fake_post)
    dec = Decision(action="rollback", reason="5xx > 10%", priority="critical", metrics_snapshot=_base_metrics())
    res = MagicMock(success=True, action="rollback", output="Rolled back", timestamp="2026-01-01T00:00:00Z")

    assert notifier.send_dashboard_event(dec, res) is True
    assert sent["url"] == "http://127.0.0.1:5000/api/events"
    assert sent["payload"]["action"] == "rollback"

