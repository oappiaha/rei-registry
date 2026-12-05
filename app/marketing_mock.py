"""Local deterministic HTTP transport. Requires an explicit fixture file; no sockets.

Bulk Subscribe mirrors the documented provider: 202 queues an async job that a later
profile read applies (after `subscribe_delay_reads` reads); applying it lifts
UNSUBSCRIBE/SPAM_REPORT/USER_SUPPRESSED suppressions, and `double_opt_in` leaves the
profile unconfirmed until the fixture sets consent itself.
"""

LIFTED = {"UNSUBSCRIBE", "SPAM_REPORT", "USER_SUPPRESSED"}


def apply_subscriptions(state, profiles):
    waiting = []
    for job in state.get("subscribe_jobs", []):
        job["reads"] -= 1
        if job["reads"] > 0:
            waiting.append(job)
            continue
        profile = profiles.setdefault(
            job["email"], {"id": "mock-" + str(len(profiles) + 1), "consent": "NEVER_SUBSCRIBED"}
        )
        profile["suppression"] = [
            s for s in profile.get("suppression", []) if s.get("reason") not in LIFTED
        ]
        profile["list_suppressions"] = [
            s for s in profile.get("list_suppressions", []) if s.get("list_id") != job["list_id"]
        ]
        if state.get("double_opt_in"):
            profile["doi_pending"] = job["list_id"]
        else:
            profile["consent"] = "SUBSCRIBED"
            profile.setdefault("lists", [])
            if job["list_id"] not in profile["lists"]:
                profile["lists"].append(job["list_id"])
    state["subscribe_jobs"] = waiting


import json
from pathlib import Path

import httpx


def mock_client(path):
    path = Path(path)
    if not path.exists():
        raise ValueError("Create an explicit synthetic mock state file first")

    def handle(request):
        state = json.loads(path.read_text())
        if request.headers.get("revision") != "2026-07-15":
            raise ValueError("wrong_revision")
        body = json.loads(request.content) if request.content else None
        requests = state.setdefault("requests", [])
        requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "revision": request.headers["revision"],
                "body": body,
            }
        )
        profiles = state.setdefault("profiles", {})
        effects = state.setdefault("events", {})
        fault = state.setdefault("faults", {}).get(request.url.path, [])
        next_fault = fault.pop(0) if fault else None
        if next_fault in {429, 503, 400}:
            path.write_text(json.dumps(state))
            return httpx.Response(next_fault, headers={"Retry-After": "60"}, json={})
        if request.method == "GET" and request.url.path.endswith("/lists"):
            profile_id = request.url.path.split("/")[-2]
            profile = next((p for p in profiles.values() if p["id"] == profile_id), {})
            response = httpx.Response(
                200,
                json={
                    "data": [{"type": "list", "id": value} for value in profile.get("lists", [])],
                    "links": {"next": profile.get("lists_next")},
                },
            )
        elif request.method == "GET":
            import re

            apply_subscriptions(state, profiles)

            email = json.loads(
                re.fullmatch(r"equals\(email,(.*)\)", request.url.params["filter"])[1]
            )
            profile = profiles.get(email)
            data = (
                []
                if profile is None
                else [
                    {
                        "type": "profile",
                        "id": profile["id"],
                        "attributes": {
                            "email": email,
                            "subscriptions": {
                                "email": {
                                    "marketing": {
                                        "consent": profile.get("consent", "NEVER_SUBSCRIBED"),
                                        "suppression": profile.get("suppression", []),
                                        "list_suppressions": profile.get("list_suppressions", []),
                                    }
                                }
                            },
                        },
                    }
                ]
            )
            response = httpx.Response(200, json={"data": data})
        elif request.url.path == "/api/profile-import":
            attributes = body["data"]["attributes"]
            email = attributes["email"]
            profile = profiles.setdefault(
                email, {"id": "mock-" + str(len(profiles) + 1), "consent": "NEVER_SUBSCRIBED"}
            )
            profile.setdefault("lists", state.get("default_lists", []))
            profile.setdefault("properties", {}).update(attributes.get("properties", {}))
            response = httpx.Response(200, json={"data": {"id": profile["id"]}})
        elif request.url.path == "/api/events":
            attributes = body["data"]["attributes"]
            effects.setdefault(attributes["unique_id"], attributes)
            response = httpx.Response(202)
        elif request.url.path == "/api/profile-subscription-bulk-create-jobs":
            data = body["data"]
            rows = data["attributes"]["profiles"]["data"]
            consent = rows[0]["attributes"]["subscriptions"]["email"]["marketing"]
            if (
                data["type"] != "profile-subscription-bulk-create-job"
                or len(rows) != 1
                or consent != {"consent": "SUBSCRIBED"}
                or data["attributes"].get("historical_import") is not False
            ):
                raise ValueError("mock_requires_single_explicit_subscribe")
            state.setdefault("subscribe_jobs", []).append(
                {
                    "email": rows[0]["attributes"]["email"],
                    "list_id": data["relationships"]["list"]["data"]["id"],
                    "reads": state.get("subscribe_delay_reads", 2),
                }
            )
            response = httpx.Response(202)
        elif request.method == "POST" and request.url.path.endswith("/relationships/profiles"):
            # Add Profiles to List: membership only, never consent or suppression.
            list_id = request.url.path.split("/")[3]
            ids = [row["id"] for row in body["data"] if row["type"] == "profile"]
            for profile in profiles.values():
                if profile["id"] in ids and list_id not in profile.setdefault("lists", []):
                    profile["lists"].append(list_id)
            response = httpx.Response(204)
        elif request.url.path == "/api/profile-subscription-bulk-delete-jobs":
            email = body["data"]["attributes"]["profiles"]["data"][0]["attributes"]["email"]
            profile = profiles.setdefault(email, {"id": "mock-" + str(len(profiles) + 1)})
            list_id = body["data"]["relationships"]["list"]["data"]["id"]
            if list_id not in profile.get("lists", []):
                raise ValueError("mock_refuses_global_unsubscribe")
            profile["lists"] = [value for value in profile["lists"] if value != list_id]
            profile.setdefault("list_suppressions", []).append(
                {"list_id": list_id, "reason": "UNSUBSCRIBE"}
            )
            response = httpx.Response(202)
        else:
            raise ValueError("mock_disallows_operation")
        path.write_text(json.dumps(state))
        if next_fault == "timeout_after_accept":
            raise httpx.ReadTimeout("synthetic ambiguous acceptance", request=request)
        return response

    return httpx.Client(
        base_url="https://a.klaviyo.com", transport=httpx.MockTransport(handle), timeout=5
    )
