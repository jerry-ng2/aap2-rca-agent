"""Tests for the deterministic analysis pipeline entry conditions."""

import json
import socket
import urllib.error

import pytest

from rca.analysis.github_fetcher import GitHubAuthenticationError
from rca.analysis.pipeline import AnalysisPipelineError, run_analysis
from rca.config import Config


def _job_log(tmp_path, *, namespace: str = "sandbox-guid-1", cluster: str = "cluster-a"):
    path = tmp_path / "job.json"
    path.write_text(
        json.dumps(
            {
                "metadata": {
                    "job_metadata": {
                        "job_id": "123",
                        "guid": "guid-1",
                        "status": "failed",
                        "started": "2026-11-18T10:00:00Z",
                        "finished": "2026-11-18T10:10:00Z",
                        "sandbox_openshift_cluster": cluster,
                    }
                },
                "events": [{"stdout": f"namespace: {namespace}"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_fetch_with_job_log_requires_job_id(tmp_path) -> None:
    job_log = tmp_path / "job.json"
    job_log.write_text("{}", encoding="utf-8")
    config = Config.from_env(environment={"RCA_STATE_DIR": str(tmp_path)})

    with pytest.raises(AnalysisPipelineError, match="--fetch requires --job-id"):
        run_analysis(config=config, job_log=job_log, fetch=True)


def test_github_authentication_failure_skips_step_four(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = tmp_path / "job.json"
    job_log.write_text("{}", encoding="utf-8")
    config = Config.from_env(
        environment={
            "RCA_STATE_DIR": str(tmp_path),
            "GITHUB_TOKEN": "invalid-token",
        }
    )

    class FailingAnalyzer:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self):
            raise GitHubAuthenticationError("GitHub API authentication failed")

    monkeypatch.setattr("rca.analysis.pipeline.GitHubAnalyzer", FailingAnalyzer)

    artifacts = run_analysis(config=config, job_log=job_log)

    assert artifacts.github_fetch_history["skipped"] is True
    assert "authentication failed" in artifacts.github_fetch_history["reason"]


def test_splunk_unavailable_skips_step_two(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = tmp_path / "job.json"
    job_log.write_text("{}", encoding="utf-8")
    config = Config.from_env(
        environment={
            "RCA_STATE_DIR": str(tmp_path),
            "SPLUNK_HOST": "https://splunk.invalid",
            "SPLUNK_USERNAME": "user",
            "SPLUNK_PASSWORD": "password",
        }
    )

    def unavailable(*_args, **_kwargs):
        raise urllib.error.URLError(
            socket.gaierror(-2, "Name or service not known")
        )

    monkeypatch.setattr("rca.analysis.pipeline.fetch_correlated_logs", unavailable)

    artifacts = run_analysis(config=config, job_log=job_log)

    assert artifacts.splunk_logs["skipped"] is True
    assert "Name or service not known" in artifacts.splunk_logs["reason"]


UUID = "123e4567-e89b-12d3-a456-426614174000"


def test_cost_estimate_runs_as_step_4c(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    job_log = tmp_path / "job.json"
    job_log.write_text(
        '{"metadata": {"job_metadata": {"job_id": "1", "job_name": "RHPDS x-' + UUID + '-provision"}}}',
        encoding="utf-8",
    )
    config = Config.from_env(
        environment={"RCA_STATE_DIR": str(tmp_path), "REPORTING_MCP_TOKEN": "t"}
    )
    seen = {}

    def fake_estimate(_mcp, uuid, include_baseline=False):
        seen["uuid"] = uuid
        return {"estimate": {"cost_mid": 1.0}}

    monkeypatch.setattr("rca.analysis.pipeline.cost_estimate.connect", lambda _env: object())
    monkeypatch.setattr("rca.analysis.pipeline.cost_estimate.estimate", fake_estimate)

    artifacts = run_analysis(config=config, job_log=job_log, job_id="1")

    assert seen["uuid"] == UUID
    assert artifacts.cost_estimate == {"estimate": {"cost_mid": 1.0}}
    assert (artifacts.analysis_dir / "step4c_cost_estimate.json").is_file()


def test_cost_estimate_skipped_without_token(tmp_path) -> None:
    job_log = tmp_path / "job.json"
    job_log.write_text(
        '{"metadata": {"job_metadata": {"job_id": "1", "job_name": "x-' + UUID + '"}}}',
        encoding="utf-8",
    )
    config = Config.from_env(environment={"RCA_STATE_DIR": str(tmp_path)})

    artifacts = run_analysis(config=config, job_log=job_log, job_id="1")

    assert artifacts.cost_estimate["skipped"] is True
    assert "REPORTING_MCP_TOKEN" in artifacts.cost_estimate["reason"]


def test_splunk_validation_failure_uses_kubernetes_fallback(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = _job_log(tmp_path)
    config = Config.from_env(environment={"RCA_STATE_DIR": str(tmp_path)})
    calls = []

    class FakeK8sClient:
        def __init__(self, config, cluster):
            calls.append(cluster)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def fetch_correlated_evidence(self, job_context):
            return {
                "job_id": "123",
                "namespace": job_context["namespace"],
                "datasource": "k8s_live",
                "ocp_logs": [],
                "error_logs": [],
                "pods_found": [],
                "warning_events": [],
                "object_state": [],
                "errors": [],
                "skipped": False,
            }

    monkeypatch.setattr(Config, "validate_k8s", lambda self, cluster=None: [])
    monkeypatch.setattr("rca.analysis.pipeline.K8sClient", FakeK8sClient)

    artifacts = run_analysis(config=config, job_log=job_log)

    assert calls == ["cluster-a"]
    assert artifacts.splunk_logs["datasource"] == "k8s_live"
    assert "SPLUNK_HOST is required" in artifacts.splunk_logs["fallback_reason"]


def test_skipped_splunk_result_uses_kubernetes_fallback(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = _job_log(tmp_path)
    config = Config.from_env(
        environment={
            "RCA_STATE_DIR": str(tmp_path),
            "SPLUNK_HOST": "https://splunk.example.com",
            "SPLUNK_USERNAME": "user",
            "SPLUNK_PASSWORD": "password",
        }
    )

    class FakeK8sClient:
        def __init__(self, *_args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def fetch_correlated_evidence(self, _job_context):
            return {
                "job_id": "123",
                "datasource": "k8s_live",
                "ocp_logs": [],
                "error_logs": [],
                "pods_found": [],
                "warning_events": [],
                "object_state": [],
                "errors": [],
                "skipped": False,
            }

    monkeypatch.setattr(Config, "validate_k8s", lambda self, cluster=None: [])
    monkeypatch.setattr(
        "rca.analysis.pipeline.fetch_correlated_logs",
        lambda *_args: {
            "job_id": "123",
            "skipped": True,
            "reason": "Splunk query timed out",
            "ocp_logs": [],
            "error_logs": [],
            "pods_found": [],
        },
    )
    monkeypatch.setattr("rca.analysis.pipeline.K8sClient", FakeK8sClient)

    artifacts = run_analysis(config=config, job_log=job_log)

    assert artifacts.splunk_logs["datasource"] == "k8s_live"
    assert artifacts.splunk_logs["fallback_reason"] == "Splunk query timed out"


def test_splunk_auth_error_without_evidence_uses_kubernetes_fallback(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = _job_log(tmp_path)
    config = Config.from_env(
        environment={
            "RCA_STATE_DIR": str(tmp_path),
            "SPLUNK_HOST": "https://splunk.example.com",
            "SPLUNK_USERNAME": "user",
            "SPLUNK_PASSWORD": "password",
        }
    )

    class FakeK8sClient:
        def __init__(self, *_args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def fetch_correlated_evidence(self, _job_context):
            return {
                "job_id": "123",
                "datasource": "k8s_live",
                "ocp_logs": [],
                "error_logs": [],
                "pods_found": [],
                "warning_events": [],
                "object_state": [],
                "errors": [],
                "skipped": False,
            }

    monkeypatch.setattr(Config, "validate_k8s", lambda self, cluster=None: [])
    monkeypatch.setattr(
        "rca.analysis.pipeline.fetch_correlated_logs",
        lambda *_args: {
            "job_id": "123",
            "datasource": "splunk",
            "ocp_logs": [],
            "error_logs": [],
            "pods_found": [],
            "errors": ["Namespace query failed: HTTP Error 403: Forbidden"],
        },
    )
    monkeypatch.setattr("rca.analysis.pipeline.K8sClient", FakeK8sClient)

    artifacts = run_analysis(config=config, job_log=job_log)

    assert artifacts.splunk_logs["datasource"] == "k8s_live"
    assert "HTTP Error 403" in artifacts.splunk_logs["fallback_reason"]


def test_successful_splunk_query_does_not_use_kubernetes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = _job_log(tmp_path)
    config = Config.from_env(
        environment={
            "RCA_STATE_DIR": str(tmp_path),
            "SPLUNK_HOST": "https://splunk.example.com",
            "SPLUNK_USERNAME": "user",
            "SPLUNK_PASSWORD": "password",
        }
    )

    class UnexpectedK8sClient:
        def __init__(self, *_args):
            raise AssertionError("Kubernetes fallback should not run")

    monkeypatch.setattr(
        "rca.analysis.pipeline.fetch_correlated_logs",
        lambda *_args: {
            "job_id": "123",
            "ocp_logs": [],
            "error_logs": [],
            "pods_found": [],
        },
    )
    monkeypatch.setattr("rca.analysis.pipeline.K8sClient", UnexpectedK8sClient)

    artifacts = run_analysis(config=config, job_log=job_log)

    assert artifacts.splunk_logs["datasource"] == "splunk"
    assert artifacts.splunk_logs.get("skipped") is None


def test_both_sources_unavailable_preserves_degraded_result(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = _job_log(tmp_path)
    config = Config.from_env(environment={"RCA_STATE_DIR": str(tmp_path)})
    monkeypatch.setattr(
        Config,
        "validate_k8s",
        lambda self, cluster=None: ["KUBECONFIG_PATH is required for Kubernetes fallback"],
    )

    artifacts = run_analysis(config=config, job_log=job_log)

    assert artifacts.splunk_logs["skipped"] is True
    assert artifacts.splunk_logs["datasource"] == "unavailable"
    assert "SPLUNK_HOST is required" in artifacts.splunk_logs["reason"]
    assert "KUBECONFIG_PATH is required" in artifacts.splunk_logs["reason"]


def test_kubernetes_permission_failure_preserves_degraded_result(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_log = _job_log(tmp_path)
    config = Config.from_env(environment={"RCA_STATE_DIR": str(tmp_path)})

    class ForbiddenK8sClient:
        def __init__(self, *_args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def fetch_correlated_evidence(self, _job_context):
            return {
                "job_id": "123",
                "datasource": "k8s_live",
                "skipped": True,
                "reason": "Kubernetes evidence unavailable",
                "errors": ["Kubernetes API permission denied (403): Forbidden"],
                "ocp_logs": [],
                "error_logs": [],
                "pods_found": [],
                "warning_events": [],
                "object_state": [],
            }

    monkeypatch.setattr(Config, "validate_k8s", lambda self, cluster=None: [])
    monkeypatch.setattr("rca.analysis.pipeline.K8sClient", ForbiddenK8sClient)

    artifacts = run_analysis(config=config, job_log=job_log)

    assert artifacts.splunk_logs["skipped"] is True
    assert artifacts.splunk_logs["datasource"] == "unavailable"
    assert "permission denied (403)" in artifacts.splunk_logs["reason"]
    assert "permission denied (403)" in artifacts.splunk_logs["errors"][-1]
