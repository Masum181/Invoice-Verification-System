def route_initialization(state):

    if state.get("terminal_status"):
        return "finished"

    return "continue"


def route_quality(state):

    if state.get("document_quality", {}).get("acceptable") is True:
        return "extract"

    return "review"


def route_schema(state):

    if state.get("schema_valid"):
        return "valid"

    if (
        state.get("extraction_retryable", True)
        and state.get("extraction_attempts", 0) < 2
    ):
        return "retry"

    return "review"


def route_policy(state):

    if state.get("decision") == "approved":
        return "approve"

    return "review"


def route_human_review(state):

    action = state.get("review_action")

    if action == "correct":
        return "correct"

    if action == "approve":
        return "approve"

    if action == "reject":
        return "reject"

    raise ValueError("Invalid human review action")


def route_after_apply(state):

    if state.get("review_action") == "correct":
        return "revalidate"

    if state.get("review_action") == "approve":
        return (
            "evaluate"
            if state.get("schema_valid") and state.get("normalized_data")
            else "incomplete"
        )

    raise ValueError("Invalid review decision")


def route_final_approval(state):

    if state.get("terminal_status") or state.get("decision") == "approved":
        return "finished"

    return "review"
