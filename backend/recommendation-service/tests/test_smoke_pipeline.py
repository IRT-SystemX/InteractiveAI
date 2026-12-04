"""Smoke test: post a context, stub out the RL agent, expect its recommendations back."""
import json

POWERGRID_BEARER_TOKEN = "dummy-token-see-PowerGrid_auth_mocker-fixture"

# What an A3S agent answers: one candidate rolled out over two steps
A3S_PARADES = [
    {
        "title": "Reconfigure substation 4",
        "description": "Rollout step 1",
        "use_case": "PowerGrid",
        "agent_type": "IA",
        "actions": [{"set_bus": {}}],
        "kpis": {"efficiency_of_the_reco": 0.8},
        "branch_index": 0,
        "step": 1,
        "done": False,
        "env_timestep": 12,
    },
    {
        "title": "Reconfigure substation 4",
        "description": "Rollout step 2",
        "use_case": "PowerGrid",
        "agent_type": "IA",
        "actions": [{"set_bus": {}}],
        "kpis": {"efficiency_of_the_reco": 0.7},
        "branch_index": 0,
        "step": 2,
        "done": True,
        "env_timestep": 13,
    },
]


def test_pipeline_smoke_context_to_recommendation(
    client, create_usecases, PowerGrid_auth_mocker, mocker
):
    # Return copies: the manager tags the parades in place
    mocker.patch(
        "resources.PowerGrid.manager.PowerGridManager._get_rl_parades",
        side_effect=lambda agent, request_data: [dict(p) for p in A3S_PARADES],
    )

    with open("tests/tests_resources/PowerGrid_recommendation.json") as json_file:
        payload = json.load(json_file)

    headers = {"Authorization": f"Bearer {POWERGRID_BEARER_TOKEN}"}
    response = client.post(
        "/api/v1/recommendation?use_case=PowerGrid",
        headers=headers,
        json=payload,
    )

    assert response.status_code == 200
    recommendations = response.get_json()
    assert len(recommendations) == len(A3S_PARADES)

    for reco in recommendations:
        assert reco["use_case"] == "PowerGrid"
        assert reco["agent_type"] == "IA"
        assert reco["title"]
        assert "efficiency_of_the_reco" in reco["kpis"]
        assert reco["agent_id"] == "agent1"

    # The A3S rollout fields survive the response schema
    assert [(r["branch_index"], r["step"], r["done"], r["env_timestep"]) for r in recommendations] == [
        (0, 1, False, 12),
        (0, 2, True, 13),
    ]