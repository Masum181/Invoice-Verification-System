import pytest

from app.agents import routing_nodes as routes


@pytest.mark.parametrize(
    ("route", "state", "expected"),
    [
        (routes.route_initialization, {"terminal_status": "rejected"}, "finished"),
        (routes.route_quality, {}, "review"),
        (routes.route_schema, {"extraction_attempts": 2}, "review"),
        (routes.route_schema, {"extraction_retryable": False}, "review"),
        (routes.route_after_apply, {"review_action": "correct"}, "revalidate"),
        (
            routes.route_after_apply,
            {"review_action": "approve", "schema_valid": False},
            "incomplete",
        ),
        (routes.route_policy, {}, "review"),
        (routes.route_final_approval, {"decision": "needs_review"}, "review"),
    ],
)
def test_routes(route, state, expected):
    assert route(state) == expected


@pytest.mark.parametrize("route", [routes.route_human_review, routes.route_after_apply])
def test_missing_action_is_rejected(route):
    with pytest.raises(ValueError):
        route({})
