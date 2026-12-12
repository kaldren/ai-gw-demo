# /// script
# requires-python = ">=3.12"
# dependencies = ["azure-identity>=1.27", "httpx>=0.28"]
# ///
"""Creates the lab's Microsoft Entra Agent ID objects with Microsoft Graph, and writes their IDs for infra.bicep.

    uv run agent_id.py <resource group>         # deploy.sh runs this between its two Bicep passes

It is safe to run again: it finds what exists by display name and only adds what is missing. What it creates:

  blueprint "a2a-lab concierge"  trusts the concierge app's managed identity (federated identity credential)
    agent identity concierge-retail      Orders.Read and Orders.Write on the orders agent
    agent identity concierge-readonly    Orders.Read only
    agent identity concierge-partner     no app role
    agent identity concierge-unapproved  nothing at all (and no Azure roles, see infra.bicep)
  blueprint "a2a-lab orders"     trusts the orders app's managed identity, and is the orders agent's API:
                                 api://<app id>, with the app roles Orders.Read and Orders.Write
    agent identity orders-agent

Graph objects aren't Azure resources, so Bicep can't create them here. The Azure role grants (who may call the
model and which MCP server) are in infra.bicep, because they are on Azure resources.
You are the sponsor and owner of everything it creates. Needs Agent ID Developer or Application Administrator.
"""

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
from azure.identity import AzureCliCredential

GRAPH = "https://graph.microsoft.com/v1.0"
OUT = Path(__file__).parent / ".agent-id.json"

BLUEPRINTS = {
    "concierge": {
        "name": "a2a-lab concierge",
        "identity_output": "conciergePrincipalId",
        "agents": ["concierge-retail", "concierge-readonly", "concierge-partner", "concierge-unapproved"],
    },
    "orders": {
        "name": "a2a-lab orders",
        "identity_output": "ordersPrincipalId",
        "agents": ["orders-agent"],
        "app_roles": [
            {"value": "Orders.Read", "displayName": "Read orders", "description": "Ask the orders agent about orders."},
            {"value": "Orders.Write", "displayName": "Change orders",
             "description": "Ask the orders agent to create, change or delete orders."},
        ],
    },
}
ROLE_GRANTS = [  # (agent identity, blueprint whose API, app role)
    ("concierge-retail", "orders", "Orders.Read"),
    ("concierge-retail", "orders", "Orders.Write"),
    ("concierge-readonly", "orders", "Orders.Read"),
]

token = AzureCliCredential().get_token("https://graph.microsoft.com/.default").token
http = httpx.Client(headers={"Authorization": f"Bearer {token}", "OData-Version": "4.0"}, timeout=30)


def graph(method: str, path: str, body: dict | None = None) -> dict:
    """One Graph call. Retries for a while when a new object isn't visible yet (Graph is eventually consistent)."""
    for attempt in range(8):
        response = http.request(method, f"{GRAPH}{path}", json=body)
        if response.status_code < 300:
            return response.json() if response.content else {}
        retry = response.status_code in (404, 429, 503) or (response.status_code == 400 and "does not exist" in response.text.lower())
        if not retry or attempt == 7:
            sys.exit(f"{method} {path} failed with {response.status_code}: {response.text[:500]}")
        time.sleep(min(2 ** attempt, 30))
    return {}


def first(path: str) -> dict | None:
    values = graph("GET", path).get("value", [])
    return values[0] if values else None


def say(text: str) -> None:
    print(f"  {text}", flush=True)


def deployment_output(rg: str, name: str) -> str:
    return subprocess.run(
        ["az", "deployment", "group", "show", "-g", rg, "-n", "a2a-lab", "--query", f"properties.outputs.{name}.value", "-o", "tsv"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def ensure_blueprint(name: str, sponsor: str) -> dict:
    found = first(f"/applications/microsoft.graph.agentIdentityBlueprint?$filter=displayName eq '{name}'")
    if found:
        say(f"blueprint {name}: exists")
        return graph("GET", f"/applications/{found['id']}")
    say(f"blueprint {name}: creating")
    user = f"{GRAPH}/users/{sponsor}"
    return graph("POST", "/applications/microsoft.graph.agentIdentityBlueprint",
                 {"displayName": name, "sponsors@odata.bind": [user], "owners@odata.bind": [user]})


def ensure_blueprint_principal(blueprint: dict) -> dict:
    """Not created with the blueprint. Agent identities can't be created without it."""
    found = first(f"/servicePrincipals?$filter=appId eq '{blueprint['appId']}'")
    if found:
        return found
    say("  blueprint principal: creating")
    return graph("POST", "/servicePrincipals/microsoft.graph.agentIdentityBlueprintPrincipal", {"appId": blueprint["appId"]})


def ensure_federated_credential(blueprint: dict, tenant: str, principal_id: str) -> None:
    """Lets the container app's managed identity act as the blueprint. No secret exists anywhere."""
    body = {
        "name": "container-app-managed-identity",
        "issuer": f"https://login.microsoftonline.com/{tenant}/v2.0",
        "subject": principal_id,  # the managed identity's object (principal) ID
        "audiences": ["api://AzureADTokenExchange"],
    }
    path = f"/applications/{blueprint['id']}/federatedIdentityCredentials"
    existing = next((f for f in graph("GET", path).get("value", []) if f["name"] == body["name"]), None)
    if existing and existing["subject"] == principal_id:
        return
    if existing:
        say("  federated credential: managed identity changed, updating")
        graph("PATCH", f"{path}/{existing['id']}", {"subject": principal_id})
    else:
        say("  federated credential: creating")
        graph("POST", path, body)


def ensure_api(blueprint: dict, wanted: list[dict]) -> dict[str, str]:
    """Makes the blueprint an API (api://<app id>) with app roles that only applications can hold. Returns value -> id."""
    roles = list(blueprint.get("appRoles", []))
    missing = [w for w in wanted if not any(r["value"] == w["value"] for r in roles)]
    uri = f"api://{blueprint['appId']}"
    if missing or uri not in blueprint.get("identifierUris", []):
        say(f"  API {uri} with app roles {', '.join(w['value'] for w in wanted)}: setting")
        roles += [{**w, "id": str(uuid.uuid4()), "allowedMemberTypes": ["Application"], "isEnabled": True} for w in missing]
        graph("PATCH", f"/applications/{blueprint['id']}",
              {"identifierUris": [uri], "api": {"requestedAccessTokenVersion": 2}, "appRoles": roles})
    return {r["value"]: r["id"] for r in roles}


def ensure_agent(name: str, blueprint: dict, sponsor: str) -> dict:
    fields = "$select=id,appId,displayName,agentIdentityBlueprintId"  # the default response has no appId
    found = first(f"/servicePrincipals/microsoft.graph.agentIdentity?$filter=displayName eq '{name}'&{fields}")
    if found and found.get("agentIdentityBlueprintId") == blueprint["appId"]:
        say(f"  agent identity {name}: exists")
        return found
    say(f"  agent identity {name}: creating")
    created = graph("POST", "/servicePrincipals/microsoft.graph.agentIdentity", {
        "displayName": name,
        "agentIdentityBlueprintId": blueprint["appId"],
        "sponsors@odata.bind": [f"{GRAPH}/users/{sponsor}"],
    })
    return graph("GET", f"/servicePrincipals/{created['id']}?{fields}")


def ensure_role_grant(agent: dict, api_principal: dict, role_id: str, label: str) -> None:
    assigned = graph("GET", f"/servicePrincipals/{agent['id']}/appRoleAssignments").get("value", [])
    if any(a["resourceId"] == api_principal["id"] and a["appRoleId"] == role_id for a in assigned):
        return
    say(f"app role {label}: granting")
    graph("POST", f"/servicePrincipals/{api_principal['id']}/appRoleAssignedTo",
          {"principalId": agent["id"], "resourceId": api_principal["id"], "appRoleId": role_id})


def main(rg: str) -> None:
    me = graph("GET", "/me?$select=id,userPrincipalName")
    tenant = graph("GET", "/organization?$select=id")["value"][0]["id"]
    print(f"Agent ID objects in tenant {tenant}, sponsored by {me['userPrincipalName']}", flush=True)
    out = {"tenantId": tenant, "objectIds": {}}
    agents, principals, role_ids = {}, {}, {}
    for key, spec in BLUEPRINTS.items():
        blueprint = ensure_blueprint(spec["name"], me["id"])
        principals[key] = ensure_blueprint_principal(blueprint)
        ensure_federated_credential(blueprint, tenant, deployment_output(rg, spec["identity_output"]))
        if "app_roles" in spec:
            role_ids[key] = ensure_api(blueprint, spec["app_roles"])
        out[key] = {"blueprintAppId": blueprint["appId"], "agents": {}}
        for name in spec["agents"]:
            agents[name] = ensure_agent(name, blueprint, me["id"])
            out[key]["agents"][name] = agents[name]["appId"]
            out["objectIds"][name] = agents[name]["id"]
    for agent, api, role in ROLE_GRANTS:
        ensure_role_grant(agents[agent], principals[api], role_ids[api][role], f"{role} for {agent}")
    params = {"$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
              "contentVersion": "1.0.0.0", "parameters": {"agentId": {"value": out}}}
    OUT.write_text(json.dumps(params, indent=2) + "\n")
    print(f"Wrote {OUT.name}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "rg-ai-gw-demo")
