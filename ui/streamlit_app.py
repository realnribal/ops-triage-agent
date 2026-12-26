"""Lightweight demo UI. Talks to the triage API over HTTP only.

Run locally:
    streamlit run ui/streamlit_app.py
"""

from __future__ import annotations

import json
import os
from typing import Any
from uuid import uuid4

import httpx

PII_EXAMPLE = (
    "checkout-api keeps restarting. Contact oncall@examplecorp.internal "
    "with Authorization: Bearer hf_DEMO_PII_TOKEN_NOT_REAL from client_ip=192.168.10.24"
)


def api_base_url() -> str:
    try:
        import streamlit as st

        secret = st.secrets.get("API_BASE_URL")
        if secret:
            return str(secret).rstrip("/")
    except Exception:
        pass
    return os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def api_request(method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 180.0) -> Any:
    url = f"{api_base_url()}{path}"
    with httpx.Client(timeout=timeout) as client:
        response = client.request(method, url, json=payload)
        response.raise_for_status()
        if not response.content:
            return None
        return response.json()


def redacted_count(run: dict[str, Any]) -> int:
    total = 0
    for event in run.get("trace") or []:
        total += int((event.get("detail") or {}).get("redacted_count") or 0)
    return total


def webhook_payload(scenario: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": scenario["alert_name"],
                    "service": scenario["service"],
                    "scenario_id": scenario["scenario_id"],
                    "severity": scenario.get("severity", "warning"),
                },
                "annotations": {"summary": message or scenario["summary"]},
                "fingerprint": f"ui-{uuid4().hex[:10]}",
            }
        ],
    }


def render() -> None:
    import streamlit as st

    st.set_page_config(page_title="Ops Triage Agent", layout="wide")
    st.title("Ops Triage Agent")
    st.caption("Démo : diagnostic, pause humaine, puis remédiation simulée. Les incidents sont synthétiques.")

    if "run_id" not in st.session_state:
        st.session_state.run_id = ""
    if "message" not in st.session_state:
        st.session_state.message = ""

    with st.sidebar:
        st.header("État du service")
        try:
            health = api_request("GET", "/health", timeout=10)
            usage = api_request("GET", "/usage", timeout=10)
            st.success(f"API OK · {health.get('version')} · {health.get('llm_model')}")
            st.caption(f"Runbooks indexés : {health.get('runbook_chunks')} · LLM configuré : {health.get('llm_configured')}")
            limits = usage.get("limits") or {}
            calls = int(usage.get("llm_calls") or 0)
            max_calls = int(limits.get("max_daily_llm_calls") or 1)
            cost = float(usage.get("cost_usd") or 0)
            max_budget = float(limits.get("max_daily_budget_usd") or 1)
            st.metric("Appels LLM du jour", f"{calls} / {max_calls}")
            st.progress(min(calls / max_calls, 1.0))
            st.metric("Budget du jour", f"{cost:.4f} / {max_budget:.2f} USD")
            st.progress(min(cost / max_budget, 1.0) if max_budget else 0.0)
        except Exception as exc:
            st.error(f"API injoignable ({api_base_url()}) : {exc}")
            st.stop()

        st.header("Utilisateur")
        user_id = st.selectbox("user_id", ["alice", "bob"])
        st.subheader("Préférence utilisateur")
        try:
            st.json(api_request("GET", f"/memory/users/{user_id}", timeout=10))
        except Exception as exc:
            st.warning(str(exc))
        pref_key = st.text_input("Clé de préférence", value="language")
        pref_value = st.text_input("Valeur", value="fr")
        if st.button("Enregistrer la préférence"):
            api_request("POST", f"/memory/users/{user_id}", {"key": pref_key, "value": pref_value})
            st.rerun()

        st.subheader("Note d'équipe")
        try:
            st.json(api_request("GET", "/memory/team", timeout=10))
        except Exception as exc:
            st.warning(str(exc))
        team_key = st.text_input("Clé d'équipe", value="known_pattern")
        team_value = st.text_input("Note", value="checkout-api leaks after cache warmup")
        if st.button("Enregistrer la note d'équipe"):
            api_request("POST", "/memory/team", {"key": team_key, "value": team_value})
            st.rerun()

    st.header("1. Déclencher un incident")
    scenarios = api_request("GET", "/scenarios", timeout=10)
    labels = {f"{item['scenario_id']} — {item['title']}": item for item in scenarios}
    chosen = labels[st.selectbox("Scénario", list(labels))]
    channel = st.radio("Canal", ["Chat Web /chat", "Webhook Alerte /webhooks/alert"], horizontal=True)
    if st.button("Ajouter un exemple avec email/token pour tester le masquage PII"):
        st.session_state.message = PII_EXAMPLE
    message = st.text_area("Message optionnel", key="message")
    if st.button("Lancer le triage", type="primary"):
        with st.spinner("Triage en cours…"):
            if channel.startswith("Chat"):
                run = api_request(
                    "POST",
                    "/chat?wait=true",
                    {
                        "scenario_id": chosen["scenario_id"],
                        "message": message or "Please triage this incident.",
                        "user_id": user_id,
                    },
                )
            else:
                run = api_request("POST", "/webhooks/alert?wait=true", webhook_payload(chosen, message))
        st.session_state.run_id = run["run_id"]
        st.rerun()

    st.header("2. Pause et validation humaine")
    run_id = st.text_input("run_id", value=st.session_state.run_id)
    if st.button("Recharger depuis le checkpoint SQLite"):
        st.session_state.run_id = run_id
        st.rerun()

    run = None
    if st.session_state.run_id:
        try:
            run = api_request("GET", f"/runs/{st.session_state.run_id}", timeout=15)
        except Exception as exc:
            st.error(f"Impossible de lire le run : {exc}")

    if run:
        st.write(f"**Statut :** `{run.get('status')}` · **run_id :** `{run.get('run_id')}`")
        if run.get("error"):
            st.error(run["error"])
        diagnosis = run.get("diagnosis") or {}
        proposal = run.get("proposal") or {}
        if diagnosis:
            st.subheader("Diagnostic")
            st.write(diagnosis.get("root_cause"))
            st.caption(f"Confiance : {diagnosis.get('confidence')} · Analyseur : {diagnosis.get('analyzer')}")
            st.write("Runbooks cités :", ", ".join(diagnosis.get("cited_runbooks") or []) or "aucun")
            st.write(f"Éléments PII masqués : **{redacted_count(run)}**")
        if proposal:
            st.subheader("Action proposée")
            st.write(f"`{proposal.get('action')}` sur `{proposal.get('target')}` · risque **{proposal.get('risk_level')}**")
            st.write(proposal.get("rationale"))
            st.caption(proposal.get("rollback_note") or "")

        waiting = run.get("status") == "waiting_approval"
        approve, reject = st.columns(2)
        if approve.button("Approuver l'action", disabled=not waiting):
            api_request(
                "POST",
                f"/runs/{run['run_id']}/decision",
                {"approved": True, "reviewer": user_id, "comment": "approved from demo UI"},
            )
            st.rerun()
        if reject.button("Refuser l'action", disabled=not waiting):
            api_request(
                "POST",
                f"/runs/{run['run_id']}/decision",
                {"approved": False, "reviewer": user_id, "comment": "rejected from demo UI"},
            )
            st.rerun()
        if run.get("execution"):
            st.success(f"Remédiation exécutée une fois · reçu `{run['execution'].get('receipt_id')}`")

        st.header("3. Observabilité et évaluation en ligne")
        score = run.get("eval_score") or {}
        if score:
            st.metric("Score d'évaluation", score.get("score"))
            st.json(score.get("checks") or {})
        try:
            trace = api_request("GET", f"/runs/{run['run_id']}/trace", timeout=15)
        except Exception as exc:
            trace = None
            st.warning(f"Trace indisponible : {exc}")
        if trace:
            st.caption(
                f"trace_id `{trace.get('trace_id')}` · latence totale {trace.get('total_latency_ms')} ms · "
                f"coût estimé {trace.get('estimated_cost_usd')} USD · taux d'échec {trace.get('failure_rate')}"
            )
            st.dataframe(
                [
                    {
                        "étape": span.get("name"),
                        "latence_ms": span.get("latency_ms"),
                        "tokens_entrée": span.get("input_tokens"),
                        "tokens_sortie": span.get("output_tokens"),
                        "coût": span.get("estimated_cost_usd"),
                        "statut": span.get("status"),
                    }
                    for span in trace.get("spans") or []
                ],
                use_container_width=True,
            )
            st.download_button(
                "Télécharger le JSON de trace",
                data=json.dumps(trace, ensure_ascii=False, indent=2),
                file_name=f"{run['run_id']}-trace.json",
                mime="application/json",
            )


if __name__ == "__main__":
    render()
