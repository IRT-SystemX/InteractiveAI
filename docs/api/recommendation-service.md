# Recommendation Service API

The Recommendation Service is called by the HMI module when an operator requests help. It asks the
use case's AI agents for recommendations and returns them to the HMI. For PowerGrid, several agents can
be configured (`RL_AGENT_API_URL`, `RL_AGENT_<n>_API_URL`, see `config/dev/cab-standalone/.secrets.example`);
the operator picks which ones to ask at the start of a session.

> **Note:** This API is called internally by the platform. External integrators interact with recommendations indirectly — by receiving the selected recommendation's actions at their simulator callback endpoint (`POST http://{Simulator_server}/api/v1/recommendations`).

**Base path:** `/cab_recommendation/api/v1`

---

## List the agents

```http
GET http://{Platform_Server}/cab_recommendation/api/v1/agents?use_case=PowerGrid
```

Returns the agents an operator can pick from:

```json
[
  { "id": "agent1", "name": "Deep Expert" },
  { "id": "agent4", "name": "A3S" }
]
```

---

## Ask for recommendations

The HMI asks the agents in the background and polls for their answers, so the recommendations of a fast
agent are shown while a slower one is still working.

### Start a job

```http
POST http://{Platform_Server}/cab_recommendation/api/v1/recommendation/jobs?use_case=PowerGrid
Content-Type: application/json
```

| Field | Type | Description | Required |
|---|---|---|---|
| `event` | object | The current event object | YES |
| `context` | object | The current context object | YES |
| `agents` | array of string | Ids of the agents to ask (from `GET /agents`); all of them when absent or empty | NO |
| `options` | object | Per-request tuning passed on to the agents, e.g. `{"kpi_prediction_steps": 6}` for A3S. Other agents ignore it | NO |
| `cognitive_snapshot` | object | The operator's cognitive state, sent only with the operator's consent | NO |

Answers at once with `202` and the job (see below).

### Poll the job

```http
GET http://{Platform_Server}/cab_recommendation/api/v1/recommendation/jobs/{job_id}
```

```json
{
  "id": "dece7301-6f2a-4f5b-bed0-848219851a67",
  "use_case": "PowerGrid",
  "status": "running",
  "agents": [
    { "id": "agent1", "name": "Deep Expert", "status": "done" },
    { "id": "agent4", "name": "A3S", "status": "pending" }
  ],
  "recommendations": [ ]
}
```

- `status` is `running` while an agent is `pending`, then `done`.
- An agent's `status` is `pending`, `done` or `failed` (error or timeout).
- `recommendations` holds those of the agents that have answered so far, in agent order.

### Synchronous variant

```http
POST http://{Platform_Server}/cab_recommendation/api/v1/recommendation?use_case=PowerGrid
```

Same request body; waits for every agent and returns the array of recommendations directly.

---

## Recommendation object

| Field | Type | Description |
|---|---|---|
| `title` | string | Short label displayed on the HMI |
| `description` | string | Detailed explanation of the recommendation |
| `use_case` | string | The use case, e.g. `PowerGrid` |
| `agent_type` | string | Kind of agent that made it, e.g. `IA` |
| `actions` | array | List of actions to send to the simulator when this recommendation is chosen |
| `kpis` | object | *(Optional)* KPIs to compare recommendations, e.g. `{"efficiency_of_the_reco": 0.89, "type_of_the_reco": "Topological"}` |
| `agent_id`, `agent_name` | string | The agent that made it (kept for the session log, not shown to the operator) |
| `recommendation_id` | string | Unique within a request |
| `branch_index`, `step`, `done`, `env_timestep` | integer, integer, boolean, integer | *(A3S only)* Which candidate, which rollout step, whether the episode ended, and the environment's timestep. The HMI lists step 1 of each candidate and plots the KPIs of all steps in the KPI projection chart |

### Example response

```json
[
  {
    "title": "Topological recommendation: Schematic acquisition at substation 11",
    "description": "Assign bus 1 to line (extremity) id 11, Assign bus 1 to line (origin) id 13",
    "use_case": "PowerGrid",
    "agent_type": "IA",
    "agent_id": "agent1",
    "agent_name": "Deep Expert",
    "recommendation_id": "agent1-0",
    "kpis": {
      "type_of_the_reco": "Topological",
      "efficiency_of_the_reco": 0.8976841568946838
    },
    "actions": [
      { "_set_topo_vect": [0, 0, 1, 1, 1, "..."], "_set_line_status": [0, 0, 0, "..."] }
    ]
  }
]
```

### Simulator callback

When the operator selects a recommendation, the platform forwards its `actions` array to your simulator:

```http
POST http://{Simulator_server}/api/v1/recommendations
Content-Type: application/json

{ "actions": [ ... ] }
```

You must implement this endpoint in your simulator.

---

## Postman collection

[Recommendation-service.postman_collection.json](../postman_collections/Recommendation-service.postman_collection.json)
